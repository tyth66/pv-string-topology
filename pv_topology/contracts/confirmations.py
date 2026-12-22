"""Reconcile model observations with compiled electrical relations."""

from collections import Counter
from typing import Any

from .artifacts import fingerprint
from .evidence import validate_status_evidence
from .registration import registration_metrics

RELATION_FIELDS = {
    "series": ("membership", "order"),
    "string_connections": ("inverter", "mppt", "terminal"),
    "terminal_mppts": ("target",),
    "mppt_inverters": ("target",),
}


def _relation_assessments(topology):
    relations = topology["relations"]
    return {
        (row["uid"], field): row[field]
        for name, fields in RELATION_FIELDS.items()
        for row in relations.get(name, [])
        for field in fields
    }


def required_relation_decisions(topology):
    return list(_relation_assessments(topology))


class RelationConfirmationError(ValueError):
    """The model decisions do not cover the selected electrical relations."""


def validate_evidence_class(decision):
    validate_status_evidence(
        decision["status"],
        decision["evidence_class"],
        label="confirmation",
    )


def validate_relation_statuses(decisions, topology):
    assessments = _relation_assessments(topology)
    for decision in decisions:
        validate_evidence_class(decision)
        key = (decision["target_object"], decision["field"])
        if key not in assessments:
            raise RelationConfirmationError(f"Unknown topology relation: {key[0]}.{key[1]}")
        actual = assessments[key]["status"]
        observed = decision["status"]
        # The 2.0 contract represents resolved targets separately from the evidence class.
        if (observed == "unresolved") != (actual == "unresolved"):
            raise RelationConfirmationError(
                f"Recheck {key[0]}.{key[1]} against the drawing: model={observed}, topology={actual}. "
                "Correct the extraction or review the field again before confirming."
            )


def unique_decisions(document):
    decisions: dict[Any, Any] = {}
    for batch in document.get("batches") or []:
        for decision in batch.get("decisions") or []:
            key = (decision["target_object"], decision["field"])
            previous = decisions.get(key)
            if previous is not None:
                detail = "repeated" if previous == decision else "conflicting"
                raise RelationConfirmationError(
                    f"model confirmation has {detail} decisions for {key[0]}.{key[1]}"
                )
            decisions[key] = decision
    return decisions


def validate_relation_coverage(document, topology):
    required = set(required_relation_decisions(topology))
    decisions = unique_decisions(document)
    missing = sorted(required - decisions.keys())
    if missing:
        raise RelationConfirmationError(f"model confirmation is missing topology relations: {missing[:20]}")
    validate_relation_statuses(decisions.values(), topology)
    return {
        "required_relation_count": len(required),
        "confirmed_relation_count": sum(
            decisions[key]["status"] == "confirmed" for key in required
        ),
        "inferred_relation_count": sum(
            decisions[key]["status"] == "inferred" for key in required
        ),
        "unresolved_relation_count": sum(
            decisions[key]["status"] == "unresolved" for key in required
        ),
    }


def confirmation_digest(batches):
    return fingerprint({"schema_version": 1, "batches": batches})


def station_evidence_report(topology, evidence):
    counts = Counter(registration_metrics(topology["cross_file_registrations"]))
    for record in evidence.get("model_confirmation", {}).get("booklets", []):
        for batch in record["batches"]:
            counts.update(row["evidence_class"] for row in batch["decisions"])
    return {
        "direct_evidence_count": counts["direct"],
        "inferred_evidence_count": counts["inferred"],
        "unresolved_relation_count": counts["unresolved"],
        "evidence_summary": dict(counts),
    }


def validate_confirmation_evidence(topology, evidence, report):
    record = evidence.get("model_confirmation")
    if not record:
        return
    if "batches" in record:
        if record["digest"] != confirmation_digest(record["batches"]):
            raise ValueError("confirmation document digest mismatch")
        validate_relation_coverage(record, topology)
        return
    # Older 2.0 station bundles rewrote booklet-local identifiers in place.
    if "relation_uids" not in record:
        return
    if "station_confirmation" in evidence:
        review = evidence["station_confirmation"]["document"]
        if review["digest"] != confirmation_digest(review["batches"]):
            raise ValueError("station confirmation document digest mismatch")
    fields = _relation_assessments(topology)
    for document in record["booklets"]:
        if not document["batches"] and "digest" not in document:
            continue
        if document["digest"] != confirmation_digest(document["batches"]):
            raise ValueError("booklet confirmation document digest mismatch")
        targets = record["relation_uids"][document["booklet_id"]]
        for batch in document["batches"]:
            for decision in batch["decisions"]:
                validate_evidence_class(decision)
                target = targets.get(decision["target_object"])
                if (target, decision["field"]) not in fields:
                    raise ValueError("Missing station relation for booklet confirmation")
    if any(report[key] != value for key, value in station_evidence_report(topology, evidence).items()):
        raise ValueError("Station evidence summary differs from confirmation records")
