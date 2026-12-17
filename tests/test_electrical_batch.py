"""Contract tests for same-basis electrical batch corrections."""

import asyncio
import json
from copy import deepcopy

import pymupdf
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from pv_topology import tools
from pv_topology.topology.corrections import apply_electrical, update_changes
from pv_topology.workflow.issues import expand_group_decisions
from _mcp_stdio import stdio_server_parameters
from test_minimal_pipeline import wiring_config


REF = {"source_id": "main", "unit_id": "P1", "page": 1,
       "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 140, 120]}
DEVICE_FIELDS = ("inverter_id", "mppt", "terminal")


def _two_route_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=120)
        for y in (40, 70):
            for x in (32, 60):
                page.draw_rect((x, y, x + 20, y + 10), color=(.4, .4, .4), width=.4)
            page.draw_line((25, y + 5), (84, y + 5), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        page.insert_text((34, 71), "Q1-02(2)", fontsize=8)
        document.save(path)


def _two_route_task(tmp_path):
    store = tools.TaskStore(tmp_path)
    _two_route_pdf(tmp_path / "book.pdf")
    task = tools.discover(store, "book.pdf")["task_id"]
    _, view = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "roles": ["wiring"], "decision": "extract", "reason": "two visible strings"}})
    tools.extract(store, task, wiring_config())
    strings = tools.read_artifact(store, task, "topology")["strings"]
    routes = {item["string_id"]: item["route_id"] for item in strings}
    return store, task, view["source_ref"], routes


def _batch(reference, routes):
    return {
        "type": "electrical", "region_id": "P1-R1", "basis": "Synthetic device labels",
        "status": "confirmed", "source_ref": reference, "inverter_id": "INV-A",
        "rows": [
            {"route_id": routes["Q1-01"], "mppt": "MPPT1", "terminal": "PV1"},
            {"route_id": routes["Q1-02"], "mppt": "MPPT2", "terminal": "PV2"},
        ],
    }


def _keyed(changes):
    keyed = {}
    for item in changes:
        fields = [name for name in DEVICE_FIELDS if name in item]
        assert len(fields) == 1
        keyed[(item["region_id"], item["route_id"], fields[0])] = item
    return keyed


def _files(directory):
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _connections(store, task):
    topology = tools.read_artifact(store, task, "topology")
    return {item["string_id"]: item for item in topology["electrical_topology"]["string_connections"]}


def test_batch_expands_to_single_electrical_and_preserves_other_fields():
    reference = dict(REF)
    manifest = {"labels": [
        {"route_id": "R1", "source_ref": {"region_id": "P1-R1"}},
        {"route_id": "R2", "source_ref": {"region_id": "P1-R1"}, "terminal": "KEEP-T"},
        {"route_id": "R3", "source_ref": {"region_id": "P1-R1"}, "mppt": "OLD-M",
         "terminal": "OLD-T"},
    ], "unresolved": []}
    previous = [{"type": "electrical", "region_id": "P1-R1", "route_id": "R3", "mppt": "OLD-M",
                 "basis": "prior view", "status": "inferred", "source_ref": reference}]
    batch = {
        "type": "electrical", "region_id": "P1-R1", "basis": "shared basis",
        "status": "confirmed", "source_ref": reference, "inverter_id": "INV-A",
        "rows": [
            {"route_id": "R1", "mppt": "MPPT1", "terminal": "PV1"},
            {"route_id": "R2", "mppt": "MPPT2"},
            {"route_id": "R3", "inverter_id": "INV-A", "terminal": "PV3"},
        ],
    }
    singles = [
        {"type": "electrical", "region_id": "P1-R1", "route_id": "R1", "basis": "shared basis",
         "status": "confirmed", "source_ref": reference, "inverter_id": "INV-A",
         "mppt": "MPPT1", "terminal": "PV1"},
        {"type": "electrical", "region_id": "P1-R1", "route_id": "R2", "basis": "shared basis",
         "status": "confirmed", "source_ref": reference, "inverter_id": "INV-A", "mppt": "MPPT2"},
        {"type": "electrical", "region_id": "P1-R1", "route_id": "R3", "basis": "shared basis",
         "status": "confirmed", "source_ref": reference, "inverter_id": "INV-A", "terminal": "PV3"},
    ]
    untouched = deepcopy(previous)
    batch_changes = update_changes(previous, [batch], [])
    single_changes = update_changes(previous, singles, [])
    assert previous == untouched
    assert _keyed(batch_changes) == _keyed(single_changes)

    batch_manifest, single_manifest = deepcopy(manifest), deepcopy(manifest)
    apply_electrical(batch_manifest, batch_changes)
    apply_electrical(single_manifest, single_changes)
    assert batch_manifest == single_manifest
    labels = {item["route_id"]: item for item in batch_manifest["labels"]}
    assert (labels["R1"]["inverter_id"], labels["R1"]["mppt"], labels["R1"]["terminal"]) == (
        "INV-A", "MPPT1", "PV1")
    assert labels["R2"]["terminal"] == "KEEP-T"
    assert (labels["R3"]["mppt"], labels["R3"]["mppt_status"], labels["R3"]["mppt_basis"]) == (
        "OLD-M", "inferred", "prior view")
    assert (labels["R3"]["inverter_id"], labels["R3"]["terminal"]) == ("INV-A", "PV3")

    per_row_inverter = update_changes([], [{
        "type": "electrical", "region_id": "P1-R1", "basis": "row inverters", "status": "inferred",
        "rows": [{"route_id": "R1", "inverter_id": "INV-B", "mppt": "MPPT7"},
                 {"route_id": "R2", "inverter_id": "INV-C", "terminal": "PV7"}],
    }], [])
    assert _keyed(per_row_inverter)[("P1-R1", "R1", "inverter_id")]["inverter_id"] == "INV-B"
    assert _keyed(per_row_inverter)[("P1-R1", "R2", "terminal")]["terminal"] == "PV7"


def test_batch_rejects_unsafe_or_ambiguous_shapes_without_side_effects():
    base = {
        "type": "electrical", "region_id": "P1-R1", "basis": "checked", "status": "confirmed",
        "source_ref": dict(REF), "inverter_id": "INV-A",
        "rows": [{"route_id": "R1", "mppt": "MPPT1", "terminal": "PV1"}],
    }
    no_shared_inverter = {key: value for key, value in base.items() if key != "inverter_id"}
    cases = {
        "empty_rows": {**base, "rows": []},
        "empty_row": {**base, "rows": [{}]},
        "missing_route": {**base, "rows": [{"mppt": "MPPT1"}]},
        "no_device_field": {**no_shared_inverter, "rows": [{"route_id": "R1"}]},
        "duplicate_route": {**base, "rows": [{"route_id": "R1", "mppt": "M1"},
                                                {"route_id": "R1", "terminal": "T1"}]},
        "shared_inverter_conflict": {**base, "rows": [
            {"route_id": "R1", "inverter_id": "INV-B", "mppt": "M1"}]},
        "shared_remove": {**base, "remove": True},
        "row_remove": {**base, "rows": [{"route_id": "R1", "remove": True, "mppt": "M1"}]},
        "row_status": {**base, "rows": [{"route_id": "R1", "status": "inferred", "mppt": "M1"}]},
        "row_region": {**base, "rows": [{"route_id": "R1", "region_id": "P1-R2", "mppt": "M1"}]},
        "row_range": {**base, "rows": [{"route_id": "Q1-*", "string_id": "Q1-01", "mppt": "M1"}]},
        "outer_device": {**base, "mppt": "MPPT1"},
        "both_targets": {**base, "route_id": "R1"},
        "rows_not_list": {**base, "rows": {"R1": {"mppt": "MPPT1"}}},
        "missing_source_ref": {key: value for key, value in base.items() if key != "source_ref"},
        "missing_basis": {key: value for key, value in base.items() if key != "basis"},
    }
    previous = [{"type": "electrical", "region_id": "P1-R1", "route_id": "R1", "mppt": "OLD",
                 "basis": "old", "status": "confirmed", "source_ref": dict(REF)}]
    before = deepcopy(previous)
    for name, case in cases.items():
        with pytest.raises(ValueError):
            update_changes(previous, [case], [])
        assert previous == before, name

    mixed_group = [{**base}, {"type": "unresolved_group", "group": "missing_inverter",
                               "reason": "checked", "checked_refs": [dict(REF)]}]
    with pytest.raises(ValueError, match="own extract"):
        expand_group_decisions(mixed_group, lambda: [])


def test_unknown_route_is_stale_and_unresolved_batch_keeps_other_fields():
    manifest = {"labels": [{"route_id": "R1", "source_ref": {"region_id": "P1-R1"},
                           "mppt": "KEEP-M", "mppt_status": "confirmed", "mppt_basis": "old"}],
                "unresolved": []}
    changes = update_changes([], [{
        "type": "electrical", "region_id": "P1-R1", "basis": "checked", "status": "unresolved",
        "rows": [{"route_id": "R1", "terminal": None}, {"route_id": "missing", "terminal": "PV9"}],
    }], [])
    apply_electrical(manifest, changes)
    label = manifest["labels"][0]
    assert (label["terminal"], label["terminal_status"], label["terminal_basis"]) == (
        None, "unresolved", "checked")
    assert (label["mppt"], label["mppt_status"], label["mppt_basis"]) == (
        "KEEP-M", "confirmed", "old")
    assert [(item["type"], item["route_id"]) for item in manifest["unresolved"]] == [
        ("stale_correction", "missing")]


def test_python_extract_batch_rolls_back_invalid_and_replays_partial_fields(tmp_path):
    store, task, reference, routes = _two_route_task(tmp_path)
    batch = _batch(reference, routes)
    directory = store.task_directory(task)
    before = _files(directory)
    forged = {**batch, "source_ref": {**reference, "bbox": [1, 1, 20, 20]}}
    with pytest.raises(ValueError, match="non-overlay"):
        tools.extract(store, task, {"corrections": [forged]})
    assert _files(directory) == before
    duplicate = {**batch, "rows": [*batch["rows"], {"route_id": routes["Q1-01"], "mppt": "MPPT9"}]}
    with pytest.raises(ValueError, match="duplicate"):
        tools.extract(store, task, {"corrections": [duplicate]})
    assert _files(directory) == before

    result = tools.extract(store, task, {"corrections": [batch]})
    assert result["status"] == "completed"
    connections = _connections(store, task)
    assert [(connections[sid]["inverter_id"], connections[sid]["mppt"], connections[sid]["terminal"])
            for sid in ("Q1-01", "Q1-02")] == [("INV-A", "MPPT1", "PV1"), ("INV-A", "MPPT2", "PV2")]
    saved = tools.read_artifact(store, task, "corrections")["corrections"]
    assert len(saved) == 6
    assert all(item["type"] == "electrical" and "rows" not in item for item in saved)
    assert all(sum(field in item for field in DEVICE_FIELDS) == 1 for item in saved)

    partial = {
        "type": "electrical", "region_id": "P1-R1", "basis": "partial table evidence",
        "status": "inferred", "source_ref": reference,
        "rows": [{"route_id": routes["Q1-01"], "mppt": "MPPT9"},
                 {"route_id": routes["Q1-02"], "terminal": "PV9"}],
    }
    tools.extract(store, task, {"corrections": [partial]})
    connections = _connections(store, task)
    assert (connections["Q1-01"]["mppt"], connections["Q1-01"]["mppt_status"],
            connections["Q1-01"]["inverter_id"], connections["Q1-01"]["terminal"]) == (
        "MPPT9", "inferred", "INV-A", "PV1")
    assert (connections["Q1-02"]["terminal"], connections["Q1-02"]["terminal_status"],
            connections["Q1-02"]["inverter_id"], connections["Q1-02"]["mppt"]) == (
        "PV9", "inferred", "INV-A", "MPPT2")

    tools.extract(store, task, {"corrections": [{
        "type": "electrical", "region_id": "P1-R1", "basis": "typo", "status": "inferred",
        "rows": [{"route_id": "missing-route", "mppt": "MPPT8"}],
    }]})
    issues = tools.read_artifact(store, task, "issues")["issues"]
    assert any(item["type"] == "stale_correction" and item["route_id"] == "missing-route"
               for item in issues)
    assert _connections(store, task)["Q1-01"]["mppt"] == "MPPT9"


def test_candidate_rebuild_replays_batch_corrections(tmp_path):
    store, task, reference, routes = _two_route_task(tmp_path)
    config = {**wiring_config(), "corrections": [_batch(reference, routes)]}
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": trial}, config)["candidate_id"]
    before = tools.read_artifact(store, task, "topology")
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    assert tools.validate_candidate(store, task, candidate)["status"] == "completed"
    labels = {item["route_id"]: item
              for item in tools.read_candidate(store, task, candidate, "labels")["records"]}
    assert [(labels[routes[sid]]["inverter_id"], labels[routes[sid]]["mppt"],
             labels[routes[sid]]["terminal"]) for sid in ("Q1-01", "Q1-02")] == [
        ("INV-A", "MPPT1", "PV1"), ("INV-A", "MPPT2", "PV2")]
    assert tools.read_artifact(store, task, "topology") == before
    assert tools.commit_candidate(store, task, candidate)["status"] == "completed"
    connections = _connections(store, task)
    assert [(connections[sid]["inverter_id"], connections[sid]["mppt"], connections[sid]["terminal"])
            for sid in ("Q1-01", "Q1-02")] == [("INV-A", "MPPT1", "PV1"), ("INV-A", "MPPT2", "PV2")]


def test_full_mcp_batch_and_unresolved_group_guard(tmp_path):
    _two_route_pdf(tmp_path / "book.pdf")

    async def scenario():
        server = stdio_server_parameters(tmp_path)
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools_by_name = {item.name: item for item in (await session.list_tools()).tools}
            assert "rows" in tools_by_name["extract"].description

            async def call(name, **arguments):
                response = await session.call_tool(name, arguments)
                assert not response.is_error, response.content[0].text
                return json.loads(response.content[0].text)

            task = (await call("discover", source="book.pdf"))["task_id"]
            view = await call("view_unit", task_id=task, unit_id="P1")
            await call("classify_units", task_id=task, units={
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "two visible strings"}})
            await call("extract", task_id=task, config=wiring_config())
            strings = (await call("read_artifact", task_id=task, role="topology"))["strings"]
            routes = {item["string_id"]: item["route_id"] for item in strings}
            batch = _batch(view["source_ref"], routes)
            result = await call("extract", task_id=task, config={"corrections": [batch]})
            assert result["status"] == "completed"
            topology = await call("read_artifact", task_id=task, role="topology")
            connections = {item["string_id"]: item
                           for item in topology["electrical_topology"]["string_connections"]}
            assert [(connections[sid]["inverter_id"], connections[sid]["mppt"], connections[sid]["terminal"])
                    for sid in ("Q1-01", "Q1-02")] == [
                ("INV-A", "MPPT1", "PV1"), ("INV-A", "MPPT2", "PV2")]
            saved = await call("read_artifact", task_id=task, role="corrections")
            assert all("rows" not in item for item in saved["corrections"])

            mixed = await session.call_tool("extract", {"task_id": task, "config": {"corrections": [
                batch, {"type": "unresolved_group", "group": "missing_inverter",
                        "reason": "checked", "checked_refs": [view["source_ref"]]}]}})
            assert mixed.is_error
            assert "own extract" in mixed.content[0].text

    asyncio.run(scenario())


def test_synthetic_large_batch_matches_singles_and_saves_compact_bytes():
    reference = dict(REF)
    originals, batches = [], []
    for group in range(2):
        region_id = f"P1-R{group + 1}"
        rows = []
        for index in range(120):
            route_id = f"R{group}-{index:03d}"
            mppt, terminal = f"MPPT{index % 12 + 1}", f"PV{index % 16 + 1}"
            originals.append({
                "type": "electrical", "region_id": region_id, "route_id": route_id,
                "basis": "synthetic table", "status": "confirmed", "source_ref": reference,
                "inverter_id": f"INV-{group}", "mppt": mppt, "terminal": terminal,
            })
            rows.append({"route_id": route_id, "mppt": mppt, "terminal": terminal})
        batches.append({
            "type": "electrical", "region_id": region_id, "basis": "synthetic table",
            "status": "confirmed", "source_ref": reference, "inverter_id": f"INV-{group}",
            "rows": rows,
        })
    expected = update_changes([], originals, [])
    actual = update_changes([], batches, [])
    assert _keyed(actual) == _keyed(expected)
    assert len(actual) == len(originals) * 3
    compact = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert compact(batches) < compact(originals) / 2
