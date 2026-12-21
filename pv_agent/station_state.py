"""Persistent station orchestration state with revision checks."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
import threading

from pv_topology.contracts.station_review_state import (
    advance_station_review_state,
    new_station_review_state,
    validate_station_review_state,
)
from pv_topology.workspace.io import read_json, write_json_atomic


class StationStateConflict(ValueError):
    """The caller attempted to overwrite a newer station state revision."""


_LOCKS: dict[Path, threading.RLock] = {}
_LOCK_USERS: dict[Path, int] = {}
_LOCKS_GUARD = threading.Lock()


@contextmanager
def _lock_for(path: Path) -> Iterator[None]:
    key = path.resolve()
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        _LOCK_USERS[key] = _LOCK_USERS.get(key, 0) + 1
    try:
        with lock:
            yield
    finally:
        with _LOCKS_GUARD:
            users = _LOCK_USERS[key] - 1
            if users:
                _LOCK_USERS[key] = users
            else:
                del _LOCK_USERS[key]
                _LOCKS.pop(key, None)


class StationReviewStateStore:
    def __init__(self, root: str | Path, booklet_ids: list[str]) -> None:
        self.root = Path(root)
        self.path = self.root / "station_review_state.json"
        self.booklet_ids = list(booklet_ids)

    def load(self) -> dict:
        with _lock_for(self.path):
            if not self.path.is_file():
                state = new_station_review_state(self.booklet_ids)
                write_json_atomic(self.path, state)
                return state
            state = validate_station_review_state(read_json(self.path), booklet_ids=self.booklet_ids)
            return state

    def save(self, state: Mapping, *, expected_revision: int) -> dict:
        normalized = validate_station_review_state(state, booklet_ids=self.booklet_ids)
        with _lock_for(self.path):
            current = self.load()
            if current["revision"] != expected_revision:
                raise StationStateConflict(
                    f"station state revision changed from {expected_revision} to {current['revision']}"
                )
            if normalized["revision"] != expected_revision + 1:
                raise ValueError("station state revision must advance by one")
            write_json_atomic(self.path, normalized)
            return normalized

    def transition(self, *, phase: str, booklet_id: str | None = None, detail: Mapping | None = None) -> dict:
        with _lock_for(self.path):
            current = self.load()
            updated = advance_station_review_state(
                current,
                phase=phase,
                booklet_id=booklet_id,
                detail=detail,
            )
            write_json_atomic(self.path, updated)
            return updated
