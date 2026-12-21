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
    "merge_station_snapshots",
    "issue_can_defer",
    "validate_unresolved_candidates",
    "stamp_artifact",
    "validate_artifact",
    "validate_task_record",
]
