"""Central issue and correction type rules shared by pipeline and automation."""

from __future__ import annotations

NON_DEFERRABLE_ISSUE_TYPES = frozenset({
    "unit_failed", "unclassified", "stale_correction", "empty_scope", "missing_result",
    "source_changed", "no_calibration", "invalid_continuation", "membership_inconsistency",
    "order_inconsistency", "edge_inconsistency", "module_string_mismatch",
    "series_index_mismatch", "station_unassigned",
})

ELECTRICAL_ISSUE_FIELDS = {
    "missing_inverter": "inverter_id", "inferred_inverter": "inverter_id",
    "missing_mppt": "mppt", "inferred_mppt": "mppt",
    "missing_terminal": "terminal", "inferred_terminal": "terminal",
}
HANDLED_ISSUE_TYPES = frozenset({"missing_label", *ELECTRICAL_ISSUE_FIELDS})
DEFER_AFTER_REVIEW_TYPES = frozenset({"no_labels"})
ACCESS_REVIEW_TYPES = frozenset({
    "access_row_missing", "access_row_unmatched", "access_table_conflict",
    "access_table_count_conflict", "shared_access_row",
})
GENERIC_REVIEW_TYPES = frozenset({"unresolved"})
IGNORED_ISSUE_TYPES = frozenset({"inferred_polarity"})
CORRECTION_TYPES = frozenset({"unresolved", "label", "route", "access_row", "electrical", "continuation"})


def issue_can_defer(issue_type: str) -> bool:
    """Return whether an evidence question may be closed as unresolved."""
    return issue_type not in NON_DEFERRABLE_ISSUE_TYPES
