"""Structured candidate submissions for reviewed unresolved electrical issues."""

import asyncio
import json
from copy import deepcopy

import pytest
pytest.importorskip("pydantic_settings")

pydantic = pytest.importorskip("pydantic")
pymupdf = pytest.importorskip("pymupdf")
mcp = pytest.importorskip("mcp")

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from pv_agent.delivery import _check_candidates, inspect_delivery
from pv_topology import tools
from pv_topology.contracts import ISSUE_CANDIDATE_FIELDS
from pv_topology.topology.corrections import review_issues, update_changes
from pv_topology.workflow.query import string_detail
from _mcp_stdio import stdio_server_parameters
from test_minimal_pipeline import wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "synthetic visible string"}
PROVENANCE = {"tool": "extract", "model": "synthetic-test", "rules": 1}
CANDIDATES = {
    "missing_inverter": ["INV-A", "INV-B"],
    "missing_mppt": ["MPPT1", "MPPT2"],
    "missing_terminal": ["PV1", "PV2"],
}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _files(directory):
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _task(root):
    wiring_pdf(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": WIRING})
    assert tools.extract(store, task, wiring_config())["status"] == "needs_correction"
    return store, task, meta["source_ref"]


def _decision(issue, reference, values=None):
    item = {"type": "unresolved", "issue_id": issue["issue_id"],
            "reason": "checked original drawing", "checked_refs": [reference]}
    if values is not None:
        item[ISSUE_CANDIDATE_FIELDS[issue["type"]]] = list(values)
    return item


def _two_string_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=120)
        for y in (40, 70):
            for x in (32, 60):
                page.draw_rect((x, y, x + 20, y + 10), color=(.4, .4, .4), width=.4)
            page.draw_line((25, y + 5), (84, y + 5), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        page.insert_text((34, 71), "Q1-02(2)", fontsize=8)
        document.save(path)


def test_candidates_survive_issue_topology_string_and_delivery_replay(tmp_path):
    store, task, reference = _task(tmp_path)
    initial = tools.read_artifact(store, task, "issues")["issues"]
    issue_ids = {item["type"]: item["issue_id"] for item in initial}
    decisions = [_decision(item, reference, CANDIDATES[item["type"]]) for item in initial]

    result = tools.extract(store, task, {"corrections": decisions})
    assert result["status"] == "completed_with_unresolved"
    issues = tools.read_artifact(store, task, "issues")["issues"]
    by_type = {item["type"]: item for item in issues}
    for kind, expected in CANDIDATES.items():
        field = ISSUE_CANDIDATE_FIELDS[kind]
        assert by_type[kind]["issue_id"] == issue_ids[kind]
        assert by_type[kind]["status"] == "unresolved"
        assert by_type[kind][field] == expected
        assert by_type[kind]["resolution"] == "checked original drawing"
        assert by_type[kind]["checked_refs"] == [reference]

    topology = tools.read_artifact(store, task, "topology")
    assert topology["unresolved"] == issues
    connection = topology["connection_observations"][0]
    assert (connection["inverter_id"], connection["inverter_status"]) == (None, "unresolved")
    assert (connection["mppt"], connection["mppt_status"]) == (None, "unresolved")
    assert (connection["terminal"], connection["terminal_status"]) == (None, "unresolved")
    detail = string_detail(topology, "topology", "Q1-01", None)
    assert {item["type"]: item[ISSUE_CANDIDATE_FIELDS[item["type"]]]
            for item in detail["unresolved"]} == CANDIDATES

    review = inspect_delivery(store, task, 1, "accepted reviewed unresolved candidates", PROVENANCE)
    assert review.problems == []
    assert review.delivery.status == "completed_with_unresolved"
    replay = inspect_delivery(store, task, 1, "accepted reviewed unresolved candidates", PROVENANCE)
    assert replay.delivery.version == review.delivery.version


def test_candidates_can_be_modified_dropped_or_revoked(tmp_path):
    store, task, reference = _task(tmp_path)
    initial = tools.read_artifact(store, task, "issues")["issues"]
    issue_ids = {item["type"]: item["issue_id"] for item in initial}
    tools.extract(store, task, {"corrections": [
        _decision(item, reference, CANDIDATES[item["type"]]) for item in initial]})

    revised = {
        "missing_inverter": ["INV-C"],
        "missing_mppt": ["MPPT9"],
        "missing_terminal": ["PV9"],
    }
    tools.extract(store, task, {"corrections": [
        _decision(item, reference, revised[item["type"]]) for item in initial]})
    issues = {item["type"]: item for item in tools.read_artifact(store, task, "issues")["issues"]}
    for kind, expected in revised.items():
        field = ISSUE_CANDIDATE_FIELDS[kind]
        assert issues[kind]["issue_id"] == issue_ids[kind]
        assert issues[kind][field] == expected
    assert inspect_delivery(store, task, 1, "revised reviewed candidates", PROVENANCE).problems == []

    tools.extract(store, task, {"corrections": [_decision(item, reference) for item in initial]})
    issues = {item["type"]: item for item in tools.read_artifact(store, task, "issues")["issues"]}
    for kind in CANDIDATES:
        assert issues[kind]["issue_id"] == issue_ids[kind]
        assert issues[kind]["status"] == "unresolved"
        assert ISSUE_CANDIDATE_FIELDS[kind] not in issues[kind]
    assert inspect_delivery(store, task, 1, "unresolved without guessed candidates", PROVENANCE).problems == []

    revoked = tools.extract(store, task, {"corrections": [
        {"type": "unresolved", "issue_id": item["issue_id"], "remove": True} for item in initial]})
    assert revoked["status"] == "needs_correction"
    issues = {item["type"]: item for item in tools.read_artifact(store, task, "issues")["issues"]}
    assert {kind: item["status"] for kind, item in issues.items()} == {kind: "open" for kind in CANDIDATES}
    assert all(ISSUE_CANDIDATE_FIELDS[kind] not in issues[kind] for kind in CANDIDATES)


def test_invalid_or_stale_candidate_submissions_leave_artifacts_unchanged(tmp_path):
    store, task, reference = _task(tmp_path)
    initial = tools.read_artifact(store, task, "issues")["issues"]
    missing_mppt = next(item for item in initial if item["type"] == "missing_mppt")
    base = _decision(missing_mppt, reference, ["MPPT1"])
    before = _files(store.task_directory(task))
    for change in (
        {**base, "candidate_mppts": []},
        {**base, "candidate_mppts": ["MPPT1", "MPPT1"]},
        {**base, "candidate_mppts": [["MPPT1"]]},
        {**base, "candidate_mppts": [1]},
        {**base, "candidate_terminals": ["PV1"]},
        {**base, "candidate_counts": [2]},
        {**base, "checked_refs": [{**reference, "source_id": "other"}]},
        {**base, "checked_refs": [{**reference, "bbox": [900, 900, 999, 999]}]},
        {**base, "issue_id": "P1-R1-deadbeefdeadbeef"},
    ):
        with pytest.raises(ValueError):
            tools.extract(store, task, {"corrections": [change]})
        assert _files(store.task_directory(task)) == before

    issue = {"issue_id": "i1", "type": "missing_mppt", "can_defer": True}
    unresolved = {"type": "unresolved", "issue_id": "i1", "reason": "checked",
                  "checked_refs": [{"page": 1}]}
    for bad in (
        {"candidate_mppts": []},
        {"candidate_mppts": "MPPT1"},
        {"candidate_mppts": ["MPPT1", "MPPT1"]},
        {"candidate_mppts": [1]},
        {"candidate_mppts": [{"id": "MPPT1"}]},
        {"candidate_mppts": ["  "]},
        {"candidate_mppts": ["MPPT1"], "candidate_terminals": ["PV1"]},
        {"candidate_terminals": ["PV1"]},
        {"candidate_counts": [2]},
    ):
        with pytest.raises(ValueError):
            update_changes([], [{**unresolved, **bad}], [issue])
    for kind, field in (("missing_mppt", "candidate_inverter_ids"),
                        ("missing_inverter", "candidate_mppts"),
                        ("access_table_conflict", "candidate_mppts")):
        with pytest.raises(ValueError):
            update_changes([], [{**unresolved, field: ["A"]}], [{**issue, "type": kind}])
    with pytest.raises(ValueError):
        update_changes([], [{**unresolved, "candidate_mppts": ["MPPT1"]}],
                       [{**issue, "type": "empty_scope", "can_defer": False}])


def test_unresolved_group_candidates_via_mcp(tmp_path):
    _two_string_pdf(tmp_path / "two.pdf")

    async def scenario():
        server = stdio_server_parameters(tmp_path)
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tool = next(item for item in (await session.list_tools()).tools if item.name == "extract")
            assert {"candidate_inverter_ids", "candidate_mppts", "candidate_terminals"} <= set(
                tool.description.replace(",", " ").split())

            async def call(name, **arguments):
                response = await session.call_tool(name, arguments)
                assert not response.is_error, response.content[0].text
                return json.loads(response.content[0].text)

            task = (await call("discover", source="two.pdf"))["task_id"]
            view = await call("view_unit", task_id=task, unit_id="P1")
            await call("classify_units", task_id=task, units={"P1": WIRING})
            await call("extract", task_id=task, config=wiring_config())
            initial = (await call("read_artifact", task_id=task, role="issues"))["issues"]
            mppt_ids = {item["issue_id"] for item in initial if item["type"] == "missing_mppt"}
            assert len(mppt_ids) == 2
            group = {"type": "unresolved_group", "group": "missing_mppt",
                     "reason": "checked original table", "checked_refs": [view["source_ref"]]}
            before = _files(tmp_path)
            for change in (
                {**group, "candidate_terminals": ["PV1", "PV2"]},
                {**group, "candidate_counts": [2]},
                {**group, "group": "missing_mppt_unknown"},
            ):
                failed = await session.call_tool("extract", {"task_id": task,
                                                             "config": {"corrections": [change]}})
                assert failed.is_error
                assert _files(tmp_path) == before
            combined = await session.call_tool("extract", {"task_id": task, "config": {"corrections": [
                {"type": "electrical", "region_id": "P1-R1", "route_id": "Q1-01",
                 "mppt": "MPPT1", "basis": "label", "status": "inferred"},
                {**group, "candidate_mppts": ["MPPT1", "MPPT2"]},
            ]}})
            assert combined.is_error
            assert _files(tmp_path) == before

            await call("extract", task_id=task, config={"corrections": [
                {**group, "candidate_mppts": ["MPPT1", "MPPT2"]}]})
            issues = (await call("read_artifact", task_id=task, role="issues"))["issues"]
            resolved = [item for item in issues if item["type"] == "missing_mppt"]
            assert {item["issue_id"] for item in resolved} == mppt_ids
            assert all(item["status"] == "unresolved" and item["candidate_mppts"] == ["MPPT1", "MPPT2"]
                       and item["checked_refs"] == [view["source_ref"]] for item in resolved)
            detail = await call("read_artifact", task_id=task, role="topology", string_id="Q1-01")
            assert any(item["issue_id"] in mppt_ids and item.get("candidate_mppts") == ["MPPT1", "MPPT2"]
                       for item in detail["unresolved"])

    asyncio.run(scenario())


def test_native_candidates_and_persisted_boundaries(tmp_path):
    store, task, reference = _task(tmp_path)
    initial = tools.read_artifact(store, task, "issues")["issues"]
    tools.extract(store, task, {"corrections": [
        _decision(item, reference, CANDIDATES[item["type"]]) for item in initial]})
    assert inspect_delivery(store, task, 1, "reviewed unresolved candidates", PROVENANCE).problems == []

    native = {"type": "access_table_conflict", "candidate_mppts": [1, 2],
              "candidate_counts": [2], "source_refs": [{"page": 1}]}
    problems = []
    _check_candidates(native, problems)
    assert problems == []
    baseline = review_issues([deepcopy(native)], [], {})["issues"][0]
    resolved = review_issues([deepcopy(native)], [{
        "type": "unresolved", "issue_id": baseline["issue_id"],
        "reason": "checked table", "checked_refs": [{"page": 1}],
    }], {})["issues"][0]
    assert resolved["status"] == "unresolved"
    assert (resolved["candidate_mppts"], resolved["candidate_counts"]) == ([1, 2], [2])
    conflicts = [deepcopy(native)]
    conflicts[0]["type"] = "missing_mppt"
    conflict_id = review_issues(conflicts, [], {})["issues"][0]["issue_id"]
    with pytest.raises(ValueError):
        review_issues(conflicts, [{"type": "unresolved", "issue_id": conflict_id,
                                   "reason": "checked", "checked_refs": [{"page": 1}],
                                   "candidate_mppts": ["MPPT1"]}], {})

    issue_path = store.artifact_path(task, "issues")
    original_issues = _read(issue_path)
    tampered = deepcopy(original_issues)
    next(item for item in tampered["issues"]
         if item["type"] == "missing_mppt")["candidate_mppts"] = ["OTHER"]
    _write(issue_path, tampered)
    review = inspect_delivery(store, task, 1, "reviewed unresolved candidates", PROVENANCE)
    assert review.delivery is None and review.problems
    _write(issue_path, original_issues)

    correction_path = store.artifact_path(task, "corrections")
    original_corrections = _read(correction_path)
    tampered = deepcopy(original_corrections)
    next(item for item in tampered["corrections"]
         if item.get("candidate_mppts") is not None)["candidate_mppts"] = ["MPPT1", "MPPT1"]
    _write(correction_path, tampered)
    review = inspect_delivery(store, task, 1, "reviewed unresolved candidates", PROVENANCE)
    assert review.delivery is None and review.problems
    _write(correction_path, original_corrections)


def test_candidate_commit_candidate_and_delivery(tmp_path):
    store, task, reference = _task(tmp_path)
    initial = tools.read_artifact(store, task, "issues")["issues"]
    config = {**wiring_config(), "corrections": [
        _decision(item, reference, CANDIDATES[item["type"]]) for item in initial]}
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": trial}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    validated = tools.validate_candidate(store, task, candidate)
    assert validated["status"] == "completed_with_unresolved"
    candidate_issues = tools.read_candidate(store, task, candidate, "issues")["records"]
    assert {item["type"]: item.get(ISSUE_CANDIDATE_FIELDS[item["type"]])
            for item in candidate_issues if item["type"] in CANDIDATES} == CANDIDATES
    committed = tools.commit_candidate(store, task, candidate)
    assert committed["status"] == "completed_with_unresolved"
    committed_issues = {item["type"]: item
                        for item in tools.read_artifact(store, task, "issues")["issues"]}
    assert {kind: committed_issues[kind].get(field)
            for kind, field in ISSUE_CANDIDATE_FIELDS.items()} == CANDIDATES
    review = inspect_delivery(store, task, 1, "committed reviewed candidates",
                              {"tool": "commit_candidate", "rules": 1})
    assert review.problems == []
    assert review.delivery.status == "completed_with_unresolved"
