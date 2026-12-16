"""Task workspace storage: explicit roots, artifact paths, locks, and invalidation."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import threading
from typing import Any, Iterator
from uuid import uuid4

from pv_topology.contracts import (
    ARTIFACT_PATHS,
    stamp_artifact,
    validate_artifact,
)

from .io import read_json, write_json_atomic

_TASK_ID = re.compile(r"[0-9a-f]{32}")
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_HELD = threading.local()
_RESULT_ROLES = tuple(role for role, relative in ARTIFACT_PATHS.items() if relative.startswith("result/"))


def invalidate_result_files(directory: str | Path) -> None:
    """Remove derived result artifacts while retaining task inputs and decisions."""
    directory = Path(directory)
    for role in _RESULT_ROLES:
        (directory / ARTIFACT_PATHS[role]).unlink(missing_ok=True)


@contextmanager
def _task_lock(directory: Path) -> Iterator[None]:
    key = str(directory.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    with lock:
        # Independent MCP servers may share a task. Nested calls in the same thread
        # reuse the directory lock, since flock on a second descriptor would block.
        held = vars(_HELD).setdefault("directories", set())
        if os.name != "posix" or key in held:
            yield
            return
        import fcntl

        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            held.add(key)
            yield
        finally:
            held.discard(key)
            os.close(descriptor)


class TaskStore:
    """Explicit access to one workspace root and its task directories."""

    def __init__(self, root: str | Path, *, runs: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.runs = Path(runs).resolve() if runs is not None else self.root / "runs"

    def new_task_id(self) -> str:
        return uuid4().hex

    @staticmethod
    def _check_task_id(task_id: str) -> None:
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise ValueError("Use the task_id returned by discover.")

    def task_directory(self, task_id: str, *, create: bool = False) -> Path:
        self._check_task_id(task_id)
        directory = self.runs / task_id
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        elif not directory.is_dir():
            raise ValueError("Unknown task_id.")
        return directory

    def artifact_path(self, task_id: str, role: str) -> Path:
        if role not in ARTIFACT_PATHS:
            raise ValueError(f"Unknown role {role!r}. Use one of: {', '.join(ARTIFACT_PATHS)}")
        return self.task_directory(task_id) / ARTIFACT_PATHS[role]

    def read_json(self, path: str | Path) -> Any:
        return read_json(path)

    def write_json(self, path: str | Path, data: Any) -> None:
        write_json_atomic(path, data)

    def read_artifact(self, task_id: str, role: str) -> Any:
        path = self.artifact_path(task_id, role)
        if not path.is_file():
            raise ValueError(f"Artifact {role!r} has not been produced yet.")
        data = self.read_json(path)
        validate_artifact(role, data)
        return data

    def write_artifact(self, task_id: str, role: str, data: Any) -> Any:
        path = self.artifact_path(task_id, role)
        payload = stamp_artifact(role, data)
        self.write_json(path, payload)
        return payload

    def read_task(self, task_id: str) -> dict[str, Any]:
        return self.read_artifact(task_id, "task")

    @contextmanager
    def lock(self, task_id: str) -> Iterator[None]:
        with _task_lock(self.task_directory(task_id)):
            yield

    def invalidate_results(self, task_id: str) -> None:
        invalidate_result_files(self.task_directory(task_id))
