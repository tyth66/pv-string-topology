"""Stable contracts for task artifacts."""

from .artifacts import (
    ARTIFACT_PATHS,
    ARTIFACT_ROLES,
    ARTIFACT_SCHEMA_VERSIONS,
    TASK_SCHEMA_VERSION,
    stamp_artifact,
    validate_artifact,
    validate_task_record,
)
from .issues import (
    ACCESS_REVIEW_TYPES,
    CORRECTION_TYPES,
    DEFER_AFTER_REVIEW_TYPES,
    ELECTRICAL_ISSUE_FIELDS,
    GENERIC_REVIEW_TYPES,
    HANDLED_ISSUE_TYPES,
    IGNORED_ISSUE_TYPES,
    ISSUE_CANDIDATE_FIELDS,
    NON_DEFERRABLE_ISSUE_TYPES,
    issue_can_defer,
    validate_unresolved_candidates,
)
from .units import EXTRACTION_ROLES, UNIT_DECISIONS, UNIT_ROLES
from .station_job import build_station_job, legacy_station_job, validate_station_job
from .registration import (
    build_cross_file_registration,
    registration_metrics,
    validate_cross_file_registration,
)
from .entity_candidates import (
    build_match_decision,
    candidate_uid,
    match_decision_metrics,
    validate_entity_candidate,
    validate_entity_candidate_graph,
    validate_entity_node,
    validate_match_decision,
)
from .station_registry import (
    build_entity_candidate_graph,
    build_station_entity_registry,
    collect_entity_nodes,
    validate_station_entity_registry,
)
from .station_review_state import (
    advance_station_review_state,
    new_station_review_state,
    validate_station_review_state,
)
from .station_merge import merge_station_snapshots

__all__ = [
    "ARTIFACT_PATHS",
    "ARTIFACT_ROLES",
    "ARTIFACT_SCHEMA_VERSIONS",
    "TASK_SCHEMA_VERSION",
    "ACCESS_REVIEW_TYPES",
    "CORRECTION_TYPES",
    "DEFER_AFTER_REVIEW_TYPES",
    "ELECTRICAL_ISSUE_FIELDS",
    "EXTRACTION_ROLES",
    "GENERIC_REVIEW_TYPES",
    "HANDLED_ISSUE_TYPES",
    "IGNORED_ISSUE_TYPES",
    "ISSUE_CANDIDATE_FIELDS",
    "NON_DEFERRABLE_ISSUE_TYPES",
    "UNIT_DECISIONS",
    "UNIT_ROLES",
    "build_station_job",
    "legacy_station_job",
    "validate_station_job",
    "build_cross_file_registration",
    "registration_metrics",
    "validate_cross_file_registration",
    "build_match_decision",
    "candidate_uid",
    "match_decision_metrics",
    "validate_entity_candidate",
    "validate_entity_candidate_graph",
    "validate_entity_node",
    "validate_match_decision",
    "build_entity_candidate_graph",
    "build_station_entity_registry",
    "collect_entity_nodes",
    "validate_station_entity_registry",
    "advance_station_review_state",
    "new_station_review_state",
    "validate_station_review_state",
    "merge_station_snapshots",
    "issue_can_defer",
    "validate_unresolved_candidates",
    "stamp_artifact",
    "validate_artifact",
    "validate_task_record",
]
