"""Station-level model confirmations for cross-booklet registration decisions."""

from __future__ import annotations

from typing import Any
from collections import Counter
from pathlib import Path
from uuid import uuid4

from pv_topology.contracts.confirmations import confirmation_digest as _digest
from pv_topology.workflow.evidence import _nonoverlay_view_matches
from pv_topology.workspace.io import read_json, write_json_atomic


SCHEMA_VERSION = 1
RECORD_NAME = "station_confirmations.json"
STATUSES = frozenset({"confirmed", "inferred", "unresolved"})
EVIDENCE_CLASSES = frozenset({"direct", "inferred", "unresolved"})
BASIS_FIELDS = frozenset({"title", "number", "geometry"})


def record_path(root: str | Path) -> Path:
    return Path(root) / RECORD_NAME


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _load_units(store, task_id):
    return store.read_artifact(task_id, "units")


def _validate_source_ref(ledger, unit_ids, source_ref):
    if not isinstance(source_ref, dict):
        raise ValueError("station confirmation source_refs must contain objects")
    unit_id = source_ref.get("unit_id")
    if not isinstance(unit_id, str) or unit_id not in unit_ids:
        raise ValueError("station confirmation source_ref must identify a batch unit")
    if not _nonoverlay_view_matches(ledger, source_ref):
        raise ValueError(
            f"station confirmation source_ref for unit {unit_id} must match a recorded non-overlay original view"
        )


def _validate_decision(decision, expected_ids):
    required = {"registration_id", "judgment", "status", "evidence_class", "basis", "reason"}
    if not isinstance(decision, dict) or set(decision) != required:
        raise ValueError("station registration decisions have an invalid shape")
    registration_id = _text(decision["registration_id"], "registration_id")
    if registration_id not in expected_ids:
        raise ValueError(f"unknown station registration: {registration_id}")
    if decision["judgment"] not in {"matched", "not_matched", "uncertain"}:
        raise ValueError("station registration judgment is invalid")
    status = decision["status"]
    evidence_class = decision["evidence_class"]
    if status not in STATUSES or evidence_class not in EVIDENCE_CLASSES:
        raise ValueError("station registration status or evidence class is invalid")
    if (decision["judgment"] == "uncertain") != (status == "unresolved"):
        raise ValueError("station registration judgment and status disagree")
    if evidence_class != {"confirmed": "direct", "inferred": "inferred", "unresolved": "unresolved"}[status]:
        raise ValueError("station registration status and evidence class disagree")
    basis = decision["basis"]
    if not isinstance(basis, list) or not basis or any(item not in BASIS_FIELDS for item in basis):
        raise ValueError("station registration basis must list title, number or geometry")
    _text(decision["reason"], "station registration reason")
    return registration_id


def _load_document(root):
    path = record_path(root)
    if not path.is_file():
        return {"schema_version": SCHEMA_VERSION, "batches": [], "digest": _digest([])}
    document = read_json(path)
    validate_document(document)
    return document


def validate_document(document, *, expected_ids=None, ledger=None):
    if not isinstance(document, dict) or set(document) != {"schema_version", "batches", "digest"}:
        raise ValueError("station confirmation document has an invalid shape")
    if document["schema_version"] != SCHEMA_VERSION or document["digest"] != _digest(document["batches"]):
        raise ValueError("station confirmation document digest mismatch")
    batches = document["batches"]
    if not isinstance(batches, list):
        raise ValueError("station confirmation batches must be a list")
    seen = set()
    seen_registrations: set[Any] = set()
    expected = set(expected_ids) if expected_ids is not None else None
    known_units = (
        {row["unit_id"] for row in ledger.get("units") or []}
        if ledger is not None
        else None
    )
    for batch in batches:
        if not isinstance(batch, dict) or set(batch) != {
            "confirmation_id", "unit_ids", "source_refs", "observation", "decisions", "model"
        }:
            raise ValueError("station confirmation batch has an invalid shape")
        confirmation_id = _text(batch["confirmation_id"], "confirmation_id")
        if confirmation_id in seen:
            raise ValueError("duplicate station confirmation id")
        seen.add(confirmation_id)
        unit_ids = batch["unit_ids"]
        if not isinstance(unit_ids, list) or not unit_ids or len(set(unit_ids)) != len(unit_ids):
            raise ValueError("station confirmation unit_ids must be unique and non-empty")
        batch_unit_ids = set(unit_ids)
        if known_units is not None and not batch_unit_ids <= known_units:
            raise ValueError("station confirmation refers to an unknown unit")
        source_refs = batch["source_refs"]
        if not isinstance(source_refs, list) or not source_refs:
            raise ValueError("station confirmation needs original source_refs")
        covered = set()
        for source_ref in source_refs:
            if ledger is not None:
                _validate_source_ref(ledger, batch_unit_ids, source_ref)
            covered.add(source_ref["unit_id"])
        if covered != batch_unit_ids:
            raise ValueError("station confirmation must provide original evidence for every unit")
        _text(batch["observation"], "station confirmation observation")
        decisions = batch["decisions"]
        if not isinstance(decisions, list) or not decisions:
            raise ValueError("station confirmation needs decisions")
        if expected is not None:
            identifiers = [decision.get("registration_id") for decision in decisions]
            if len(set(identifiers)) != len(identifiers):
                raise ValueError("station confirmation batch contains duplicate registrations")
            repeated = seen_registrations.intersection(identifiers)
            if repeated:
                raise ValueError(f"station confirmation contains repeated registrations: {sorted(repeated)}")
            for decision in decisions:
                _validate_decision(decision, expected)
            seen_registrations.update(identifiers)
        _text(batch["model"], "station confirmation model")


def summary(document):
    decisions = [decision for batch in document.get("batches", []) for decision in batch.get("decisions", [])]
    return {
        "batch_count": len(document.get("batches", [])),
        "decision_count": len(decisions),
        "status_counts": dict(Counter(item["status"] for item in decisions)),
        "evidence_class_counts": dict(Counter(item["evidence_class"] for item in decisions)),
    }


def record_batch(store, root, task_id, *, unit_ids, source_refs, observation, decisions, model, expected_ids):
    ledger = _load_units(store, task_id)
    with store.lock(task_id):
        document = _load_document(root)
        batch = {
            "confirmation_id": f"station-confirmation-{uuid4().hex}",
            "unit_ids": list(unit_ids),
            "source_refs": list(source_refs),
            "observation": observation,
            "decisions": list(decisions),
            "model": model,
        }
        updated = {**document, "batches": [*document["batches"], batch]}
        updated["digest"] = _digest(updated["batches"])
        validate_document(updated, expected_ids=expected_ids, ledger=ledger)
        write_json_atomic(record_path(root), updated)
        return {**batch, "summary": summary(updated)}


def validate_complete(store, root, task_id, expected_ids):
    ledger = _load_units(store, task_id)
    document = _load_document(root)
    validate_document(document, expected_ids=expected_ids, ledger=ledger)
    decisions: dict[Any, Any] = {}
    for batch in document["batches"]:
        for decision in batch["decisions"]:
            key = decision["registration_id"]
            if key in decisions and decisions[key] != decision:
                raise ValueError(f"station registration has conflicting decisions: {key}")
            decisions[key] = decision
    missing = sorted(set(expected_ids) - decisions.keys())
    if missing:
        raise ValueError(f"station confirmation is missing registrations: {missing[:20]}")
    return document, summary(document)
