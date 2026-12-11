#!/usr/bin/env python3
"""Three-tool MCP surface: discover, extract, read_artifact."""

from mcp.server.fastmcp import FastMCP

import minimal_pipeline as pipeline

mcp = FastMCP("pv_topology", instructions=(
    "Extract one drawing booklet into inverter/MPPT/string/module topology. "
    "discover(source) binds the original and returns a task_id with its page or layout inventory. "
    "extract(task_id, config) runs the extraction once and writes result/topology.json and result/manifest.json. "
    "read_artifact(task_id, role) reads topology, manifest, discovery, result or task JSON. "
    "There are no gates, review steps, audits, locks or revisions: submit the config once and read the result."
))


@mcp.tool()
def discover(source: str, reference_sources: dict[str, str] | None = None,
             label_pattern: str | None = None) -> dict:
    """Bind one drawing and return a task_id with its page or layout inventory."""
    return pipeline.discover(source, reference_sources, label_pattern)


@mcp.tool()
def extract(task_id: str, config: dict | None = None) -> dict:
    """Extract one task and return the written artifacts and topology summary."""
    return pipeline.extract(task_id, config)


@mcp.tool()
def read_artifact(task_id: str, role: str = "topology") -> dict:
    """Read topology, manifest, discovery, result or task JSON for one task."""
    return pipeline.read_artifact(task_id, role)


if __name__ == "__main__":
    mcp.run(transport="stdio")
