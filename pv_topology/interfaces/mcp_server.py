#!/usr/bin/env python3
"""MCP interface for booklet extraction and optional composable drawing tools."""

import argparse
from functools import wraps
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from pv_topology.interfaces import operations
from pv_topology.workspace import TaskStore

STORE = TaskStore(Path.cwd())

mcp = MCPServer("pv_topology", instructions=(
    "Extract one drawing booklet into inverter/MPPT/string/module topology. "
    "discover(source, semantic_profile) binds the original and returns a task_id with one unit per page or layout, plus measured "
    "candidate signals and a viewing priority; it proposes no decision. "
    "semantic_profile contains only drawing vocabulary and identifier patterns, so the same extractor can adapt to "
    "different title, header and CAD table conventions without changing topology rules. "
    "view_unit(task_id, unit_id) renders and records a page or layout, and its source_ref locates that exact "
    "original crop. classify_units(task_id, units) stores each viewed unit's decision, roles and reason. "
    "extract(task_id, config) measures parameters, merges regional evidence and checks the whole station; its "
    "reply carries issue_groups, a compact root-cause summary of the open issues. "
    "read_artifact(task_id, role) reads a saved artifact, one artifact or one issue group at a time. "
    "When trial_regions is available, you may independently inspect primitives, calibrate regions, compare "
    "trials and merge chosen trials into a candidate. Match, compile and validate it before commit_candidate. "
    "Use list_candidates and diff_candidates to compare validated candidates, return to the original image "
    "to check the differences, then record the choice with select_candidate or commit_candidate using viewed "
    "non-overlay source_ref evidence and a rationale. "
    "Submit structured changes through extract(config={\"revisions\": [...]}) with revision_id, action, target, "
    "change, basis and source_ref; when invalidations are returned, re-analyze affected targets before delivery. "
    "Review every unit, inspect issue_groups and correct only "
    "what the original shows. Correct a problem directly in extract by submitting label, route, access_row or "
    "electrical corrections with basis and source_ref. Enter a printed access table as structured rows with the "
    "region's table spec instead of transcribing labels from the overview. Inspect the original before quoting "
    "ratings or counts. Classify a unit only after viewing it, with a reason naming its visible purpose, and keep "
    "one complete wiring set. After each extract, check module_check and topology_summary against the original "
    "and re-extract until they agree. Defer only exhausted evidence, either one issue_id or a whole issue group, "
    "with a reason and checked_refs that cover the source of every issue deferred. "
    "Report completed, completed_with_unresolved or failed with scope and evidence."
))


def _tool_errors(fn):
    """Keep validation messages visible; MCP 2 otherwise hides unexpected exceptions."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            token = operations.bound_store.set(STORE)
            try:
                result = fn(*args, **kwargs)
            finally:
                operations.bound_store.reset(token)
            if isinstance(result, list):
                return [Image(data=v.data, format="png") if isinstance(v, operations.Image)
                        else TextContent(type="text", text=v.text) for v in result]
            return result
        except ToolError:
            raise
        except Exception as error:
            raise ToolError(str(error)) from error
    return wrapped


discover = mcp.tool()(_tool_errors(operations.discover))
view_unit = mcp.tool()(_tool_errors(operations.view_unit))
classify_units = mcp.tool()(_tool_errors(operations.classify_units))
extract = mcp.tool()(_tool_errors(operations.extract))
read_artifact = mcp.tool()(_tool_errors(operations.read_artifact))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--professional", action="store_true", help="Expose composable drawing and station tools")
    if parser.parse_args().professional:
        from pv_topology.interfaces.professional import register_tools

        register_tools(mcp, STORE, _tool_errors, operations._glyph_reply)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
