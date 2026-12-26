"""Cold CAD survey and replay with no external model and no preconfigured layer names."""

import asyncio
import json

import ezdxf
import pytest

httpx = pytest.importorskip("httpx")

from pv_topology.tools.cad_access import observe_grids, verified_grids
from pv_topology.extract.access.region import read_region_access
from pv_topology.extract.discovery import cad_candidates
from test_wiring_scope import make_frame


def grid(doc, *, hidden=None, group="INV3"):
    model = doc.modelspace()
    layer = dict(layer="grid")
    def text(content, x, y, name="grid"):
        model.add_text(content, dxfattribs=dict(layer=name, insert=(x, y), height=1))
    text(group + "逆变器接入组串参数", 44, -5)
    for y in (-10, -20, -30, -40):
        model.add_line((0, y), (100, y), dxfattribs=layer)
    for x in (0, 10, 38, 60, 80, 100):
        model.add_line((x, -10), (x, -40), dxfattribs=layer)
    for x, title in zip((3, 14, 42, 64, 84), ("序 号", "组串编号", "MPPT", "容 量", "组串数量")):
        text(title, x, -16)
    text("1", 3, -26)
    text("2", 3, -36)
    text(group + "-01", 14, -26)
    text("MPPT1", 42, -26)
    text("MPPT2", 42, -36)
    text("10块/串", 84, -26, "quantity")
    text("10块600Wp组件", 64, -26)
    if hidden == "slash":
        model.add_line((18, -33), (24, -39), dxfattribs=dict(layer="notes"))
    if hidden == "label":
        text("INV3-02", 14, -36, "notes")
    if hidden == "terminal":
        text("端子编号", 74, -14, "notes")
    return model


def run_document(root, doc, reference=None):
    pytest.importorskip("opensandbox")
    import pi_script
    from pv_agent.settings import AgentSettings
    from test_agent_runtime import RecordingModel

    sheet = list(doc.layouts)[1]
    sheet.add_viewport(center=(50, 50), size=(30, 20), view_center_point=(90, 40), view_height=100)
    doc.saveas(root / "main.dxf")
    references = {}
    if reference is not None:
        reference.saveas(root / "ref1.dxf")
        references["ref1"] = "ref1.dxf"
    spy = RecordingModel(responses=[pi_script.run_engine(), httpx.ReadTimeout("after engine request")])
    settings = AgentSettings(_env_file=None, vlm_api_key=None, otel_enabled=False, model_retries=0)
    result = asyncio.run(pi_script.booklet(root, "main.dxf", references, settings, None, "cold", lambda *_: None, model=spy))
    return result, spy


def cad_run(root, hidden=None):
    doc = ezdxf.new()
    model = grid(doc, hidden=hidden)
    make_frame(model, 0, 10, "屋面组串接线图")
    model.add_text("INV3-01(10)", dxfattribs=dict(insert=(52, 13), height=1, layer="labels"))
    return run_document(root, doc)


def test_no_terminal_column_and_blank_mppt_retain_their_unknown_status(tmp_path):
    result, model = cad_run(tmp_path)
    assert not result.delivery and model.calls
    assert result.problems[0]["type"] == "model_timeout"
    task = next(tmp_path.joinpath("runs").iterdir())
    stored_result = json.loads((task / "result" / "result.json").read_text())
    topology = json.loads((task / "result" / "topology.json").read_text())
    assert stored_result["reverse_check"]["access_inverter_headers_matched"] == 1
    assert stored_result["reverse_check"]["cad_grids"][0]["totals"][0][0] == 10
    connection, = topology["relations"]["string_connections"]
    assert connection["terminal"]["status"] == "unresolved" and connection["terminal"]["target_uid"] is None
    assert connection["inverter"]["target_uid"] == topology["devices"]["inverters"][0]["uid"]
    assert {m["original_code"]: m["usage_status"] for m in topology["devices"]["mppts"]} == {
        "MPPT1": "used", "MPPT2": "unknown"}
    assert not (tmp_path / "accepted.json").exists()


@pytest.mark.parametrize("hidden", ["slash", "label", "terminal"])
def test_extra_marks_or_column_hidden_on_another_layer_block_delivery(tmp_path, hidden):
    result, model = cad_run(tmp_path, hidden)
    assert not result.delivery and model.calls
    ledger = json.loads(model.calls[1]["messages"][2].content)
    if hidden == "slash":
        assert not ledger["investigation"]["pending"]
        issues = json.loads(next(tmp_path.glob("runs/*/result/issues.json")).read_text())
        assert "missing_terminal" in {i["type"] for i in issues["issues"]}
    else:
        assert set(ledger["investigation"]["pending"]) == {"L1"}
    assert not observe_grids(ezdxf.readfile(tmp_path / "main.dxf").modelspace())
    assert not (tmp_path / "accepted.json").exists()


def test_grid_recheck_compares_cell_identity_and_capacity_total(tmp_path):
    doc = ezdxf.new()
    model = grid(doc)
    path = tmp_path / "table.dxf"
    doc.saveas(path)
    table = read_region_access(path, dict(layout="Model", unit_id="L1", source_id="main", region_id="r",
                              access=dict(access_table_layer="grid", access_text_layer=["quantity"])))
    observed = {"L1": {"cad_grids": observe_grids(model)}}
    issues = []
    assert len(verified_grids(observed, table["rows"], issues)) == 1 and not issues
    row = table["rows"][0]
    assert not verified_grids(observed, [dict(row, mppt="MPPT2"), table["rows"][1]], issues)
    assert issues[0]["field"] == "mppt"
    next(e for e in model.query("TEXT") if "Wp" in e.dxf.text).dxf.text = "11块600Wp组件"
    observed["L1"]["cad_grids"] = observe_grids(model)
    assert not verified_grids(observed, table["rows"], issues)
    assert issues[-1]["field"] == "count"


def test_auxiliary_frame_requires_exact_array_and_no_added_label(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    make_frame(model, 0, 10, "组件串接示意图")
    model.add_text("INV3-01(10)", dxfattribs=dict(insert=(52, 13), height=1))
    make_frame(model, 240, 10, "防雷接地布置图")
    sheet = list(doc.layouts)[1]
    sheet.add_viewport(center=(50, 50), size=(30, 20), view_center_point=(90, 40), view_height=100)
    path = tmp_path / "views.dxf"
    doc.saveas(path)
    main, paper = cad_candidates(path)["layouts"]
    assert main["repeated_arrays"][0]["matched_modules"] == 10 and paper["paper_view"]
    extra = model.add_text("INV4-01(10)", dxfattribs=dict(insert=(300, 13), height=1))
    sheet.add_line((3, 4), (34, 13))
    doc.saveas(path)
    main, paper = cad_candidates(path)["layouts"]
    assert not main.get("repeated_arrays") and not paper.get("paper_view")
    model.delete_entity(extra)
    list(model.query('LWPOLYLINE[layer=="modules"]'))[-1].translate(0, 1, 0)
    doc.saveas(path)
    assert not cad_candidates(path)["layouts"][0].get("repeated_arrays")


def missing_wiring(doc, *, fault=None):
    model = doc.modelspace()
    def text(content, x, y, layer="grid"):
        model.add_text(content, dxfattribs=dict(layer=layer, insert=(x, y), height=1))
    text("INV7逆变器接入组串参数", 44, -5)
    for y in (-10, -20, -50):
        model.add_line((0, y), (100, y), dxfattribs=dict(layer="grid"))
    for y in (-30, -40):
        model.add_line((0, y), (38, y), dxfattribs=dict(layer="grid"))
        model.add_line((80, y), (100, y), dxfattribs=dict(layer="grid"))
    for x in (0, 10, 38, 60, 80, 100):
        model.add_line((x, -10), (x, -50), dxfattribs=dict(layer="grid"))
    for x, title in zip((3, 14, 42, 64, 84), ("序号", "组串编号", "MPPT", "容量", "组串数量")):
        text(title, x, -16)
    for i in range(3):
        text(str(i + 1), 3, -26 - 10 * i)
        text(f"INV7-0{i+1}", 14, -26 - 10 * i)
        text("13块/串" if fault == "count" and not i else "12块/串", 84, -26 - 10 * i, "quantity")
    text("MPPT2", 42, -36)
    text("36块600Wp组件", 64, -36)
    make_frame(model, 0, 0, "屋面组串接线图")
    model.delete_entity(list(model.query('LWPOLYLINE[layer=="cables"]'))[0])
    def cells(x, y, n):
        for i in range(n):
            a = x + i * 12.2
            model.add_lwpolyline([(a, y), (a+12, y), (a+12, y+6), (a, y+6), (a, y)], dxfattribs=dict(layer="modules"))
    cells(10, 10, 12)
    model.add_lwpolyline([(16, 13), (150, 13)], dxfattribs=dict(layer="wires", color=3 if fault=="color" else 2))
    for i in range(2):
        x = 10 + i * 8 * 12.2
        for j in range(3):
            cells(x, 16.2 + j * 6.2, 4)
        a, b = x+6, x+42.6
        model.add_lwpolyline([(a,19.2), (b,19.2), (b,25.4), (a,25.4), (a,31.6), (b,31.6)],
                             dxfattribs=dict(layer="wires", color=2))
        if not i or fault!="double":
            text(f"INV7-0{i+2}(12)", a+10, 31.1, "labels")
    if fault=="extra":
        text("INV7-01", 12, 13, "other")
    return model


@pytest.mark.parametrize("group", ["INV7", "3PCS12"])
def test_missing_wiring_number_reconciles_grid_and_neighboring_cables(tmp_path, group):
    doc = ezdxf.new()
    model = missing_wiring(doc)
    for entity in model.query("TEXT"):
        entity.dxf.text = entity.dxf.text.replace("INV7", group)
    result, spy = run_document(tmp_path, doc)
    assert not result.delivery and spy.calls
    task = next(tmp_path.joinpath("runs").iterdir())
    stored_result = json.loads((task / "result" / "result.json").read_text())
    topology = json.loads((task / "result" / "topology.json").read_text())
    check = stored_result["reverse_check"]
    assert check["labels_matched"] == 2 and check["label_bindings_supported"] == 3
    assert check["access_labels_matched"] == 3
    inferred, = [s for s in topology["strings"] if s.get("label_status") == "inferred"]
    assert inferred["label_text"] == f"{group}-01" and "接线处无印刷编号" in inferred["label_evidence"]
    proof = check["cad_inferred_binding"]
    assert proof["evidence"]["anchor_codes"] == [f"{group}-02", f"{group}-03"]
    assert proof["label_ref"]["bbox"][3] < 0
    assert proof["label_ref"]["entity_handles"] != [proof["evidence"]["cable"]]
    audit = json.loads(next(tmp_path.glob("runs/*/repairs/state.json")).read_text())
    change, = audit["repairs"].values()
    assert change["status"] == "adopted"
    assert change["diff"]["changed_strings"] == change["diff"]["changed_connection_strings"] == [inferred["string_uid"]]
    assert not change["diff"]["changed_device_uids"]


@pytest.mark.parametrize("other", ["INV3", "INV7"])
def test_missing_wiring_number_requires_a_unique_code_across_booklets(tmp_path, other):
    main, reference = ezdxf.new(), ezdxf.new()
    model = grid(main, group=other)
    make_frame(model, 0, 10, "屋面组串接线图")
    model.add_text(f"{other}-01(10)", dxfattribs=dict(insert=(52, 13), height=1, layer="labels"))
    missing_wiring(reference)
    run_document(tmp_path, main, reference)
    check = json.loads(next(tmp_path.glob("runs/*/result/result.json")).read_text())["reverse_check"]
    if other == "INV3":
        assert check["cad_inferred_binding"]["string_id"] == "INV7-01"
        assert check["cad_inferred_binding"]["label_ref"]["unit_id"] == "ref1-L1"
        assert check["label_bindings_supported"] == 4
    else:
        assert "cad_label_candidate" not in check and "cad_inferred_binding" not in check


@pytest.mark.parametrize("fault", ["double", "extra", "color", "count", "split", "close"])
def test_incomplete_or_competing_grid_evidence_prevents_rematch(tmp_path, fault):
    doc = ezdxf.new()
    m = missing_wiring(doc, fault=fault)
    if fault == "split":
        m.add_line((38, -30), (60, -30), dxfattribs={"layer": "grid"})
        m.add_text("MPPT1", dxfattribs=dict(layer="grid", height=1, insert=(42, -26)))
    if fault == "close":
        m.add_lwpolyline([(16, 13.1), (150, 13.1)], dxfattribs={"layer": "other"})
    result, spy = run_document(tmp_path, doc)
    assert not result.delivery and spy.calls
    task, = (tmp_path / "runs").iterdir()
    review = json.loads((task / "result/issues.json").read_text())["issues"]
    assert any(i["type"] == "missing_label" for i in review)
    if fault == "color":
        assert sum(i["type"] == "missing_terminal" for i in review) == 1
    assert not json.loads((task / "corrections.json").read_text())["corrections"]


def test_repeated_first_vertex_is_a_closed_outline_not_a_cable():
    from pv_topology.tools.reverse import _cad_paths
    doc = ezdxf.new()
    m = doc.modelspace()
    for x in (0, 10):
        m.add_lwpolyline([(x, 0), (x + 8, 0), (x + 8, 4), (x, 4)], close=True)
    m.add_lwpolyline([(2, 2), (16, 2), (16, 8), (2, 8), (2, 2)])
    assert not _cad_paths(m)
    m.add_lwpolyline([(2, 2), (16, 2)])
    route, = _cad_paths(m)
    assert len(route["outlines"]) == 2


def test_long_cad_caption_is_ranked_by_the_same_point_on_every_wire():
    from shapely import STRtree, box
    from pv_topology.tools.path_geometry import adjacent_labels

    labels = STRtree([box(0, 0, 80, 14)])
    local = dict(axis=[(0, 15), (80, 15)], outlines=[[x, 0, x+10, 20] for x in range(0, 80, 10)])
    neighbor = dict(axis=[(86, 0), (86, 19)], outlines=[[100, 0, 120, 10], [100, 10, 120, 20]])
    assert list(adjacent_labels(local, labels, use_center=True)) == [((0., 0., 80., 14.), 8, 10)]
    assert not list(adjacent_labels(neighbor, labels, use_center=True))


def test_titled_wiring_frame_owns_its_untitled_roof_border(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    for x in (0, 230):
        make_frame(model, x, 10, "屋面光伏组件串接示意图")
        model.add_text(f"INV{x}-01(10)", dxfattribs={"insert": (x + 24, 13), "height": 1})
        model.add_lwpolyline([(x+6, 4), (x+175, 4), (x+175, 30), (x+6, 30)],
                             close=True, dxfattribs={"layer": "roof"})
    path = tmp_path / "nested.dxf"
    doc.saveas(path)
    frames = cad_candidates(path)["layouts"][0]["wiring_frames"]
    assert [(f["component_like"], f["label_count"]) for f in frames] == [(10, 1), (10, 1)]
    assert all(f["title_hints"] for f in frames)
    model.add_text("分区组串接线图", dxfattribs={"insert": (50, 25), "height": 1})
    doc.saveas(path)
    assert not cad_candidates(path)["layouts"][0]["wiring_frames"]
