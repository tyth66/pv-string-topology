"""Typed MCP arguments for the same operations available from pv_topology.tools."""

from typing import Literal

from pv_topology import tools
from pv_topology.tools import candidate_versions
from pv_topology.workflow import review as review_rules


def register_tools(server, store: tools.TaskStore, tool_errors, glyph_reply):
    def settings(task_id, config):
        if not config or not config.get("corrections"):
            return config
        ledger = store.read_artifact(task_id, "units")
        try:
            issues_doc = store.read_artifact(task_id, "issues")
        except (OSError, ValueError):
            issues_doc = {"issues": []}
        changes = review_rules.expand_review_group_corrections(
            store.task_directory(task_id), ledger, config["corrections"], issues_doc, task_id=task_id)
        return {**config, "corrections": changes}

    @server.tool()
    @tool_errors
    def query_primitives(task_id: str, unit_id: str, kind: Literal["text", "geometry", "rectangles", "filled_cables"],
                         bounds: list[float] | None = None, layers: list[str] | None = None,
                         offset: int = 0, limit: int = 50, fragment: int = 0) -> dict:
        """Inspect original PDF words/paths or CAD entities, optionally by bounds and CAD layers.
        PDF rectangles returns {seqnos,bbox} selectors for split outlines. filled_cables returns triangle-pair seqnos and centerline points.
        CAD text detail includes the insertion anchor and estimated text_bbox in drawing XY when available.
        Use display points or drawing XY. Follow next_offset, or concatenate json_fragment using next_fragment.
        No classification or recorded view is required. This does not record a view.
        """
        return tools.query_primitives(store, task_id, unit_id, kind, bounds, layers, offset, limit, fragment)

    @server.tool()
    @tool_errors
    def calibrate_region(task_id: str, unit_id: str, bounds: list[float] | None = None,
                         mode: Literal["pdf", "pdf_access", "cad_polyline", "cad_segmented"] | None = None,
                         offset: int = 0, limit: int = 50, fragment: int = 0) -> dict:
        """Measure wiring choices, or with mode=pdf_access read native PDF access-table parameters before classification.
        Pass bounds to calibrate one crop only; the reply returns pasteable access settings, row/coverage counts and
        bounded details without writing a view or decision.
        """
        return tools.calibrate_region(store, task_id, unit_id, bounds, mode, offset, limit, fragment)

    @server.tool()
    @tool_errors
    def plan_regions(task_id: str, config: dict | None = None) -> dict:
        """Preview region ids, roles, bounds, duplicates and pending units using extract config without writing."""
        return tools.plan_regions(store, task_id, settings(task_id, config))

    @server.tool()
    @tool_errors
    def trial_regions(task_id: str, region_ids: list[str], config: dict | None = None) -> dict:
        """Measure selected wiring or access regions with plan_regions config. Returns an isolated trial_id."""
        return tools.trial_regions(store, task_id, region_ids, settings(task_id, config))

    @server.tool()
    @tool_errors
    def read_trial(task_id: str, trial_id: str, region_id: str,
                   section: Literal["calibration", "modules", "routes", "labels", "rows", "unresolved"],
                   offset: int = 0, limit: int = 50, fragment: int = 0) -> dict:
        """Inspect regional evidence before selection. Follow next_offset or next_fragment for large records."""
        return tools.read_trial(store, task_id, trial_id, region_id, section, offset, limit, fragment)

    @server.tool()
    @tool_errors
    def trial_glyphs(task_id: str, trial_id: str, region_id: str, page: int | None = None):
        """List isolated trial glyph sheets or return a numbered PNG. Rerun wiring with config.glyph_map."""
        return glyph_reply(tools.trial_glyphs(store, task_id, trial_id, region_id, page))

    @server.tool()
    @tool_errors
    def merge_regions(task_id: str, selections: dict[str, str] | None = None, config: dict | None = None,
                      base_candidate_id: str | None = None) -> dict:
        """Map every region_id to its chosen trial_id. Supply matching settings and corrections in extract config.
        To revise a validated candidate, supply base_candidate_id and config.corrections.
        Replayed wiring_observations on a base replace just the specified wiring regions and their local corrections.
        Returns a candidate_id for read_candidate and match_access. No official artifacts are replaced.
        """
        if base_candidate_id is None:
            config = settings(task_id, config)
        return tools.merge_regions(store, task_id, selections, config, base_candidate_id=base_candidate_id)

    @server.tool()
    @tool_errors
    def match_access(task_id: str, candidate_id: str) -> dict:
        """Join access tables and apply electrical corrections after merge_regions, including wiring-only stations."""
        return tools.match_candidate(store, task_id, candidate_id)

    @server.tool()
    @tool_errors
    def compile_topology(task_id: str, candidate_id: str) -> dict:
        """Compile ordered strings, edges and electrical connections after match_access."""
        return tools.compile_candidate(store, task_id, candidate_id)

    @server.tool()
    @tool_errors
    def validate_topology(task_id: str, candidate_id: str) -> dict:
        """Check the compiled candidate against the entire booklet. Returns coverage and grouped conflicts."""
        return tools.validate_candidate(store, task_id, candidate_id)

    @server.tool()
    @tool_errors
    def read_candidate(task_id: str, candidate_id: str,
                       section: Literal["strings", "topology", "manifest", "issues", "investigation", "routes", "labels",
                                        "access_rows", "unresolved"] = "strings",
                       string_id: str | None = None, page: int | None = None,
                       offset: int = 0, limit: int = 50, fragment: int = 0) -> dict:
        """Inspect merged routes, matched rows, compiled strings or validated issues.
        investigation lists open questions in priority order. Pass each views entry to view_unit to inspect
        the original. wiring_targets lists possible wiring region_id and route_id pairs for corrections.
        Repeated string labels can yield multiple targets. A finding alone does not register a view or resolve the issue.
        Use page for strings and single-string topology/manifest detail. Other lists use offset and fragment.
        """
        return tools.read_candidate(store, task_id, candidate_id, section, string_id, page, offset, limit, fragment)

    @server.tool()
    @tool_errors
    def list_candidates(task_id: str) -> dict:
        """List isolated candidate snapshots, validation state and the current selection."""
        return candidate_versions.list_candidates(store, task_id)

    @server.tool()
    @tool_errors
    def diff_candidates(task_id: str, candidate_a: str, candidate_b: str) -> dict:
        """Compare two candidate snapshots by stable string, module and issue identity."""
        return candidate_versions.diff_candidates(store, task_id, candidate_a, candidate_b)

    @server.tool()
    @tool_errors
    def select_candidate(task_id: str, candidate_id: str, rationale: str,
                         evidence_refs: list[dict]) -> dict:
        """Record an evidence-backed choice among valid candidates using viewed original source_refs."""
        return candidate_versions.select_candidate(
            store, task_id, candidate_id, rationale=rationale, evidence_refs=evidence_refs
        )

    @server.tool()
    @tool_errors
    def commit_candidate(task_id: str, candidate_id: str, rationale: str | None = None,
                         evidence_refs: list[dict] | None = None) -> dict:
        """Publish a reviewed and validated station. Only the coordinating agent should call this tool.
        Supply both rationale and evidence_refs to record the original-image choice among candidates.
        """
        return tools.commit_candidate(
            store, task_id, candidate_id, rationale=rationale, evidence_refs=evidence_refs
        )

    @server.tool()
    @tool_errors
    def review_evidence(task_id: str, groups: list[str], mode: Literal["original", "comparison"] = "original",
                        page: int = 1):
        """View grouped issue evidence as original or comparison images.
        Returned original tiles are recorded as viewed evidence and a review_ref identifies them.
        Comparison tiles explain the extraction and cannot close issues. Large groups return pages;
        follow next_page with the same groups and mode.
        """
        from pv_topology.interfaces import operations

        return operations.review_evidence(task_id, groups, mode, page)
