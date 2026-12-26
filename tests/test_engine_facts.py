"""Engine-to-facts conversion and extended engineering-fact contract."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import ezdxf
import pytest

from test_drawing_facts import explain_access, read_drawing
from test_minimal_pipeline import wiring_config, wiring_pdf
from pv_topology import tools
from pv_topology.contracts.facts import parse_facts
from pv_topology.workflow.engine_facts import build_engine_facts, export_engine_facts
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from pv_topology.workspace.engine_proofs import load_engine_proofs
from pv_topology.workspace.fact_sources import task_inventory


def _wiring_task(root):
    path = root / "book.pdf"
    wiring_pdf(path)
    store = tools.TaskStore(root)
    task = tools.discover(store, "book.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}})
    tools.extract(store, task, wiring_config())
    return store, task, path


def test_replay_copy_preserves_original_evidence_paths_across_worker_relocation(tmp_path):
    from pv_topology.workflow.engine_facts import _copy_task_inputs

    store, task, path = _wiring_task(tmp_path)
    original = store.read_task(task)["sources"]
    for name in ("first", "second"):
        target = tmp_path / name
        store, copied = _copy_task_inputs(store, task, target)
        assert copied["recorded_sources"] == original == store.read_task(task)["recorded_sources"]
        local = Path(copied["sources"]["main"]["drawing"])
        assert local.is_relative_to(target)
        assert local.read_bytes() == path.read_bytes()


def test_final_unassigned_modules_require_one_table_row_and_original_passages():
    from pv_topology.workflow.engine_facts import _remaining_trace

    row = dict(string_id="A1ZC1", membership_reverse_status="insufficient", declared_module_count=2)
    route = dict(status="traced", source_polyline_pt=[[1, 1], [4, 1]])
    cells = [dict(id=i, polygon=[[x, 0], [x+2, 0], [x+2, 2], [x, 2]]) for i, x in enumerate((0, 3, 6))]
    table = dict(string_id="A1 ZC1", count=2)
    args = (row, route, [0, 1], cells, {2})
    assert _remaining_trace(*args, [table]) == table
    assert _remaining_trace(*args, [table, table]) is None
    assert _remaining_trace(*args, [dict(table, count=1)]) is None
    assert _remaining_trace(*args[:-1], set(), [table]) is None
    assert _remaining_trace(*args[:-1], {0}, [table]) is None
    assert _remaining_trace(row, route, [0, 1], cells[:2], set(), [table]) is None
    route["source_polyline_pt"] = [[1, 1], [3, 1]]
    assert _remaining_trace(*args, [table]) is None


def test_draft_scope_shows_only_confirmed_inferences(tmp_path):
    from pv_agent.fact_feedback import draft_scope

    store, task, _ = _wiring_task(tmp_path)
    doc = export_engine_facts(store, task)["facts"]
    obj = next(o for o in doc["objects"] if o["kind"] == "string")
    obj.update(label_status="inferred", original_code="Q1-A", inferred_code=obj["id"], label_basis="重号")
    doc["relations"][0]["membership"]["method"] = "reasoned"
    scope = draft_scope(doc)
    assert scope["reasoned_fields"] == {"membership": dict(count=1, examples=[obj["id"]])}
    assert scope["inferred_labels"] == [dict(unit_id="U1", printed="Q1-A", inferred=obj["id"], basis="重号")]
    assert scope["membership_examples"][0]["example"] == obj["id"]
    assert scope["membership_examples"][0]["bbox"] and scope["membership_examples"][0]["unit_id"] == "U1"
    for count, key in ((None, "undeclared"), (2, "matched"), (3, "different")):
        obj["declared_module_count"] = count
        assert draft_scope(doc)["membership_counts"] == {"members": 2, key: 1}


def test_engine_facts_export_keeps_wiring_and_unresolved_connections(tmp_path):
    store, task, _ = _wiring_task(tmp_path)
    exported = export_engine_facts(store, task)
    assert exported["summary"] == {"modules": 2, "strings": 1, "inverters": 0, "mppts": 0,
                                   "terminals": 0, "evidence": 5}
    assert exported["unresolved"] == 3 and exported["conversion_issues"] == []
    doc = exported["facts"]
    parse_facts(json.dumps(doc))
    assert [obj["kind"] for obj in doc["objects"]] == ["module", "module", "string"]
    assert doc["claims"] == [{"field": "access_diagram", "value": "absent", "refs": ["EV1"],
                              "basis": "引擎分类未包含接入图纸单元"}]
    series, connection = doc["relations"]
    assert series["membership"]["method"] == "computed" and series["order"]["status"] == "confirmed"
    assert connection["inverter"]["status"] == "unresolved" and connection["inverter"]["method"] == "reasoned"
    assert {(gap["target"], gap["field"]) for gap in doc["gaps"]} == {
        ("connection:Q1-01", "inverter"), ("connection:Q1-01", "mppt"), ("connection:Q1-01", "terminal")}
    proofs = load_engine_proofs(store.root / "facts", doc)
    assert list(proofs) == [doc["computations"][0]["proof_id"]]
    report = validate(json.dumps(doc), context=task_inventory(store.read_task(task)), task_id=task,
                      engine_proofs=proofs)
    assert not report.blocking
    assert [issue["code"] for issue in report.issues] == ["UNRESOLVED", "UNRESOLVED", "UNRESOLVED"]


def test_engine_facts_export_keeps_access_devices_and_parent_relations(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")
    document = ezdxf.new()
    layout = document.modelspace()
    for height in (0, 10, 20):
        layout.add_line((10, height), (30, height), dxfattribs={"layer": "grid"})
    for offset in (10, 20):
        layout.add_line((offset, 0), (offset, 20), dxfattribs={"layer": "grid"})
    for text, position in (("Q1逆变器接入组串参数", (15, 25)), ("MPPT1", (12, 15)),
                           ("Q1-01", (14, 15)), ("2块/串", (18, 15))):
        layout.add_text(text, dxfattribs={"layer": "grid", "insert": position})
    document.saveas(tmp_path / "table.dxf")
    store = tools.TaskStore(tmp_path)
    found = tools.discover(store, "book.pdf", {"table": "table.dxf"})
    task = found["task_id"]
    for unit_id in ("P1", "ref1-L1", "ref1-L2"):
        tools.view_unit(store, task, unit_id)
    tools.classify_units(store, task, {
        "P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"},
        "ref1-L1": {"decision": "reference", "roles": ["access"], "reason": "table",
                    "access": {"access_table_layer": "grid", "inverter_group": ["Q1=INV"]}},
        "ref1-L2": {"decision": "ignore", "roles": [], "reason": "empty paper space"},
    })
    tools.extract(store, task, wiring_config())
    exported = export_engine_facts(store, task)
    doc = exported["facts"]
    assert exported["summary"]["inverters"] == 1 and exported["summary"]["mppts"] == 1
    assert exported["unresolved"] == 2 and exported["conversion_issues"] == []
    inverter, = [obj for obj in doc["objects"] if obj["kind"] == "inverter"]
    assert (inverter["original_code"], inverter["usage_status"]) == ("INV", "used")
    connection, = [rel for rel in doc["relations"] if rel["kind"] == "string_connections"]
    assert connection["inverter"]["status"] == "confirmed" and connection["mppt"]["status"] == "confirmed"
    parent, = [rel for rel in doc["relations"] if rel["kind"] == "mppt_inverters"]
    assert parent["target"]["status"] == "confirmed" and parent["target"]["method"] == "observed"
    assert {(g["target"], g["field"]) for g in doc["gaps"]} == {
        ("connection:Q1-01", "terminal"), ("connection:Q1-01", "connection_order")}
    assert "direction" not in connection["connection_order"]
    proofs = load_engine_proofs(store.root / "facts", doc)
    report = validate(json.dumps(doc), context=task_inventory(store.read_task(task)), task_id=task,
                      engine_proofs=proofs)
    assert not report.blocking
    assert [(issue["code"], issue["severity"]) for issue in report.issues] == [("UNRESOLVED", "unresolved")] * 2


def test_engine_facts_export_uses_topology_system_inverter_refs(tmp_path):
    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    source_ref = {
        "source_id": "main", "unit_id": "P1", "page": 1,
        "coordinate_frame": "pdf_display_pt", "bbox": [10, 10, 40, 20],
    }
    artifacts = {
        "topology": {
            "modules": {}, "strings": [],
            "devices": {"inverters": [{
                "uid": "inv1", "code": "INV1", "original_code": "INV1", "usage_status": "used",
            }], "mppts": [], "terminals": []},
            "relations": {}, "connection_observations": [],
            "system_inverters": [{"inverter_id": "INV1", "source_refs": [source_ref]}],
        },
        "manifest": {}, "issues": {},
    }
    exported = build_engine_facts(
        task={"sources": {"main": {}}}, artifacts=artifacts,
        decisions={"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}},
        inventory=inventory,
    )
    assert exported["conversion_issues"] == []
    inverter, = [obj for obj in exported["facts"]["objects"] if obj["kind"] == "inverter"]
    evidence = {row["id"]: row for row in exported["facts"]["evidence"]}
    assert inverter["refs"] != ["EV1"]
    assert any(evidence[ref]["bbox"] == [10.0, 10.0, 40.0, 20.0]
               and evidence[ref]["observation"] == "inverter INV1"
               for ref in inverter["refs"])


def test_facts_contract_accepts_methods_inferred_labels_and_equipment_fields(tmp_path):
    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    explain_access(doc)
    string = next(obj for obj in doc["objects"] if obj["kind"] == "string")
    string.update(original_code="S01", label_status="inferred", inferred_code="Q1-01",
                  label_basis="接入表与走线关系相互印证")
    doc["objects"].append({"id": "INV1", "kind": "inverter", "refs": ["page"], "original_code": "INV1",
                           "name": "INV-1", "model": "KTL", "usage_status": "used",
                           "polygon": [[32, 40], [52, 40], [52, 50], [32, 50]]})
    for judgment in (doc["relations"][0]["membership"], doc["relations"][0]["order"]):
        judgment["method"] = "reasoned"
    doc["relations"][1]["inverter"]["method"] = "reasoned"
    report = validate(json.dumps(doc), context=inventory)
    assert not report.blocking
    parsed = parse_facts(json.dumps(doc))
    saved = next(obj for obj in parsed["objects"] if obj["kind"] == "string")
    assert (saved["original_code"], saved["inferred_code"], saved["label_status"], saved["label_basis"]) == (
        "S01", "Q1-01", "inferred", "接入表与走线关系相互印证")
    assert parsed["relations"][0]["membership"]["method"] == "reasoned"
    unsupported = deepcopy(doc)
    unsupported["relations"][0]["membership"]["method"] = "computed"
    assert validate(json.dumps(unsupported), context=inventory).blocking == ["COMPUTED_WITHOUT_PROOF"]

    missing_code = deepcopy(doc)
    next(obj for obj in missing_code["objects"] if obj["kind"] == "string").pop("inferred_code")
    with pytest.raises(ValueError, match="inferred_code and label_basis"):
        parse_facts(json.dumps(missing_code))
    bad_equipment = deepcopy(doc)
    next(obj for obj in bad_equipment["objects"] if obj["kind"] == "inverter").update(kind="mppt")
    with pytest.raises(ValueError, match="Only inverters carry name or model"):
        parse_facts(json.dumps(bad_equipment))


def test_engine_facts_export_preserves_inferred_string_labels(tmp_path):
    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    source_ref = {"source_id": "main", "unit_id": "P1", "page": 1, "coordinate_frame": "pdf_display_pt",
                  "bbox": [34, 32, 66, 43]}
    artifacts = {
        "topology": {
            "modules": {},
            "strings": [{"string_id": "A-01@legacy", "original_code": "A-01", "label_status": "inferred",
                         "label_evidence": "接入表与走线推断编号", "member_ids": [], "ordered_module_ids": [],
                         "edges": [], "source_ref": source_ref, "source_refs": [source_ref]}],
            "devices": {}, "relations": {}, "connection_observations": [],
        },
        "manifest": {}, "issues": {},
    }
    exported = build_engine_facts(
        task={"sources": {"main": {}}}, artifacts=artifacts,
        decisions={"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}},
        inventory=inventory,
    )
    string, = exported["facts"]["objects"]
    assert (string["kind"], string["id"], string["original_code"], string["inferred_code"],
            string["label_status"], string["label_basis"]) == (
        "string", "A-01@legacy", "A-01", "A-01", "inferred", "接入表与走线推断编号")


def test_engine_facts_export_reads_a_validated_candidate(tmp_path):
    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}})
    config = wiring_config()
    tools.extract(store, task, config)
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": trial}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    tools.validate_candidate(store, task, candidate)
    exported = export_engine_facts(store, task, candidate_id=candidate)
    assert exported["summary"]["modules"] == 2 and exported["summary"]["strings"] == 1
    assert exported["unresolved"] == 3 and exported["conversion_issues"] == []
    proofs = load_engine_proofs(store.root / "facts", exported["facts"])
    report = validate(json.dumps(exported["facts"]), context=task_inventory(store.read_task(task)),
                      task_id=task, engine_proofs=proofs)
    assert not report.blocking
    from pv_topology.workflow.engine_facts import verify_engine_proof_state

    assert verify_engine_proof_state(store, task, next(iter(proofs.values()))) is None
    with pytest.raises(ValueError, match="candidate"):
        export_engine_facts(store, task, candidate_id="missing")


def test_drawing_facts_from_engine_writes_an_editable_draft(tmp_path):
    pytest.importorskip("opensandbox")
    from pv_agent.pi_booklet import BookletTools

    store, task, path = _wiring_task(tmp_path)
    gateway = Mock()
    gateway.available.return_value = []
    gateway.store = store
    gateway._bound_task.return_value = task
    bridge = BookletTools(gateway, Mock(), [], path, tmp_path, None)
    schema = next(item for item in bridge.schemas if item["name"] == "drawing_facts")
    assert "from_engine" in schema["parameters"]["properties"]["action"]["enum"]
    assert "candidate_id" in schema["parameters"]["properties"]
    sandbox = AsyncMock()
    response = asyncio.run(bridge.invoke("drawing_facts", {"action": "from_engine"}, sandbox))
    result = json.loads(response["content"][0]["text"])
    assert result["file"].startswith("drafts/engine-") and result["summary"]["modules"] == 2
    assert result["unresolved"] == 3 and result["conversion_issues"] == []
    assert sandbox.operation.await_count == 2
    mkdir_call, write_call = sandbox.operation.await_args_list
    assert mkdir_call.args[0] == {"op": "mkdir", "path": "drafts"}
    write = write_call.args[0]
    assert write["op"] == "write" and write["path"] == result["file"] and write["path"] != "facts.json"
    draft = parse_facts(write["content"])
    assert draft["inventory_id"] == task_inventory(store.read_task(task)).inventory_id
    assert sum(v.get("module", 0) for v in result["by_primary_unit"].values()) == 2
    assert sum(result["gaps_by_field"].values()) == result["unresolved"]


def test_module_polygon_only_uses_its_original_page_when_a_detail_also_exists(tmp_path):
    import pymupdf

    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    with pymupdf.open(path) as pdf:
        pdf.fullcopy_page(0)
        inventory = DrawingInventory.from_bytes(pdf.tobytes())
    primary = dict(unit_id="P1", bbox=[30, 30, 70, 60])
    detail = dict(unit_id="P2", bbox=[100, 150, 200, 300])
    module = dict(module_id="M", polygon=[[34, 32], [66, 32], [66, 43], [34, 43]],
                  source_ref=primary, source_refs=[detail, primary])
    doc = build_engine_facts(task={"sources": {"main": {}}}, inventory=inventory,
                             artifacts={"topology": {"modules": [module]}, "issues": {}, "manifest": {}},
                             decisions={})["facts"]
    evidence = {e["id"]: e for e in doc["evidence"]}
    assert {evidence[r]["unit_id"] for r in doc["objects"][0]["refs"]} == {"U1"}
    assert any(e["unit_id"] == "U2" and e["observation"] == "光伏组件轮廓" for e in evidence.values())


def test_large_diagnostics_keep_issue_counts_inline(tmp_path):
    pytest.importorskip("opensandbox")
    from pv_agent.pi_booklet import BookletTools

    gateway = Mock()
    gateway.available.return_value = []
    bridge = BookletTools(gateway, Mock(), [], tmp_path / "book.pdf", tmp_path, None)
    errors = [{"severity": "blocking", "code": "SERIES_OWNER_CONFLICT", "targets": [f"S{i}"]} for i in range(400)]
    bridge._drawing_facts = AsyncMock(return_value=dict(issues=errors, summary={"blocking": len(errors)}))
    sandbox = AsyncMock()
    sandbox.export.return_value = "diagnostic.json"
    response = asyncio.run(bridge.invoke("drawing_facts", {"action": "validate"}, sandbox))
    result = json.loads(response["content"][0]["text"])
    assert result["issue_counts"] == {"SERIES_OWNER_CONFLICT": 400}
    assert result["summary"] == {"blocking": 400}
    assert result["file"] == "diagnostic.json" and "issues" not in result
    assert json.loads(sandbox.export.await_args.args[0])["issues"] == errors
