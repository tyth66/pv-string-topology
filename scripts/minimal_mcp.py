#!/usr/bin/env python3
"""Five-tool MCP surface: discover, view_unit, classify_units, extract, read_artifact."""

import json

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import TextContent

import minimal_pipeline as pipeline

mcp = FastMCP("pv_topology", instructions=(
    "Extract one drawing booklet into inverter/MPPT/string/module topology. "
    "discover(source) binds the original and returns a task_id with one unit per page or layout, plus measured "
    "candidate signals and a viewing priority. It does not propose a decision. "
    "view_unit(task_id, unit_id) renders and records that page or layout so the agent can decide whether it is "
    "wiring, access, system, drawing, notes, duplicate or irrelevant. "
    "classify_units(task_id, units) stores those decisions. A unit counts as classified only when it has been "
    "viewed and its decision carries a non-empty reason describing its purpose and visible features. Unviewed or "
    "reason-less units stay in pending, and scope regions, unit bounds or access tables cannot classify a unit on "
    "their own. Check pending, wiring_units, access_units and duplicate_of before extraction. "
    "Compare overview and detail views by array gaps, endpoints and labels. Keep one complete wiring set. "
    "Inspect the original before quoting ratings or counts. Check scan_review pages: use reference/system "
    "for abbreviated circuit diagrams, or supply raster_wiring for full-page scanned arrays. "
    "Match system evidence to physical routes using electrical corrections with source_ref. "
    "Use regions for mixed sheets. extract(task_id) measures parameters, merges regional evidence and checks "
    "the whole station. For needs_classification handle pending_units. For needs_correction read_artifact "
    "with role issues, inspect original crops and submit only config.corrections to extract on the same task. "
    "Use the supplied region_id and route_id. Defer only exhausted evidence with issue_id, reason and checked_refs. "
    "Report completed, completed_with_unresolved or failed with scope and evidence."
))


@mcp.tool()
def discover(source: str, reference_sources: dict[str, str] | None = None,
             label_pattern: str | None = None) -> dict:
    """Bind one drawing and return a task_id with one unit per page or layout."""
    return pipeline.discover(source, reference_sources, label_pattern)


@mcp.tool()
def view_unit(task_id: str, unit_id: str, bbox: list[float] | None = None, scale: float = 2.0, overlay: bool = False):
    """Inspect a page or layout. Reuse the returned source_ref for the exact view, without rescaling its bounds."""
    data, meta = pipeline.view_unit(task_id, unit_id, bbox, scale, overlay)
    return [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
            Image(data=data, format="png")]


@mcp.tool()
def classify_units(task_id: str, units: dict) -> dict:
    """Classify viewed pages or layouts. Give the visible purpose and distinguishing features in reason.

    Omit names and quantities from reason by default. Zoom the original before citing building or equipment IDs.
    Check wiring_units, access_units and duplicate_of for overlapping views before calling extract separately.
    For overlap_review zoom and compare gaps, endpoints and labels on all listed pages, including reference views.
    label_counts lists complete three-line label candidates per page. When coverage is equivalent and one page
    has more complete labels, extract from that page and keep the others as references; never infer missing text
    or copy overview text into a detail page.
    Zero text matches do not rule out outlined labels.
    Mark confirmed duplicate views with duplicate_of. Equal outline counts alone do not establish overlap.
    Resolve access_review by supplying access.row_tolerance_pt and access.column_tolerance_pt for PDF tables.
    Supply the verified booklet total once in extract's config.declared_totals.
    For PDF tables with a 逆变器编号 column, omit inverter_id_pattern to read each section's native cell.
    """
    return pipeline.classify_units(task_id, units)


@mcp.tool()
def extract(task_id: str, config: dict | None = None) -> dict:
    """Extract regions or apply corrections and recompute station checks.

    Start with no config or only declared_totals (module_count and the unchanged source_ref from view_unit).
    Inspect module_check after merging. Use issues to locate conflicting counts.
    Only select names defined in config.parameters. A single group needs no by_role.
    For outline_review send config.outline_reviews keyed by region_id with a list of exclusions (seqnos, reason).
    Use [] to keep all reviewed outlines. Measured parameters are reused automatically.
    Each electrical entry in config.corrections needs region_id, route_id, basis and
    at least one of inverter_id, mppt, terminal. Include source_ref and mark inferences with status="inferred".
    """
    return pipeline.extract(task_id, config)


@mcp.tool()
def read_artifact(task_id: str, role: str = "topology") -> dict:
    """Read topology, manifest, issues, corrections, labels, discovery, units, result or task."""
    return pipeline.read_artifact(task_id, role)


if __name__ == "__main__":
    mcp.run(transport="stdio")
