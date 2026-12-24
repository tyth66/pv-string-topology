"""Persist model confirmations and validate their original-drawing evidence."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any
from uuid import uuid4

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.confirmations import (
    RelationConfirmationError,
    bind_relation_decisions,
    confirmation_digest,
    missing_original_views,
    prune_stale_relation_decisions,
    relation_confirmation_binding as relation_confirmation_binding,
    relation_confirmation_requirements as relation_confirmation_requirements,
    relation_value as relation_value,
    required_relation_decisions as required_relation_decisions,
    unique_decisions,
    validate_evidence_class,
    validate_relation_coverage as validate_relation_coverage,
    validate_relation_decisions as validate_relation_decisions,
    validate_relation_statuses as validate_relation_statuses,
)
from pv_topology.workflow.evidence import _nonoverlay_view_matches
from pv_topology.workspace.io import read_json, write_json_atomic


SCHEMA_VERSION = 1
RECORD_NAME = "confirmations.json"
DOCUMENT_FIELDS = frozenset({"schema_version", "batches", "digest"})
BATCH_FIELDS = frozenset({
    "confirmation_id", "unit_ids", "region_ids", "source_refs", "observation", "decisions", "model",
})
DECISION_CORE_FIELDS = frozenset({"target_object", "field", "status", "evidence_class", "reason"})
DECISION_OPTIONAL_FIELDS = frozenset({"value", "source_refs", "binding"})
DECISION_FIELDS = DECISION_CORE_FIELDS | DECISION_OPTIONAL_FIELDS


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


def _view_identity(reference):
    bbox = reference.get("bbox")
    bbox = tuple(float(item) for item in bbox) if isinstance(bbox, (list, tuple)) and len(bbox) == 4 else None
    return (
        reference.get("source_id") or "main",
        reference.get("unit_id"),
        reference.get("page"),
        reference.get("layout"),
        reference.get("coordinate_frame"),
        bbox,
    )


def _validate_decision(decision, *, allow_binding=False):
    if not isinstance(decision, dict) or not DECISION_CORE_FIELDS <= set(decision) <= DECISION_FIELDS:
        raise ValueError(
            "confirmation decisions must contain target_object, field, status, evidence_class and reason, "
            "with optional value, source_refs and server binding"
        )
    if not allow_binding and "binding" in decision:
        raise ValueError("confirmation binding is derived by the server and cannot be supplied by the model")
    if not _nonempty_text(decision.get("target_object")):
        raise ValueError("confirmation target_object must be non-empty")
    if not _nonempty_text(decision.get("field")):
        raise ValueError("confirmation field must be non-empty")
    validate_evidence_class(decision)
    if not _nonempty_text(decision.get("reason")):
        raise ValueError("confirmation reason must be non-empty")
    if "source_refs" in decision:
        refs = decision["source_refs"]
        if not isinstance(refs, list) or not refs or any(not isinstance(ref, dict) for ref in refs):
            raise ValueError("confirmation decision source_refs must be a non-empty list of objects")
    if "binding" in decision and not isinstance(decision["binding"], dict):
        raise ValueError("confirmation binding must be an object")


def _validate_batch(ledger, batch, *, require_id=True, allow_binding=False):
    if not isinstance(batch, dict) or set(batch) - {"relations_digest"} != BATCH_FIELDS:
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
    batch_views = set()
    for source_ref in source_refs:
        _validate_source_ref(ledger, set(unit_ids), source_ref)
        covered.add(source_ref["unit_id"])
        batch_views.add(_view_identity(source_ref))
    if covered != set(unit_ids):
        missing = sorted(set(unit_ids) - covered)
        raise ValueError(f"confirmation batch is missing original evidence for units: {missing}")
    if not _nonempty_text(batch.get("observation")):
        raise ValueError("confirmation observation must be non-empty")
    decisions = batch.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("confirmation batch needs at least one field decision")
    for decision in decisions:
        _validate_decision(decision, allow_binding=allow_binding)
        if "source_refs" in decision:
            for source_ref in decision["source_refs"]:
                _validate_source_ref(ledger, set(unit_ids), source_ref)
                if _view_identity(source_ref) not in batch_views:
                    raise ValueError(
                        f"decision source_refs for {decision['target_object']}.{decision['field']} "
                        "must be listed in batch source_refs"
                    )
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
            _validate_batch(ledger, batch, allow_binding=True)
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


def _legacy_relations_changed(document, digest):
    return any(
        "binding" not in decision and batch.get("relations_digest", digest) != digest
        for batch in document.get("batches") or []
        for decision in batch.get("decisions") or []
    )


def review_requirements(store, task_id, *, unit_id=None, pending_only=False):
    ledger = store.read_artifact(task_id, "units")
    topology = store.read_artifact(task_id, "topology")
    document = load_document(store, task_id)
    pruned = prune_stale_relation_decisions(document, topology, ledger=ledger)
    current = unique_decisions(pruned)
    covered = {uid for batch in pruned["batches"] for uid in batch["unit_ids"]}
    unconfirmed = [u["unit_id"] for u in ledger["units"] if u["unit_id"] not in covered]
    issues = store.read_artifact(task_id, "issues")["issues"]
    units = [unit_id] if unit_id is not None else None
    rows = relation_confirmation_requirements(topology, ledger, unit_ids=units)
    for row in rows:
        row["needs_confirmation"] = (row["target_object"], row["field"]) not in current
    if pending_only:
        rows = [row for row in rows if row["needs_confirmation"]]
    views = [v for v in ledger.get("views", []) if not v["overlay"] and not v.get("overview")]
    full = [v["source_ref"] for v in views if v["full"]]
    crops = [v["source_ref"] for v in views if not v["full"]]
    return {
        "summary": {
            "missing_fields": len(required_relation_decisions(topology)) - len(current),
            "unconfirmed_units": len(unconfirmed),
            "open_issues_by_type": dict(Counter(i["type"] for i in issues if i["status"] == "open")),
        },
        "unconfirmed_units": unconfirmed,
        "relations": rows,
        "full_views": full,
        "crop_views": crops,
        "missing_views": missing_original_views(rows, full + crops),
    }


def delivery_evidence(store, task_id):
    ledger = store.read_artifact(task_id, "units")
    document = load_document(store, task_id)
    summary = validate_document(document, ledger, _unit_ids(ledger))
    evidence = {"model_confirmation": summary, "model_confirmation_record": document}
    if store.artifact_path(task_id, "topology").is_file():
        topology = store.read_artifact(task_id, "topology")
        digest = fingerprint(topology["relations"])
        if _legacy_relations_changed(document, digest):
            raise RelationConfirmationError("Topology changed after confirmation. Review the selected relations again.")
        evidence["model_relation_confirmation"] = validate_relation_coverage(document, topology, ledger=ledger)
    return evidence


def record_batch(store, task_id, *, unit_ids, region_ids, source_refs, observation, decisions, model):
    with store.lock(task_id):
        ledger = store.read_artifact(task_id, "units")
        document = load_document(store, task_id)
        batch = {
            "confirmation_id": f"confirmation-{uuid4().hex}",
            "unit_ids": list(unit_ids),
            "region_ids": list(region_ids),
            "source_refs": deepcopy(list(source_refs)),
            "observation": observation,
            "decisions": deepcopy(list(decisions)),
            "model": model,
        }
        _validate_batch(ledger, batch)
        if store.artifact_path(task_id, "topology").is_file():
            topology = store.read_artifact(task_id, "topology")
            batch["decisions"] = bind_relation_decisions(
                batch["decisions"], topology, ledger=ledger, batch=batch,
            )
            batch["relations_digest"] = fingerprint(topology["relations"])
            document = prune_stale_relation_decisions(document, topology, ledger=ledger)
        updated = {**document, "batches": [*document["batches"], batch]}
        updated["digest"] = confirmation_digest(updated["batches"])
        unique_decisions(updated)
        validate_document(updated, ledger)
        write_json_atomic(record_path(store, task_id), updated)
        return {**batch, "summary": confirmation_summary(updated)}
