"""Cross-booklet matching decisions and their original-drawing evidence."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from copy import deepcopy

from .drawing import uid


REGISTRATION_STATUSES = frozenset({"confirmed", "inferred", "unresolved"})
EVIDENCE_CLASSES = frozenset({"direct", "inferred", "unresolved"})
JUDGMENTS = frozenset({"matched", "not_matched", "uncertain"})
BASIS_FIELDS = ("title", "number", "geometry")
REGISTRATION_FIELDS = frozenset({
    "uid", "left", "right", "judgment", "status", "evidence_class", "basis", "evidence_uids", "reason",
})
ENDPOINT_FIELDS = frozenset({"booklet_id", "unit_uid", "region_id", "object_uid"})


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _endpoint(value, label):
    if not isinstance(value, Mapping) or set(value) != ENDPOINT_FIELDS:
        raise ValueError(f"{label} has an invalid shape")
    result = {"booklet_id": _text(value["booklet_id"], f"{label}.booklet_id")}
    for field in ("unit_uid", "region_id", "object_uid"):
        item = value[field]
        if item is not None:
            item = _text(item, f"{label}.{field}")
        result[field] = item
    if not any(result[field] is not None for field in ("unit_uid", "region_id", "object_uid")):
        raise ValueError(f"{label} must identify a unit, region, or object")
    return result


def _id_set(values):
    if values is None or isinstance(values, frozenset):
        return values
    return frozenset(values)


def _validate_cross_file_registration(document, *, booklet_ids, evidence_ids):
    if not isinstance(document, Mapping) or set(document) != REGISTRATION_FIELDS:
        raise ValueError("cross-file registration has an invalid shape")
    identifier = _text(document["uid"], "registration uid")
    left = _endpoint(document["left"], "left")
    right = _endpoint(document["right"], "right")
    if left["booklet_id"] == right["booklet_id"]:
        raise ValueError("cross-file registration must connect different booklets")
    if document["judgment"] not in JUDGMENTS:
        raise ValueError("cross-file registration has an invalid judgment")
    status = document["status"]
    evidence_class = document["evidence_class"]
    if status not in REGISTRATION_STATUSES or evidence_class not in EVIDENCE_CLASSES:
        raise ValueError("cross-file registration has an invalid status or evidence class")
    if (document["judgment"] == "uncertain") != (status == "unresolved"):
        raise ValueError("cross-file registration judgment and status disagree")
    expected_class = {"confirmed": "direct", "inferred": "inferred", "unresolved": "unresolved"}[status]
    if evidence_class != expected_class:
        raise ValueError("cross-file registration status and evidence class disagree")
    basis = document["basis"]
    if not isinstance(basis, Mapping) or set(basis) != set(BASIS_FIELDS):
        raise ValueError("cross-file registration basis has an invalid shape")
    basis_uids = []
    normalized_basis = {}
    for field in BASIS_FIELDS:
        values = basis[field]
        if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
            raise ValueError(f"cross-file registration basis.{field} must be a list of evidence UIDs")
        normalized_basis[field] = sorted(set(values))
        basis_uids.extend(normalized_basis[field])
    evidence_uids = document["evidence_uids"]
    if not isinstance(evidence_uids, list) or any(not isinstance(item, str) or not item for item in evidence_uids):
        raise ValueError("cross-file registration evidence_uids must be a list")
    evidence_uids = sorted(set(evidence_uids))
    if not set(basis_uids) <= set(evidence_uids):
        raise ValueError("cross-file registration basis is missing from evidence_uids")
    if evidence_ids is not None and not evidence_ids.issuperset(evidence_uids):
        raise ValueError("cross-file registration refers to unknown drawing evidence")
    if booklet_ids is not None and (
        left["booklet_id"] not in booklet_ids or right["booklet_id"] not in booklet_ids
    ):
        raise ValueError("cross-file registration refers to an unknown booklet")
    reason = _text(document["reason"], "cross-file registration reason")
    return {
        "uid": identifier,
        "left": left,
        "right": right,
        "judgment": document["judgment"],
        "status": status,
        "evidence_class": evidence_class,
        "basis": normalized_basis,
        "evidence_uids": evidence_uids,
        "reason": reason,
    }


def validate_cross_file_registration(document, *, booklet_ids=None, evidence_ids=None):
    return _validate_cross_file_registration(
        document,
        booklet_ids=_id_set(booklet_ids),
        evidence_ids=_id_set(evidence_ids),
    )


def validate_cross_file_registrations(documents, *, booklet_ids=None, evidence_ids=None):
    prepared_booklets = _id_set(booklet_ids)
    prepared_evidence = _id_set(evidence_ids)
    return [
        _validate_cross_file_registration(
            row,
            booklet_ids=prepared_booklets,
            evidence_ids=prepared_evidence,
        )
        for row in documents
    ]


def build_cross_file_registration(
    station_id,
    left,
    right,
    *,
    judgment,
    status,
    basis=None,
    evidence_uids=None,
    reason,
):
    if status not in REGISTRATION_STATUSES:
        raise ValueError("cross-file registration has an invalid status")
    document = {
        "uid": uid("registration", station_id, left["booklet_id"], right["booklet_id"], left, right),
        "left": deepcopy(left),
        "right": deepcopy(right),
        "judgment": judgment,
        "status": status,
        "evidence_class": {"confirmed": "direct", "inferred": "inferred", "unresolved": "unresolved"}[status],
        "basis": {field: list((basis or {}).get(field, [])) for field in BASIS_FIELDS},
        "evidence_uids": list(evidence_uids or []),
        "reason": reason,
    }
    return validate_cross_file_registration(document)


def registration_metrics(registrations):
    counts = Counter(row["evidence_class"] for row in registrations)
    return {key: counts.get(key, 0) for key in EVIDENCE_CLASSES}
