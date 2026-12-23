"""Central issue and correction type rules shared by pipeline and automation."""

from __future__ import annotations

MODULE_COUNT_FIELD = "module_count"
MODULE_COUNT_MISMATCH = MODULE_COUNT_FIELD + "_mismatch"
MODULE_COUNT_CONFLICTS = frozenset({
    MODULE_COUNT_MISMATCH, "access_table_count_conflict", "count_mismatch", "pdf_plan_count",
})


NON_DEFERRABLE_ISSUE_TYPES = frozenset({
    "unit_failed", "unclassified", "stale_correction", "empty_scope", "missing_result",
    "source_changed", "no_calibration", "invalid_continuation", "membership_inconsistency",
    "order_inconsistency", "edge_inconsistency", "module_string_mismatch",
    "series_index_mismatch", "station_unassigned",
    "duplicate_module_ownership", "original_order_conflict", "unretained_duplicate", "duplicate_wiring_mismatch",
    "original_access_conflict", "original_geometry_conflict", "access_column_mismatch",
    "original_path_membership", "original_label_binding_conflict",
})

ELECTRICAL_ISSUE_FIELDS = {
    "missing_inverter": "inverter_id", "inferred_inverter": "inverter_id",
    "missing_mppt": "mppt", "inferred_mppt": "mppt",
    "missing_terminal": "terminal", "inferred_terminal": "terminal",
}
ISSUE_CANDIDATE_FIELDS = {
    "missing_inverter": "candidate_inverter_ids",
    "missing_mppt": "candidate_mppts",
    "missing_terminal": "candidate_terminals",
}
HANDLED_ISSUE_TYPES = frozenset({"missing_label", *ELECTRICAL_ISSUE_FIELDS})
DEFER_AFTER_REVIEW_TYPES = frozenset({"no_labels"})
ACCESS_REVIEW_TYPES = frozenset({
    "access_row_missing", "access_row_unmatched", "access_table_conflict",
    "access_table_count_conflict", "shared_access_row", "access_column_mismatch",
})
GENERIC_REVIEW_TYPES = frozenset({"unresolved"})
IGNORED_ISSUE_TYPES = frozenset({"inferred_polarity"})
CORRECTION_TYPES = frozenset({"unresolved", "label", "route", "access_row", "electrical", "continuation"})


def issue_can_defer(issue_type: str, issue: dict | None = None) -> bool:
    """Return whether an evidence question may be closed as unresolved."""
    if (issue_type == "original_access_conflict" and isinstance(issue, dict)
            and issue.get("reason") == "inverter_capacity_disagreement"
            and isinstance(issue.get("capacities"), list) and issue["capacities"]
            and isinstance(issue.get("source_refs"), list) and issue["source_refs"]):
        return True
    return issue_type not in NON_DEFERRABLE_ISSUE_TYPES


def _validate_candidate_values(field: str, values: object) -> list[str]:
    """Return reviewed device candidates, rejecting empty, nested or repeated values."""
    if not isinstance(values, list) or not values:
        raise ValueError(f"{field} must be a non-empty list of device values.")
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError(f"{field} values must be non-empty device strings.")
    if len(set(values)) != len(values):
        raise ValueError(f"{field} must not repeat device values.")
    return list(values)


def validate_unresolved_candidates(issue_type: str, decision: dict) -> tuple[str, list[str]] | None:
    """Validate optional candidates on one unresolved decision for its target issue type."""
    fields = tuple(ISSUE_CANDIDATE_FIELDS.values())
    unknown = sorted(key for key in decision
                     if isinstance(key, str) and key.startswith("candidate_")
                     and key not in fields)
    if unknown:
        raise ValueError(f"Unsupported candidate fields {unknown}.")
    provided = [field for field in fields if field in decision]
    if not provided:
        return None
    expected = ISSUE_CANDIDATE_FIELDS.get(issue_type)
    if expected is None:
        raise ValueError("Candidate fields require a matching missing_inverter, missing_mppt "
                         "or missing_terminal issue.")
    if provided != [expected]:
        raise ValueError(f"{issue_type} unresolved candidates may only use {expected}.")
    return expected, _validate_candidate_values(expected, decision[expected])
