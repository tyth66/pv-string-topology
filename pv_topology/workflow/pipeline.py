"""Legacy workspace defaults for the runner and five-tool MCP interface."""

from pathlib import Path

from pv_topology import tools
from pv_topology.extract.access.region import apply_region_access
from pv_topology.extract.calibration import pdf_overlap_review as pdf_overlap_review
from pv_topology.extract.sources import source_info as source_info
from pv_topology.tools.evidence import (
    _nonoverlay_view_matches as _nonoverlay_view_matches,
    _validate_evidence as _validate_evidence,
)
from pv_topology.tools.regions import run_regions as _run_regions  # noqa: F401
from pv_topology.tools.validation import _coverage as _coverage
from pv_topology.topology.compile import read_json as read_json, write_json as write_json
from pv_topology.workspace import TaskStore


WORKSPACE = Path.cwd().resolve()
RUNS = WORKSPACE / "runs"


def task_store():
    """Return a TaskStore bound to the current compatibility workspace paths."""
    return TaskStore(WORKSPACE, runs=RUNS)


def discover(source, reference_sources=None, label_pattern=None):
    return tools.discover(task_store(), source, reference_sources, label_pattern)


def view_unit(task_id, unit_id, bbox=None, scale=2.0, overlay=False):
    return tools.view_unit(task_store(), task_id, unit_id, bbox, scale, overlay)


def classify_units(task_id, decisions):
    return tools.classify_units(task_store(), task_id, decisions)


def extract(task_id, config=None, *, use_cache=True):
    return tools.extract(task_store(), task_id, config, join=apply_region_access, use_cache=use_cache)


def read_artifact(task_id, role):
    return tools.read_artifact(task_store(), task_id, role)
