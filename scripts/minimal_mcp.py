#!/usr/bin/env python3
"""Five-tool MCP surface: discover, view_unit, classify_units, extract, read_artifact."""

import json

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import TextContent

import minimal_pipeline as pipeline

mcp = FastMCP("pv_topology", instructions=(
    "Extract one drawing booklet into inverter/MPPT/string/module topology. "
    "discover(source) binds the original and returns a task_id with one unit per page or layout, plus measured signals. "
    "view_unit(task_id, unit_id) renders a page or layout so the agent can decide whether it is wiring, access, "
    "system, drawing, notes, duplicate or irrelevant. classify_units(task_id, units) stores those decisions. "
    "Classify every unit and check the unclassified count before extraction. "
    "extract(task_id, config) runs each classified wiring unit with its own parameters when scope.regions is "
    "omitted, records unit_results and continues past failed units, or uses explicit scope.regions when given. "
    "Check unit_results and topology.unresolved even when status is done. "
    "For missing PDF labels, read_artifact(task_id, 'labels') gives crops to inspect with view_unit. "
    "Resubmit the full decision for each affected unit with its labels, then rerun extract on the same task."
))


@mcp.tool()
def discover(source: str, reference_sources: dict[str, str] | None = None,
             label_pattern: str | None = None) -> dict:
    """Bind one drawing and return a task_id with one unit per page or layout."""
    return pipeline.discover(source, reference_sources, label_pattern)


@mcp.tool()
def view_unit(task_id: str, unit_id: str, bbox: list[float] | None = None, scale: float = 2.0):
    """Render one page or layout to confirm its role."""
    data, meta = pipeline.view_unit(task_id, unit_id, bbox, scale)
    return [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
            Image(data=data, format="png")]


@mcp.tool()
def classify_units(task_id: str, units: dict) -> dict:
    """Store agent decisions per unit: roles, decision extract/reference/ignore, optional duplicate_of."""
    return pipeline.classify_units(task_id, units)


@mcp.tool()
def extract(task_id: str, config: dict | None = None) -> dict:
    """Extract one task and return the written artifacts and topology summary."""
    return pipeline.extract(task_id, config)


@mcp.tool()
def read_artifact(task_id: str, role: str = "topology") -> dict:
    """Read topology, manifest, labels, discovery, units, result or task JSON for one task."""
    return pipeline.read_artifact(task_id, role)


if __name__ == "__main__":
    mcp.run(transport="stdio")
