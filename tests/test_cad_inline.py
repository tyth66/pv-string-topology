"""CAD title frames must close on original caption, cable and component occurrences."""

import ezdxf
import pytest
from shapely import STRtree, box

from pv_topology.engineering import cad, cad_inline, cad_wiring
from pv_topology.extract.cad import inline
from pv_topology.tools.cad_paths import cad_auxiliary_locations
from pv_topology.tools.reverse import _cad_paths


def _booklet(tmp_path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    module = doc.blocks.new("CELL")
    module.add_lwpolyline([(0, 0), (400, 0), (400, 800), (0, 800)], close=True, dxfattribs={"layer": "panels"})
    for x, title in [(0, "屋面组件排布及串线图"), (10000, "屋面电缆桥架平面图")]:
        model.add_lwpolyline([(x, 0), (x+9000, 0), (x+9000, 6000), (x, 6000)], close=True)
        model.add_text(title, dxfattribs={"height": 100, "insert": (x+200, 5300)})
        for j in range(2):
            y = 800 + j * 2000
            for left in (400, 900, 2900, 3400):
                model.add_blockref("CELL", (x+left, y))
            model.add_lwpolyline([(x+500, y+400), (x+3650, y+400)], dxfattribs={"layer": "wire"})
            model.add_text(f"3NB06-MPPT0{j+1}-0{j+1}(4)", dxfattribs={
                "height": 180, "insert": (x+850, y+310), "layer": "wire"})
    model.add_lwpolyline([(20000, 0), (29000, 0), (29000, 6000), (20000, 6000)], close=True)
    model.add_text("图 纸 名 称", dxfattribs={"height": 100, "insert": (26000, 800)})
    model.add_text("光伏组件接线示意图", dxfattribs={"height": 100, "insert": (26000, 500)})
    path = tmp_path / "frames.dxf"
    doc.saveas(path)
    return path, doc


def test_nested_occurrences_keep_only_real_sheets_and_unordered_members(tmp_path):
    path, doc = _booklet(tmp_path)
    sheets, schematics = inline.drawing(doc.modelspace())
    sheet, = sheets
    assert len(sheet.copies) == 1 and len(sheet.modules) == 8
    assert [f["title"] for f in schematics] == ["光伏组件接线示意图"]
    result = inline.manifest(path, {"source_id": "ref1", "bounds": sheet.bounds, "layout": "Model"}, sheet)
    ids = {m["module_id"] for m in result["inventory"]["modules"]}
    assert len(ids) == 8 and all(uid.startswith("cad:ref1:ref1:model:") for uid in ids)
    assert {m for row in result["routes"] for m in row["member_ids"]} == ids
    assert all(r["status"] == "membership_only" and len(r["member_ids"]) == 4 for r in result["routes"])
    observed = cad_wiring.observe_wiring(cad.load_scene(path, "Model"))
    assert not observed.unresolved
    assert [(r.code, len(r.panels), r.directed) for r in observed.routes] == [
        ("3NB06-MPPT01-01", 4, False), ("3NB06-MPPT02-02", 4, False)]
    assert [r.evidence["inline_access"]["mppt"] for r in observed.routes] == ["MPPT01", "MPPT02"]
    native = _cad_paths(doc.modelspace())
    assert len(native) == 2 and all(p["member_set"] and len(p["outlines"]) == 4 for p in native)
    assert {p["label_handle"] for p in native} == {p["handle"] for p in sheet.labels.values()}


@pytest.mark.parametrize("fault", ["moved_wire", "relabelled", "moved_caption", "ambiguous", "missing_panel"])
def test_different_or_incomplete_auxiliary_view_does_not_close(tmp_path, fault):
    path, _ = _booklet(tmp_path)
    scene = cad.load_scene(path, "Model")
    assert cad_inline.read_sheets(scene.primitives)
    items = scene.primitives
    labels = [p for p in items if "-MPPT" in p.get("text", "") and p["bbox"][0] > 10000]
    if fault == "moved_wire":
        wire = next(p for p in items if p["layer"] == "wire" and "text" not in p and p["bbox"][0] > 10000)
        wire["points"][-1][0] += 1
    elif fault == "relabelled":
        labels[0]["text"] = "3NB06-MPPT09-09(4)"
    elif fault == "moved_caption":
        labels[0]["points"][0][0] += 800
        labels[0]["bbox"][0] += 800
        labels[0]["bbox"][2] += 800
    elif fault == "ambiguous":
        labels[0]["bbox"] = labels[1]["bbox"]
    else:
        items.remove(next(p for p in items if p["layer"] == "panels" and p["bbox"][0] > 10000))
    assert not cad_inline.read_sheets(items)


def test_unlabelled_diagram_passages_cannot_hide_a_competing_route_or_measured_cell():
    bounds = (10, 20, 30, 40)
    passage = dict(schematic_frame=dict(title="接线原理图", bbox=[0, 0, 200, 200]))
    unit = dict(signals=dict(wiring_frames=[{"handle": "primary"}]))
    pair = ([None, None], bounds)
    empty = STRtree([])
    args = ([passage], [pair])
    assert cad_auxiliary_locations(*args, empty, unit, []) == {bounds: "labelled_schematic"}
    assert not cad_auxiliary_locations(*args, STRtree([box(80, 10, 90, 30)]), unit, [])
    assert not cad_auxiliary_locations(*args, empty, unit, [("M", (101, 50, 111, 70))])
    assert not cad_auxiliary_locations([passage, {}], [pair, pair], empty, unit, [])


def test_legend_must_be_unique_inside_its_note_and_agree_with_the_wiring_frame(tmp_path):
    path, _ = _booklet(tmp_path)
    items = cad.load_scene(path, "Model").primitives
    note = dict(text="表示屋面光伏组件8块", bbox=[4000, 2000, 5000, 2500], handle="note",
                entity_type="MTEXT", layer="text", closed=False)
    symbol = dict(entity_type="LWPOLYLINE", closed=True, layer="panels", handle="symbol", block_path=[],
                  points=[(4100, 2100), (4200, 2100), (4200, 2300), (4100, 2300)], bbox=[4100, 2100, 4200, 2300])

    def legends(*extra):
        sheet, = cad_inline.read_sheets([*items, *extra])
        return sheet.legends

    assert legends(note, symbol) == [dict(handle="symbol", note="note")]
    assert not legends(dict(note, text="表示屋面光伏组件9块"), symbol)
    assert not legends(dict(note, bbox=[4600, 2000, 5000, 2500]), symbol)
    assert not legends(note, symbol, dict(symbol, handle="other"))
    assert not legends(note, dict(symbol, block_path=["CELL"]))
    assert not legends(note, dict(symbol, layer="wire"))
