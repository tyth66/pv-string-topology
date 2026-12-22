"""Shared status and evidence-class contract."""

from __future__ import annotations


RESOLUTION_STATUSES = frozenset({"confirmed", "inferred", "unresolved"})
EVIDENCE_CLASSES = frozenset({"direct", "inferred", "unresolved"})
EVIDENCE_FOR_STATUS = {
    "confirmed": "direct",
    "inferred": "inferred",
    "unresolved": "unresolved",
}


def validate_status_evidence(status, evidence_class, *, label="decision"):
    expected = EVIDENCE_FOR_STATUS.get(status)
    if expected is None:
        raise ValueError(f"{label} status is invalid")
    if evidence_class not in EVIDENCE_CLASSES:
        raise ValueError(f"{label} evidence_class is invalid")
    if evidence_class != expected:
        raise ValueError(f"{status} evidence_class must use {expected}")
