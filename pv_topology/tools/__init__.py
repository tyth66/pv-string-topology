"""Composable PV drawing tools. Bind task operations to an explicit TaskStore."""

from pv_topology.workspace import TaskStore

from .booklet import classify_units, discover, read_artifact, view_unit
from .candidates import (
    commit_candidate, compile_candidate, match_candidate, merge_regions, read_candidate, validate_candidate,
)
from .comparison import compare_mppts
from .extraction import extract
from .inspection import calibrate_region, query_primitives
from .planning import ExtractionPlan, prepare_plan
from .regions import RegionObservations, measure_regions
from .review import review_evidence
from .station import compile_topology, match_access, merge_wiring, station_page
from .trials import plan_regions, read_trial, trial_glyphs, trial_regions
from .validation import validate_station

__all__ = [
    "TaskStore", "discover", "view_unit", "classify_units", "extract", "read_artifact",
    "query_primitives", "calibrate_region", "plan_regions", "trial_regions", "read_trial", "trial_glyphs",
    "merge_regions", "match_candidate", "compile_candidate", "validate_candidate", "read_candidate", "commit_candidate",
    "ExtractionPlan", "RegionObservations", "prepare_plan", "measure_regions",
    "station_page", "merge_wiring", "match_access", "compile_topology", "validate_station",
    "review_evidence", "compare_mppts",
]
