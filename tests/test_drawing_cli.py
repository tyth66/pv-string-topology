import json
import subprocess
import sys

import pymupdf


def test_drawing_cli_queries_the_selected_page_and_renders_it(tmp_path):
    pdf = tmp_path / "test.pdf"
    with pymupdf.open() as doc:
        for label in ("Neighbor", "Selected"):
            doc.new_page().insert_text((50, 50), label)
        doc.save(pdf)

    def run(tool, **params):
        return json.loads(subprocess.check_output(
            [sys.executable, "-m", "pv_topology", tool, json.dumps(params), "--root", str(tmp_path)]))

    found = run("discover", source=pdf.name)
    target = dict(task_id=found["task_id"], unit_id=found["units"][1]["unit_id"])
    text = run("query_primitives", **target, kind="text")
    assert "Selected" in json.dumps(text)
    assert "Neighbor" not in json.dumps(text)
    view = run("view_unit", **target, output="original.png")
    assert view["page"] == 2
    assert (tmp_path / "original.png").read_bytes().startswith(b"\x89PNG")


def test_dxf_proposal_uses_original_handles_and_preserves_scope(tmp_path):
    from pv_topology import tools
    from pv_topology.extract.sources import load_dxf_document
    from test_minimal_pipeline import wiring_dxf

    drawing = tmp_path / "book.dxf"
    wiring_dxf(drawing)
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, drawing.name)["task_id"]
    tools.view_unit(store, task, "L1")
    _, view = tools.view_unit(store, task, "L1", bbox=[-2, -2, 20, 10])
    tools.classify_units(store, task, {"L1": dict(decision="extract", roles=["wiring"], reason="CAD wiring")})
    handles = [e.dxf.handle for e in load_dxf_document(drawing)[0].modelspace()]
    row = dict(string_id="A-01", label=handles[3], modules=handles[:2], path=[handles[2]])
    observation = dict(source_ref=view["source_ref"], basis="cable crosses both panels", strings=[row])
    config = {"wiring_observations": {"L1-R1": observation}}
    trial = tools.trial_regions(store, task, ["L1-R1"], config)
    assert not trial["problems"]
    candidate = tools.merge_regions(store, task, {"L1-R1": trial["trial_id"]}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    summary = tools.compile_candidate(store, task, candidate)["topology_summary"]
    assert (summary["assigned_module_count"], summary["series_edge_count"]) == (2, 1)
    result = tools.validate_candidate(store, task, candidate)
    assert result["pending_units"] == ["L2"]
    assert result["status"] == "needs_classification"


def test_mppt_comparison_preserves_ambiguity_without_binding(tmp_path):
    import pytest
    from pv_topology.contracts.bundle import build_bundle
    from pv_topology import tools

    fixtures = pytest.importorskip("test_association_integration")
    from test_device_snapshot import _inverter, _mppt, _payload, _string

    bundle = build_bundle("drawing", fixtures._drawing_snapshot(), "2026-12-22")
    (tmp_path / "bundle.json").write_text(json.dumps(bundle))
    devices = [
        _inverter("B", [_mppt("b2", 2, [_string("b-idle", 2, is_main=False)]),
                        _mppt("b1", 1, [_string("b", 1)])]),
        _inverter("A", [_mppt("a1", 1, [_string("a", 5)])]),
        _inverter("C", [_mppt("c2", 2, [_string("c", 1)])]),
    ]
    path = tmp_path / "devices.json"
    path.write_text(json.dumps(_payload(devices)))
    args = dict(bundle="bundle.json", devices=path.name, plant_id="819")
    result = json.loads(subprocess.check_output(
        [sys.executable, "-m", "pv_topology", "compare_mppts", json.dumps(args), "--root", str(tmp_path)]))
    assert result["occupancy_groups"] == [
        dict(strings_by_mppt={"1": 1}, drawing_inverters=[dict(uid="inv-1", code="INV01")],
             device_inverter_ids=["A", "B"]),
        dict(strings_by_mppt={"2": 1}, drawing_inverters=[], device_inverter_ids=["C"]),
    ]
    store = tools.TaskStore(tmp_path)
    path.write_text(json.dumps(_payload(devices[::-1])))
    assert json.loads(json.dumps(tools.compare_mppts(store, **args)))["occupancy_groups"] == result["occupancy_groups"]
    bundle["preview"] = True
    (tmp_path / "bundle.json").write_text(json.dumps(bundle))
    with pytest.raises(ValueError, match="delivery quality"):
        tools.compare_mppts(store, **args)


def test_cad_observations_recheck_transformed_poles_and_orient_members(tmp_path):
    import ezdxf
    import pytest
    from pv_topology.extract.observations import observed_wiring

    doc = ezdxf.new()
    layout = doc.modelspace()
    for name, x in (("正", 0), ("负", 26)):
        block = doc.blocks.new(name)
        block.add_circle((0, 0), 1)
        block.add_line((-1, 0), (1, 0))
        if name == "正":
            block.add_line((0, -1), (0, 1))
        layout.add_blockref(name, (x, 2), dxfattribs={"rotation": 15})
    plus, minus = [e.dxf.handle for e in layout]
    wire = layout.add_line((25, 2), (1, 2)).dxf.handle
    panels = [layout.add_lwpolyline([(x, 0), (x+8, 0), (x+8, 4), (x, 4)], close=True).dxf.handle for x in (3, 15)]
    text = layout.add_text("S01(2)", dxfattribs={"insert": (4, 6)}).dxf.handle
    drawing = tmp_path / "poles.dxf"
    doc.saveas(drawing)
    region = dict(layout="Model", mode="cad_polyline", bounds=None, region_id="R")
    row = dict(string_id="S01", label=text, modules=panels[::-1], path=[wire], terminal_handles=[plus, minus])

    def observe(source, **changes):
        obs = dict(source_ref=dict(bbox=[-2, -2, 28, 10]), basis="original poles", strings=[dict(row, **changes)])
        return observed_wiring(source, region, obs)["manifest"]["routes"][0]

    route = observe(drawing)
    assert route["direction_basis"] == "verified_polarity"
    assert route["ordered_module_ids"] == [f"R-{h}" for h in panels]
    assert route["terminal_handles"] == [plus, minus]
    assert route["source_polyline_xy"] == [[1, 2], [25, 2]]
    with pytest.raises(ValueError, match="terminal handles"):
        observe(drawing, terminal_handles=[minus, plus])
    conflicting = layout.add_blockref("负", (0, 2))
    doc.saveas(tmp_path / "ambiguous.dxf")
    with pytest.raises(ValueError, match="one viewed polarity"):
        observe(tmp_path / "ambiguous.dxf")
    layout.delete_entity(conflicting)
    doc.blocks.get("正").delete_all_entities()
    doc.saveas(tmp_path / "missing.dxf")
    with pytest.raises(ValueError, match="polarity"):
        observe(tmp_path / "missing.dxf")


def test_pdf_outline_label_and_filled_cable_are_checked_against_originals(tmp_path, monkeypatch):
    import pytest
    from pv_topology.extract.glyph import recognition
    from pv_topology.extract.observations import observed_wiring

    pdf = tmp_path / "outlined.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=120, height=90)
        for x in (10, 50):
            page.draw_rect((x, 20, x+30, 60))
        shape = page.new_shape()
        for end in (90, 110):
            start = 5 if end == 90 else 90
            shape.draw_polyline([(start, 39), (start, 41), (end, 39), (start, 39)])
            shape.draw_polyline([(start, 41), (end, 39), (end, 41), (start, 41)])
        shape.finish(width=0, color=(1, 0, 0), fill=(1, 0, 0), closePath=False)
        shape.commit()
        for x in (10, 15):
            page.draw_line((x, 5), (x, 12))
        doc.save(pdf)
    with pymupdf.open(pdf) as doc:
        paths = doc[0].get_drawings()
    seqnos = [p["seqno"] for p in paths[3:]]
    label = dict(code="S01", text="S01(2)", count=2, bbox=[10, 5, 15, 12], seqnos=seqnos)
    monkeypatch.setattr(recognition, "original_labels", lambda page: iter([label]))
    row = dict(string_id="S01", label={"seqnos": seqnos}, modules=[0, 1], path=[paths[2]["seqno"]])
    region = dict(mode="pdf", page=1, region_id="area", bounds=None)

    def run(item, top=0):
        observation = dict(source_ref=dict(bbox=[0, top, 120, 90]), basis="printed outline", strings=[item])
        return observed_wiring(pdf, region, observation)["manifest"]

    manifest = run(row)
    assert manifest["labels"][0]["source_ref"] == dict(seqnos=seqnos, bbox=label["bbox"])
    assert manifest["labels"][0]["expected_count"] == 2
    assert manifest["routes"][0]["ordered_module_ids"] == ["area-0", "area-1"]
    assert {y for _, y in manifest["routes"][0]["source_polyline_pt"]} == {40}
    for bad in (dict(string_id="S02"), dict(label={"seqnos": seqnos[:-1]}),
                dict(label={"seqnos": seqnos, "code": "S01"}), dict(label={"seqnos": [False]})):
        with pytest.raises(ValueError):
            run({**row, **bad})
    with pytest.raises(ValueError):
        run(row, top=10)
