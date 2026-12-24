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

from .cache import BoundedCache
from .io import read_json, write_json_atomic

_TASK_ID = re.compile(r"[0-9a-f]{32}")
_LOCKS: dict[str, threading.RLock] = {}
_LOCK_USERS: dict[str, int] = {}
_LOCKS_GUARD = threading.Lock()
_HELD = threading.local()
_RESULT_ROLES = tuple(role for role, relative in ARTIFACT_PATHS.items() if relative.startswith("result/"))
_STATION_CACHE_ENTRIES = 8
_STATION_CACHE_BYTES = 64 * 1024 * 1024


def invalidate_result_files(directory: str | Path) -> None:
    """Remove derived result artifacts while retaining task inputs and decisions."""
    directory = Path(directory)
    for role in _RESULT_ROLES:
        (directory / ARTIFACT_PATHS[role]).unlink(missing_ok=True)
    (directory / "result" / "review_groups.json").unlink(missing_ok=True)


@contextmanager
def _task_lock(directory: Path) -> Iterator[None]:
    key = str(directory.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        _LOCK_USERS[key] = _LOCK_USERS.get(key, 0) + 1
    try:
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
    finally:
        with _LOCKS_GUARD:
            users = _LOCK_USERS[key] - 1
            if users:
                _LOCK_USERS[key] = users
            else:
                del _LOCK_USERS[key]
                _LOCKS.pop(key, None)


DRAWING_MEDIA = {".pdf": "application/pdf", ".dwg": "image/vnd.dwg", ".dxf": "image/vnd.dxf"}


_STATION_INPUTS = ".station-inputs.json"
SOURCE_ROOT = "source-root.json"


def station_inputs(job_id, inputs):
    result = {"job_id": job_id, "expected": inputs["expected"], "project": inputs.get("project"),
              "files": inputs["files"], "created_at": inputs["created_at"]}
    if "station_job" in inputs:
        result["station_job"] = inputs["station_job"]
    return result


def bind_station(root, job_id, inputs):
    write_json_atomic(root / _STATION_INPUTS, station_inputs(job_id, inputs))


class TaskStore:
    """Explicit access to one workspace root and its task directories."""

    def __init__(self, root: str | Path, *, runs: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.runs = Path(runs).resolve() if runs is not None else self.root / "runs"
        runs_path = self.runs
        self.stations: BoundedCache[str, Any] = BoundedCache(
            max_entries=_STATION_CACHE_ENTRIES,
            max_bytes=_STATION_CACHE_BYTES,
            is_valid=lambda task_id: (runs_path / task_id).is_dir(),
        )

    def station_inputs(self, task_id, task):
        path = self.root / _STATION_INPUTS
        if path.is_file():
            return read_json(path)
        files = {}
        for key, info in task["sources"].items():
            source = Path(info["source"])
            suffix = source.suffix.lower()
            name = key + suffix
            files[name] = dict(filename=source.name, object_key=name, sha256=info["sha256"],
                               content_type=DRAWING_MEDIA[suffix], size=info["size"])
        return station_inputs(task_id, {"files": files, "expected": None, "created_at": task["created_at"]})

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

    def recorded_root(self, task_id: str) -> Path:
        marker = self.task_directory(task_id) / SOURCE_ROOT
        return Path(read_json(marker)["root"]) if marker.is_file() else self.root

    def read_task(self, task_id: str) -> dict[str, Any]:
        task = self.read_artifact(task_id, "task")
        recorded = self.recorded_root(task_id)
        if recorded != self.root:
            # Keep the recorded paths in evidence and resolve only the files opened by this worker.
            task["recorded_sources"] = task["sources"]
            task["sources"] = {}
            for name, info in task["recorded_sources"].items():
                local = dict(info)
                for field in ("source", "drawing"):
                    relative = Path(info[field]).relative_to(recorded)
                    if ".." in relative.parts:
                        raise ValueError("Drawing path escapes the recorded workspace")
                    local[field] = str(self.root / relative)
                task["sources"][name] = local
        return task

    @contextmanager
    def lock(self, task_id: str) -> Iterator[None]:
        with _task_lock(self.task_directory(task_id)):
            yield

    def station_revision(self, task_id):
        directory = self.task_directory(task_id)
        paths = [self.artifact_path(task_id, role) for role in ("topology", "manifest", "issues", "result", "units")]
        contract = self.root / _STATION_INPUTS
        if contract.is_file():
            paths.append(contract)
        stats = [p.stat() for p in [*paths, directory / "settings.json"]]
        return tuple((st.st_ino, st.st_ctime_ns, st.st_size) for st in stats)

    def invalidate_results(self, task_id: str) -> None:
        invalidate_result_files(self.task_directory(task_id))
        self.stations.pop(task_id, None)

    def cache_station(self, task_id: str, revision: Any, snapshot: Any) -> None:
        """Cache a compiled station after materializing its lazy lookup indexes."""
        warm = getattr(snapshot, "warm_indexes", None)
        if callable(warm):
            warm()
        self.stations[task_id] = (revision, snapshot)
