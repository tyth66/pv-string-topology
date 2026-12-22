"""Persist model confirmations and validate their original-drawing evidence."""

from __future__ import annotations

from typing import Any

from collections import Counter
from uuid import uuid4

from pv_topology.contracts.confirmations import (
    confirmation_digest,
    required_relation_decisions as required_relation_decisions,
    validate_relation_coverage as validate_relation_coverage,
    validate_relation_statuses,
)
from pv_topology.tools.evidence import _nonoverlay_view_matches
from pv_topology.workspace.io import read_json, write_json_atomic


SCHEMA_VERSION = 1
RECORD_NAME = "confirmations.json"
STATUSES = frozenset({"confirmed", "inferred", "unresolved"})
EVIDENCE_CLASSES = frozenset({"direct", "inferred", "unresolved"})
DOCUMENT_FIELDS = frozenset({"schema_version", "batches", "digest"})
BATCH_FIELDS = frozenset({
    "confirmation_id", "unit_ids", "region_ids", "source_refs", "observation", "decisions", "model",
})
DECISION_FIELDS = frozenset({"target_object", "field", "status", "evidence_class", "reason"})


def record_path(store, task_id):
    return store.task_directory(task_id) / RECORD_NAME


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def empty_document():
    batches: list[Any] = []
    return {"schema_version": SCHEMA_VERSION, "batches": batches, "digest": confirmation_digest(batches)}


def load_document(store, task_id):
    path = record_path(store, task_id)
    if not path.is_file():
        return empty_document()
    document = read_json(path)
    validate_document(document)
    return document


def _unit_ids(ledger):
    return {item.get("unit_id") for item in ledger.get("units") or [] if isinstance(item, dict)}


def _validate_source_ref(ledger, unit_ids, source_ref):
    if not isinstance(source_ref, dict):
        raise ValueError("confirmation source_refs must contain objects")
    unit_id = source_ref.get("unit_id")
    if not isinstance(unit_id, str) or unit_id not in unit_ids:
        raise ValueError("confirmation source_ref must identify a unit in the batch")
    if not _nonoverlay_view_matches(ledger, source_ref):
        raise ValueError(
            f"confirmation source_ref for unit {unit_id} must match a recorded non-overlay original view"
        )


def _validate_decision(decision):
    if not isinstance(decision, dict) or set(decision) != DECISION_FIELDS:
        raise ValueError("confirmation decisions must contain target_object, field, status, evidence_class and reason")
    if not _nonempty_text(decision.get("target_object")):
        raise ValueError("confirmation target_object must be non-empty")
    if not _nonempty_text(decision.get("field")):
        raise ValueError("confirmation field must be non-empty")
    if decision.get("status") not in STATUSES:
        raise ValueError("confirmation status must be confirmed, inferred or unresolved")
    if decision.get("evidence_class") not in EVIDENCE_CLASSES:
        raise ValueError("confirmation evidence_class must be direct, inferred or unresolved")
    if decision["status"] == "confirmed" and decision["evidence_class"] != "direct":
        raise ValueError("confirmed confirmation decisions must use direct evidence_class")
    if decision["status"] == "unresolved" and decision["evidence_class"] != "unresolved":
        raise ValueError("unresolved confirmation decisions must use unresolved evidence_class")
    if decision["status"] == "inferred" and decision["evidence_class"] != "inferred":
        raise ValueError("inferred confirmation decisions must use inferred evidence_class")
    if not _nonempty_text(decision.get("reason")):
        raise ValueError("confirmation reason must be non-empty")


def _validate_batch(ledger, batch, *, require_id=True):
    if not isinstance(batch, dict) or set(batch) != BATCH_FIELDS:
        raise ValueError("confirmation batch has an invalid shape")
    if require_id and not _nonempty_text(batch.get("confirmation_id")):
        raise ValueError("confirmation batch needs a confirmation_id")
    unit_ids = batch.get("unit_ids")
    known_units = _unit_ids(ledger)
    if (
        not isinstance(unit_ids, list)
        or not unit_ids
        or len(set(unit_ids)) != len(unit_ids)
        or any(not isinstance(unit_id, str) or unit_id not in known_units for unit_id in unit_ids)
    ):
        raise ValueError("confirmation unit_ids must be unique known booklet units")
    region_ids = batch.get("region_ids")
    if not isinstance(region_ids, list) or any(not isinstance(region_id, str) or not region_id for region_id in region_ids):
        raise ValueError("confirmation region_ids must be a list of non-empty strings")
    source_refs = batch.get("source_refs")
    if not isinstance(source_refs, list) or not source_refs:
        raise ValueError("confirmation batch needs original source_refs")
    covered = set()
    for source_ref in source_refs:
        _validate_source_ref(ledger, set(unit_ids), source_ref)
        covered.add(source_ref["unit_id"])
    if covered != set(unit_ids):
        missing = sorted(set(unit_ids) - covered)
        raise ValueError(f"confirmation batch is missing original evidence for units: {missing}")
    if not _nonempty_text(batch.get("observation")):
        raise ValueError("confirmation observation must be non-empty")
    decisions = batch.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("confirmation batch needs at least one field decision")
    for decision in decisions:
        _validate_decision(decision)
    if not _nonempty_text(batch.get("model")):
        raise ValueError("confirmation batch needs a model identifier")


def validate_document(document, ledger=None, expected_units=None):
    if not isinstance(document, dict) or set(document) != DOCUMENT_FIELDS:
        raise ValueError("confirmation document has an invalid shape")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("confirmation document schema_version is not supported")
    batches = document.get("batches")
    if not isinstance(batches, list) or document.get("digest") != confirmation_digest(batches):
        raise ValueError("confirmation document digest mismatch")
    if ledger is not None:
        for batch in batches:
            _validate_batch(ledger, batch)
    if expected_units is not None:
        covered = {unit_id for batch in batches for unit_id in batch.get("unit_ids", [])}
        missing = sorted(set(expected_units) - covered)
        if missing:
            raise ValueError(f"model confirmation is missing booklet units: {missing}")
    return confirmation_summary(document)


def confirmation_summary(document):
    batches = document.get("batches") or []
    decisions = [decision for batch in batches for decision in batch.get("decisions", [])]
    return {
        "batch_count": len(batches),
        "unit_count": len({unit_id for batch in batches for unit_id in batch.get("unit_ids", [])}),
        "decision_count": len(decisions),
        "status_counts": dict(Counter(item["status"] for item in decisions)),
        "evidence_class_counts": dict(Counter(item["evidence_class"] for item in decisions)),
        "confirmation_ids": [batch["confirmation_id"] for batch in batches],
    }


def validate_complete(store, task_id, expected_units):
    ledger = store.read_artifact(task_id, "units")
    document = load_document(store, task_id)
    return validate_document(document, ledger, expected_units)


def delivery_evidence(store, task_id):
    ledger = store.read_artifact(task_id, "units")
    document = load_document(store, task_id)
    summary = validate_document(document, ledger, _unit_ids(ledger))
    evidence = {"model_confirmation": summary, "model_confirmation_record": document}
    if store.artifact_path(task_id, "topology").is_file():
        evidence["model_relation_confirmation"] = validate_relation_coverage(
            document, store.read_artifact(task_id, "topology")
        )
    return evidence


def record_batch(store, task_id, *, unit_ids, region_ids, source_refs, observation, decisions, model):
    with store.lock(task_id):
        ledger = store.read_artifact(task_id, "units")
        document = load_document(store, task_id)
        batch = {
            "confirmation_id": f"confirmation-{uuid4().hex}",
            "unit_ids": list(unit_ids),
            "region_ids": list(region_ids),
            "source_refs": list(source_refs),
            "observation": observation,
            "decisions": list(decisions),
            "model": model,
        }
        _validate_batch(ledger, batch)
        if store.artifact_path(task_id, "topology").is_file():
            topology = store.read_artifact(task_id, "topology")
            validate_relation_statuses(decisions, topology)
        updated = {**document, "batches": [*document["batches"], batch]}
        updated["digest"] = confirmation_digest(updated["batches"])
        validate_document(updated, ledger)
        write_json_atomic(record_path(store, task_id), updated)
        return {**batch, "summary": confirmation_summary(updated)}
