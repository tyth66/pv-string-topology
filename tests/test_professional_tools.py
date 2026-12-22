"""Regression coverage for independent trials, evidence selection and publication."""

import asyncio
import json
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import stdio_client
import pytest

from pv_topology import tools
from pv_topology.tools.inspection import record_page
from pv_topology.workflow.query import compact_string_source
from _mcp_stdio import stdio_server_parameters
from test_minimal_pipeline import (
    access_config, access_table_pdf, cad_config, two_page_pdf, wiring_config, wiring_dxf, wiring_pdf,
)


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "cable through two rectangles"}


def booklet(store, create=wiring_pdf):
    create(store.root / "array.pdf")
    task = tools.discover(store, "array.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": WIRING})
    return task


def validated(store, task, trials, config):
    candidate = tools.merge_regions(store, task, trials, config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    tools.validate_candidate(store, task, candidate)
    return candidate


def test_python_analysis_keeps_measurements_local(tmp_path):
    store = tools.TaskStore(tmp_path)
    task = booklet(store)
    plan = tools.prepare_plan(store, task, wiring_config())
    observations = tools.measure_regions(plan)
    assert len(observations.manifests) == 1
    merged = tools.merge_wiring(plan, observations)
    connected = tools.match_access(plan, merged)
    topology = tools.compile_topology(connected["manifest"])
    reviewed = tools.validate_station(plan, connected, topology)
    assert reviewed["result"]["topology_summary"]["series_edge_count"] == 1
    assert not (store.task_directory(task) / "regions").exists()
    assert not store.artifact_path(task, "result").exists()
    assert tools.extract(store, task, wiring_config())["status"] == reviewed["result"]["status"]
    published = tools.read_artifact(store, task, "topology")
    published.pop("schema_version")
    assert published == reviewed["topology"]


def test_bad_table_spec_does_not_block_independent_wiring_trial(tmp_path):
    store = tools.TaskStore(tmp_path)
    task = booklet(store, two_page_pdf)
    tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {
        "P2": {"decision": "reference", "roles": ["access"], "reason": "unmeasured table"}})
    config = wiring_config()
    result = tools.trial_regions(store, task, ["P1-R1"], config)
    assert result["region_results"]["P1-R1"]["routes"] == 1
    with pytest.raises(ValueError, match="access"):
        tools.merge_regions(store, task, {"P1-R1": result["trial_id"]}, config)


def test_neutral_inspection_preserves_ledger_and_supports_paging_and_cad(tmp_path):
    store = tools.TaskStore(tmp_path)
    wiring_pdf(tmp_path / "drawing.pdf")
    wiring_dxf(tmp_path / "drawing.dxf")
    task = tools.discover(store, "drawing.pdf", {"roof": "drawing.dxf"})["task_id"]
    ledger = store.read_artifact(task, "units")
    assert tools.query_primitives(store, task, "P1", "text")["records"][0]["text"] == "Q1-01(2)"
    first_text = tools.query_primitives(store, task, "P1", "text", limit=1)
    original_text = first_text["records"][0]["text"]
    first_text["records"][0]["text"] = "MUTATED"
    assert tools.query_primitives(store, task, "P1", "text", limit=1)["records"][0]["text"] == original_text
    first = tools.query_primitives(store, task, "P1", "geometry", limit=1)
    rest = tools.query_primitives(store, task, "P1", "geometry", offset=first["next_offset"])
    assert len({row["seqno"] for row in first["records"] + rest["records"]}) == 3
    assert rest["next_offset"] is None
    assert not tools.query_primitives(store, task, "P1", "geometry", [0, 0, 10, 10])["records"]
    lines = tools.query_primitives(store, task, "ref1-L1", "geometry", [0, 0, 5, 4], ["WIRE"])
    assert lines["source_ref"]["source_id"] == "roof"
    assert [item["layer"] for item in lines["records"]] == ["WIRE"]
    assert tools.calibrate_region(store, task, "P1")["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    assert store.read_artifact(task, "units") == ledger
    with pytest.raises(ValueError, match="finite"):
        tools.query_primitives(store, task, "P1", "text", [1, 0, float("inf"), 5])


def test_large_primitive_roundtrip():
    row = {"text": "组件" * 10000}
    fragment = 0
    chunks = []
    while fragment is not None:
        part = record_page([row], fragment=fragment)
        chunks.append(part["json_fragment"])
        fragment = part["next_fragment"]
    assert json.loads("".join(chunks)) == row


def test_separate_trials_match_whole_book_and_preserve_official_state(tmp_path):
    store = tools.TaskStore(tmp_path)
    wiring_pdf(tmp_path / "wire.pdf")
    access_table_pdf(tmp_path / "access.pdf")
    task = tools.discover(store, "wire.pdf", {"table": "access.pdf"})["task_id"]
    for unit in ("P1", "ref1-P1"):
        tools.view_unit(store, task, unit)
    tools.classify_units(store, task, {"P1": WIRING, "ref1-P1": {
        "decision": "reference", "roles": ["access"], "access": access_config(), "reason": "MPPT rows"}})
    config = wiring_config()
    tools.extract(store, task, config)
    directory = store.task_directory(task)
    before = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    scope = tools.plan_regions(store, task)
    wiring, access = [region["region_id"] for region in scope["regions"]]
    table = tools.trial_regions(store, task, [access])["trial_id"]
    wire = tools.trial_regions(store, task, [wiring])["trial_id"]
    assert tools.read_trial(store, task, table, access, "rows")["total"] == 1
    assert tools.read_trial(store, task, wire, wiring, "routes")["total"] == 1
    assert tools.read_trial(store, task, wire, wiring, "calibration")["total"] == 1
    selected = {access: table, wiring: wire}
    with pytest.raises(ValueError, match="every planned"):
        tools.merge_regions(store, task, {wiring: wire})
    with pytest.raises(ValueError, match="incompatible"):
        tools.merge_regions(store, task, selected, {"glyph_map": {"x": "N"}})
    candidate = validated(store, task, selected, {})
    assert tools.read_candidate(store, task, candidate)["string_total"] == 1
    assert all(p.read_bytes() == data for p, data in before.items())
    expected = {role: store.read_artifact(task, role) for role in ("topology", "manifest", "issues", "labels")}
    tools.view_unit(store, task, "P1", [10, 20, 70, 65])
    tools.commit_candidate(store, task, candidate)
    assert len(store.read_artifact(task, "units")["views"]) == 3
    for role, data in expected.items():
        assert store.read_artifact(task, role) == data
    assert all(result["reused"] for result in tools.extract(store, task)["region_results"].values())


def test_candidate_rejects_unvalidated_partial_stale_and_changed_inputs(tmp_path):
    store = tools.TaskStore(tmp_path)
    task = booklet(store, two_page_pdf)
    config = wiring_config()
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    selections = {"P1-R1": trial}
    with pytest.raises(ValueError, match="Invalid"):
        tools.merge_regions(store, task, {"P1-R1": "../"}, config)
    candidate = tools.merge_regions(store, task, selections, config)["candidate_id"]
    with pytest.raises(ValueError, match="validated"):
        tools.commit_candidate(store, task, candidate)
    candidate = validated(store, task, selections, config)
    with pytest.raises(ValueError, match="pending"):
        tools.commit_candidate(store, task, candidate)
    tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {"P2": {"decision": "ignore", "roles": [], "reason": "blank"}})
    with pytest.raises(ValueError, match="Stale"):
        tools.commit_candidate(store, task, candidate)
    candidate = validated(store, task, selections, config)
    (tmp_path / "array.pdf").write_bytes(b"replaced")
    with pytest.raises(ValueError, match="Source changed"):
        tools.commit_candidate(store, task, candidate)
    assert not store.artifact_path(task, "result").exists()


def test_publication_rollback_restores_cache_and_results(tmp_path, monkeypatch):
    store = tools.TaskStore(tmp_path)
    task = booklet(store)
    config = wiring_config()
    tools.extract(store, task, config)
    root = store.task_directory(task)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    replace = Path.replace

    def interrupt(path, target):
        if target == root / "result/topology.json" and "previous" not in path.parts:
            raise OSError("interrupted write")
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            tools.extract(store, task, {"glyph_map": {"x": "A"}})
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert tools.extract(store, task)["region_results"]["P1-R1"]["reused"]


def test_shared_table_only_returns_current_inverter_inventory():
    rows = [{"region_id": "table", "inverter_id": name} for name in ("I1", "I2")]
    data = {"source": {"mppt_inventory": rows}, "access_rows": [rows[0]]}
    assert compact_string_source(data)["mppt_inventory"] == [rows[0]]


def test_cad_trial_is_reusable_after_commit(tmp_path):
    store = tools.TaskStore(tmp_path)
    wiring_dxf(tmp_path / "roof.dxf")
    found = tools.discover(store, "roof.dxf")
    task = found["task_id"]
    decisions = {}
    for unit in found["units"]:
        uid = unit["unit_id"]
        tools.view_unit(store, task, uid)
        decisions[uid] = WIRING if uid == "L1" else {"decision": "ignore", "roles": [], "reason": "blank layout"}
    tools.classify_units(store, task, decisions)
    config = cad_config()
    trial = tools.trial_regions(store, task, ["L1-R1"], config)["trial_id"]
    candidate = validated(store, task, {"L1-R1": trial}, config)
    report = tools.commit_candidate(store, task, candidate)
    assert report["topology_summary"]["module_count"] == 2
    assert tools.extract(store, task)["region_results"]["L1-R1"]["reused"]


def test_professional_mcp_stdio(tmp_path):
    wiring_pdf(tmp_path / "array.pdf")

    async def exercise():
        server = stdio_server_parameters(tmp_path, "--professional")
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"extract", "read_artifact", "trial_glyphs", "read_trial", "calibrate_region"} <= names

            async def call(name, **arguments):
                response = await session.call_tool(name, arguments)
                assert not response.is_error, response.content[0].text
                return json.loads(response.content[0].text)

            task = (await call("discover", source="array.pdf"))["task_id"]
            words = await call("query_primitives", task_id=task, unit_id="P1", kind="text")
            assert words["records"][0]["text"] == "Q1-01(2)"
            await call("view_unit", task_id=task, unit_id="P1")
            await call("classify_units", task_id=task, units={"P1": WIRING})
            config = wiring_config()
            region = (await call("plan_regions", task_id=task, config=config))["regions"][0]["region_id"]
            trial = await call("trial_regions", task_id=task, region_ids=[region], config=config)
            selected = {region: trial["trial_id"]}
            merged = await call("merge_regions", task_id=task, selections=selected, config=config)
            args = {"task_id": task, "candidate_id": merged["candidate_id"]}
            for operation in ("match_access", "compile_topology", "validate_topology"):
                await call(operation, **args)
            draft = await call("read_candidate", **args)
            assert draft["records"][0]["module_count"] == 2
            report = await call("commit_candidate", **args)
            assert report["topology_summary"]["series_edge_count"] == 1

    asyncio.run(exercise())
