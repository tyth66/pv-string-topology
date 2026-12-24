"""Input contract for one station containing one or more drawing booklets."""
from __future__ import annotations

from typing import Any

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path


SCHEMA_VERSION = 1
BOOKLET_FIELDS = frozenset({"booklet_id", "source", "references"})
STATION_JOB_FIELDS = frozenset({"schema_version", "job_id", "project", "expected", "booklets"})


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _relative_file(value, label):
    name = _text(value, label).replace("\\", "/")
    if "/" in name or name in {".", ".."}:
        raise ValueError(f"{label} must be a plain file name")
    return name


def validate_station_job(document, *, expected_job_id=None):
    if not isinstance(document, Mapping) or set(document) != STATION_JOB_FIELDS:
        raise ValueError("station job has an invalid shape")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("station job schema_version is not supported")
    job_id = _text(document.get("job_id"), "job_id")
    if expected_job_id is not None and job_id != expected_job_id:
        raise ValueError("station job belongs to a different job")
    project = _text(document.get("project"), "project")
    expected = document.get("expected")
    if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected < 0):
        raise ValueError("station job expected must be a nonnegative integer or null")
    booklets = document.get("booklets")
    if not isinstance(booklets, list) or not booklets:
        raise ValueError("station job needs at least one booklet")
    ids: set[str] = set()
    files: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for item in booklets:
        if not isinstance(item, Mapping) or set(item) != BOOKLET_FIELDS:
            raise ValueError("station booklet has an invalid shape")
        booklet_id = _text(item.get("booklet_id"), "booklet_id")
        if booklet_id in {".", ".."} or "/" in booklet_id or "\\" in booklet_id:
            raise ValueError("booklet_id must be a single path component")
        if booklet_id in ids:
            raise ValueError(f"duplicate booklet_id: {booklet_id}")
        ids.add(booklet_id)
        source = _relative_file(item.get("source"), f"source for {booklet_id}")
        references = item.get("references")
        if not isinstance(references, list) or any(not isinstance(value, str) or not value for value in references):
            raise ValueError(f"references for {booklet_id} must be a list of file names")
        reference_names = [_relative_file(value, f"reference for {booklet_id}") for value in references]
        if len(set(reference_names)) != len(reference_names):
            raise ValueError(f"duplicate references for {booklet_id}")
        if source in reference_names:
            raise ValueError(f"source is also a reference for {booklet_id}")
        owned = {source, *reference_names}
        if files.intersection(owned):
            raise ValueError(f"drawing file is assigned to more than one booklet: {sorted(files.intersection(owned))[0]}")
        files.update(owned)
        normalized.append({"booklet_id": booklet_id, "source": source, "references": reference_names})
    return {
        "schema_version": SCHEMA_VERSION,
        "job_id": job_id,
        "project": project,
        "expected": expected,
        "booklets": normalized,
    }


def build_station_job(job_id, project, expected, booklets):
    document = {
        "schema_version": SCHEMA_VERSION,
        "job_id": job_id,
        "project": project,
        "expected": expected,
        "booklets": deepcopy(booklets),
    }
    return validate_station_job(document)


def booklet_inputs(inputs, booklet, *, expected=None):
    """Bind the booklet's logical roles to its registered station objects."""
    files = {}
    for index, name in enumerate((booklet["source"], *booklet["references"])):
        role = "main" if index == 0 else f"ref{index}"
        if name not in inputs["files"]:
            raise ValueError(f"Booklet input is not registered: {name}")
        item = {"filename": name, **inputs["files"][name]}
        if "source_booklets" in booklet:
            item.update(booklet["source_booklets"][name])
        files[role + Path(name).suffix.lower()] = item
    return {
        "project": inputs.get("project"),
        "expected": expected,
        "created_at": inputs["created_at"],
        "files": files,
    }


def joint_booklet(booklets, primary):
    """Keep the wiring aliases stable, then append each supplementary drawing in input order."""
    references = list(primary["references"])
    for booklet in booklets:
        if booklet["booklet_id"] != primary["booklet_id"]:
            references.extend([booklet["source"], *booklet["references"]])
    origins = {
        name: {"booklet_id": row["booklet_id"], "source_role": "main" if name == row["source"] else "reference"}
        for row in booklets for name in (row["source"], *row["references"])
    }
    return {**primary, "references": references, "source_booklets": origins}


def station_drawings(station_job):
    """Assign stable file aliases in manifest order without inferring a wiring booklet."""
    booklets = station_job["booklets"]
    return joint_booklet(booklets, booklets[0])


def drawing_inputs(inputs):
    if "station_job" not in inputs:
        return inputs
    return booklet_inputs(inputs, station_drawings(inputs["station_job"]), expected=inputs["expected"])
