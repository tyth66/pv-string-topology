"""Artifact layout, schema versions, and validation shared by pipeline tasks."""

from __future__ import annotations

import hashlib
import json
from typing import Any

TASK_SCHEMA_VERSION = 2

ARTIFACT_PATHS: dict[str, str] = {
    "topology": "result/topology.json",
    "manifest": "result/manifest.json",
    "discovery": "discovery.json",
    "units": "units.json",
    "issues": "result/issues.json",
    "labels": "result/label_candidates.json",
    "corrections": "corrections.json",
    "result": "result/result.json",
    "task": "task.json",
}
ARTIFACT_ROLES = tuple(ARTIFACT_PATHS)
ARTIFACT_SCHEMA_VERSIONS: dict[str, int] = {
    "topology": 2,
    "manifest": 1,
    "discovery": 1,
    "units": 1,
    "issues": 1,
    "corrections": 1,
    "result": 1,
    "task": TASK_SCHEMA_VERSION,
}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def validate_artifact(role: str, data: Any) -> int:
    """Require the current storage layout for each versioned artifact."""
    if role not in ARTIFACT_PATHS:
        raise ValueError(f"Unknown role {role!r}. Use one of: {', '.join(ARTIFACT_PATHS)}")
    expected = ARTIFACT_SCHEMA_VERSIONS.get(role)
    if expected is None:
        return 0
    if not isinstance(data, dict):
        raise ValueError(f"Artifact {role!r} must be a JSON object")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError(f"Artifact {role!r} has invalid schema_version: {version!r}")
    if version != expected:
        raise ValueError(f"Artifact {role!r} schema_version {version} is not supported (expected {expected})")
    return version


def stamp_artifact(role: str, data: Any) -> Any:
    """Attach the current schema version to a versioned JSON artifact."""
    if role not in ARTIFACT_SCHEMA_VERSIONS or not isinstance(data, dict):
        return data
    return {**data, "schema_version": ARTIFACT_SCHEMA_VERSIONS[role]}


def validate_task_record(record: Any) -> int:
    """Validate the root task record."""
    return validate_artifact("task", record)
