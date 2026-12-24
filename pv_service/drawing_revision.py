"""Clone retained drawing inputs into a new revision task."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pv_topology.contracts.station_job import validate_station_job


def _revision_contract(
    document: Mapping[str, Any],
    drawing_job_id: str,
    revision_job_id: str,
    original_files: set[str],
) -> dict[str, Any]:
    if document.get("schema_version") != "2.0":
        raise ValueError("Unsupported stored input contract")
    if document.get("job_id") != drawing_job_id:
        raise ValueError("Stored input contract belongs to a different drawing job")

    created_at = document.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        raise ValueError("Stored input contract has an invalid created_at")
    project = document.get("project")
    if not isinstance(project, str) or not project.strip():
        raise ValueError("Stored input contract has an invalid project")
    expected = document.get("expected")
    if expected is not None and (
        isinstance(expected, bool) or not isinstance(expected, int) or expected < 0
    ):
        raise ValueError("Stored input contract has an invalid expected count")

    stored_files = document.get("files")
    if not isinstance(stored_files, Mapping) or set(stored_files) != original_files:
        raise ValueError("Stored input contract does not match retained original objects")
    filenames: dict[str, str] = {}
    for name, entry in stored_files.items():
        if not isinstance(entry, Mapping):
            raise ValueError("Stored input contract has an invalid file entry")
        filename = entry.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("Stored input contract has an invalid file name")
        filenames[name] = filename

    contract = {
        "schema_version": "2.0",
        "created_at": created_at,
        "project": project,
        "expected": expected,
        "filenames": filenames,
    }
    station_job = document.get("station_job")
    if station_job is not None:
        if not isinstance(station_job, Mapping):
            raise ValueError("Stored input contract has an invalid station_job")
        contract["station_job"] = validate_station_job(
            {**dict(station_job), "job_id": revision_job_id},
            expected_job_id=revision_job_id,
        )
    return contract


def clone_inputs(storage: Any, drawing_job_id: str, revision_job_id: str) -> dict:
    """Copy retained source inputs and their contract to a new revision task id."""
    if not isinstance(drawing_job_id, str) or not drawing_job_id:
        raise ValueError("drawing_job_id must be a non-empty string")
    if not isinstance(revision_job_id, str) or not revision_job_id:
        raise ValueError("revision_job_id must be a non-empty string")
    if revision_job_id == drawing_job_id:
        raise ValueError("revision_job_id must differ from drawing_job_id")

    original_files = storage.original_inputs(drawing_job_id)
    if not isinstance(original_files, Mapping):
        raise ValueError("Stored original inputs are invalid")
    document = storage._read_inputs(drawing_job_id)
    if not isinstance(document, Mapping):
        raise ValueError("Stored input contract is invalid")
    contract = _revision_contract(
        document,
        drawing_job_id,
        revision_job_id,
        set(original_files),
    )
    return storage.put_inputs(revision_job_id, dict(original_files), contract=contract)


def load_fact_parent(repository, storage, job):
    from pv_topology.contracts.fact_revision import FactParent

    lineage = job["progress"]["revision"]
    finding = lineage["finding"]
    job_id = lineage["source_drawing_job_id"]
    source = repository.get(job_id, owner=job["owner"])
    if (not source or source["project"] != job["project"] or source["plant_id"] != job["plant_id"]
            or source["status"] not in {"completed", "completed_with_unresolved"}
            or source["index"]["version"] != lineage["source_version"]
            or finding["source_version"] != lineage["source_version"]
            or job["progress"]["revision_finding"] != finding):
        raise ValueError("REVISION_SOURCE_MISMATCH")
    snapshot = storage.published_snapshot(job_id, source["index"])
    if not snapshot.evidence.get("source_reviews"):
        return None
    proof, = snapshot.evidence["source_reviews"]
    baseline = storage.fact_baseline(job_id, source["index"], proof)
    return FactParent.load(job_id, snapshot, baseline, finding)
