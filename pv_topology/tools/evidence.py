"""Compatibility imports for callers of the original evidence API."""

from pv_topology.workflow.evidence import (
    _view_records as _view_records,
    _reference_unit as _reference_unit,
    _source_matches as _source_matches,
    _nonoverlay_view_matches as _nonoverlay_view_matches,
    _bbox_distance as _bbox_distance,
    _view_reference_hint as _view_reference_hint,
    _view_reference_error as _view_reference_error,
    _same_original_area as _same_original_area,
    _issue_unit as _issue_unit,
    requires_full_coverage as requires_full_coverage,
    _validate_evidence as _validate_evidence,
    _validate_declared_total_source as _validate_declared_total_source,
    _access_table_source_error as _access_table_source_error,
    _validate_access_table_sources as _validate_access_table_sources,
    VIEW_REF_FIELDS as VIEW_REF_FIELDS,
    REVERSE_COVERAGE_ISSUE_TYPES as REVERSE_COVERAGE_ISSUE_TYPES,
)
