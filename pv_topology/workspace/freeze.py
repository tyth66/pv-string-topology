"""Check the persisted freeze before changing a task workspace."""

from pathlib import Path

from pv_topology.contracts.artifacts import fingerprint
from .io import read_json


def _freeze_digest(record: dict) -> str:
    return fingerprint({key: value for key, value in record.items()
                        if key not in ("freeze_digest", "cleanup_complete")})


def _read_frozen(directory: Path) -> dict | None:
    path = directory / "candidates" / "frozen.json"
    if not path.is_file():
        return None
    record = read_json(path)
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise ValueError("Frozen candidate record is invalid.")
    if record.get("freeze_digest") != _freeze_digest(record):
        raise ValueError("Frozen candidate record changed after it was written.")
    return record


def require_unfrozen(directory: Path) -> None:
    """Reject workspace mutations once a candidate has been formally frozen."""
    if _read_frozen(directory) is not None:
        raise ValueError("Task is frozen to a delivered candidate; further workspace modifications are not allowed.")
