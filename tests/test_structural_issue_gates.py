"""Structural module ownership issues must match the deterministic delivery gate."""

import json

import pytest

pytest.importorskip("pydantic")
pymupdf = pytest.importorskip("pymupdf")

from mcp.server.mcpserver.exceptions import ToolError

from pv_agent.delivery import _check_strings, inspect_delivery
from pv_topology import tools
from pv_topology.contracts import NON_DEFERRABLE_ISSUE_TYPES, issue_can_defer
from pv_topology.extract.region_extraction import fingerprint
from pv_topology.interfaces import mcp_server
from pv_topology.topology.checks import collect_issues
from pv_topology.topology.compile import compile_manifest
from pv_topology.topology.corrections import review_issues, update_changes
from pv_topology.workflow import pipeline
from pv_topology.workflow.issues import expand_group_decisions
from test_minimal_compile import duplicate_manifest
from test_minimal_pipeline import wiring_config


PROVENANCE = {"tool": "extract", "model": "synthetic-test", "rules": 1}


def _three_module_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60, 88):
            page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((25, 45), (84, 45), color=(0, 0.5, 0), width=0.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        document.save(path)


def _files(directory):
    return {path.relative_to(directory): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def _setup_three_module_case(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "WORKSPACE", tmp_path)
    monkeypatch.setattr(pipeline, "RUNS", tmp_path / "runs")
    source = tmp_path / "three.pdf"
    _three_module_pdf(source)
    found = mcp_server.discover(str(source))
    task = found["task_id"]
    viewed = mcp_server.view_unit(task, "P1")
    reference = json.loads(viewed[0].text)["source_ref"]
    mcp_server.classify_units(task, {"P1": {
        "decision": "extract", "roles": ["wiring"],
        "reason": "three visible modules on one page",
    }})
    result = mcp_server.extract(task, wiring_config())
    return tools.TaskStore(tmp_path, runs=tmp_path / "runs"), task, reference, result


def test_unassigned_module_is_non_deferrable_and_blocks_delivery(tmp_path, monkeypatch):
    store, task, reference, initial = _setup_three_module_case(tmp_path, monkeypatch)
    assert initial["status"] == "needs_correction"
    issues_doc = tools.read_artifact(store, task, "issues")
    issues = issues_doc["issues"]
    unassigned = next(item for item in issues if item["type"] == "unassigned_module")
    assert unassigned["can_defer"] is False
    assert unassigned["status"] == "open"
    assert len(unassigned["module_ids"]) == 1
    topology = tools.read_artifact(store, task, "topology")
    assert topology["modules"][unassigned["module_ids"][0]]["string_id"] is None
    assert topology["summary"]["module_count"] == 3
    assert topology["summary"]["assigned_module_count"] == 2
    groups = {group["group"]: group for group in initial["issue_groups"]["groups"]}
    assert groups["unassigned_module"]["open"] == 1

    missing = [item for item in issues
               if item["type"] in {"missing_inverter", "missing_mppt", "missing_terminal"}]
    assert len(missing) == 3
    assert all(item["can_defer"] is True and item["status"] == "open" for item in missing)

    before = _files(store.task_directory(task))
    single = {"type": "unresolved", "issue_id": unassigned["issue_id"],
              "reason": "checked original drawing", "checked_refs": [reference]}
    with pytest.raises(ToolError, match="Only an existing evidence question can be closed as unresolved"):
        mcp_server.extract(task, {"corrections": [single]})
    assert _files(store.task_directory(task)) == before

    group = {"type": "unresolved_group", "group": "unassigned_module",
             "reason": "checked original drawing", "checked_refs": [reference]}
    with pytest.raises(ToolError, match="Only an existing evidence question can be closed as unresolved"):
        mcp_server.extract(task, {"corrections": [group]})
    assert _files(store.task_directory(task)) == before

    legacy = {key: value for key, value in unassigned.items() if key not in {"issue_id", "status"}}
    legacy["can_defer"] = True
    legacy_id = f"{unassigned.get('region_id') or 'book'}-{fingerprint(legacy)[:16]}"
    assert legacy_id != unassigned["issue_id"]
    with pytest.raises(ToolError, match="Only an existing evidence question can be closed as unresolved"):
        mcp_server.extract(task, {"corrections": [{**single, "issue_id": legacy_id}]})
    assert _files(store.task_directory(task)) == before

    for kind in ("missing_inverter", "missing_mppt", "missing_terminal"):
        result = mcp_server.extract(task, {"corrections": [{
            "type": "unresolved_group", "group": kind,
            "reason": "checked original drawing; field is not legible",
            "checked_refs": [reference],
        }]})
        assert result["status"] == "needs_correction"

    updated = {item["type"]: item for item in tools.read_artifact(store, task, "issues")["issues"]}
    for kind in ("missing_inverter", "missing_mppt", "missing_terminal"):
        assert updated[kind]["status"] == "unresolved"
        assert updated[kind]["can_defer"] is True
    assert updated["unassigned_module"]["status"] == "open"
    assert updated["unassigned_module"]["can_defer"] is False

    review = inspect_delivery(store, task, 1, "checked the unassigned module", PROVENANCE)
    assert review.delivery is None
    kinds = [problem["type"] for problem in review.problems]
    assert kinds.count("unassigned_module") == 1
    assert kinds.count("unassigned_modules") == 1
    assert not {"missing_inverter", "missing_mppt", "missing_terminal"} & set(kinds)
    open_problem = next(problem for problem in review.problems if problem["type"] == "unassigned_module")
    assert open_problem["detail"] == "open issue blocks delivery"
    gate_problem = next(problem for problem in review.problems if problem["type"] == "unassigned_modules")
    assert gate_problem["count"] == 1


def test_duplicate_module_ownership_is_non_deferrable_and_matches_gate():
    manifest = duplicate_manifest()
    topology = compile_manifest(manifest)
    reviewed = review_issues(collect_issues(topology, manifest), [], {})
    duplicate = next(item for item in reviewed["issues"]
                     if item["type"] == "duplicate_module_ownership")
    assert duplicate["can_defer"] is False
    assert duplicate["module_ids"] == ["R01C01"]

    decision = {"type": "unresolved", "issue_id": duplicate["issue_id"],
                "reason": "checked original drawing", "checked_refs": [{"page": 1}]}
    with pytest.raises(ValueError, match="Only an existing evidence question can be closed as unresolved"):
        update_changes([], [decision], reviewed["issues"])

    group = {"type": "unresolved_group", "group": "duplicate_module_ownership",
             "reason": "checked original drawing", "checked_refs": [{"page": 1}]}
    expanded = expand_group_decisions([group], lambda: reviewed["issues"])
    assert [item["type"] for item in expanded] == ["unresolved"]
    assert expanded[0]["issue_id"] == duplicate["issue_id"]
    with pytest.raises(ValueError, match="Only an existing evidence question can be closed as unresolved"):
        update_changes([], expanded, reviewed["issues"])

    connections = topology["electrical_topology"]["string_connections"]
    relations = {}
    for name in ("inverter", "mppt", "terminal"):
        counts = {state: sum(row[f"{name}_status"] == state for row in connections)
                  for state in ("confirmed", "inferred", "unresolved")}
        relations[name] = {state: count for state, count in counts.items() if count}
    problems = []
    _check_strings(topology, len(topology["strings"]),
                   {"topology_summary": topology["summary"], "relations": relations}, problems)
    kinds = {problem["type"] for problem in problems}
    assert {"missing_route_evidence", "unassigned_modules"} <= kinds
    unassigned = next(problem for problem in problems if problem["type"] == "unassigned_modules")
    assert unassigned["examples"] == ["R01C01"]


def test_non_deferrable_contract_stays_limited_to_structural_ownership():
    for kind in ("unassigned_module", "duplicate_module_ownership"):
        assert kind in NON_DEFERRABLE_ISSUE_TYPES
        assert issue_can_defer(kind) is False
    for kind in ("count_mismatch", "declared_total_mismatch", "missing_inverter", "missing_mppt",
                 "missing_terminal", "duplicate_member_in_route", "membership_only"):
        assert kind not in NON_DEFERRABLE_ISSUE_TYPES
        assert issue_can_defer(kind) is True
