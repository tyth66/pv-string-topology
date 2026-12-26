from pathlib import Path

import ezdxf
import pytest

from pv_topology.engineering import cad, cad_access, cad_wiring


def _module(model, x, y, layer="PV"):
    model.add_lwpolyline(
        [(x, y), (x + 4, y), (x + 4, y + 8), (x, y + 8)],
        close=True,
        dxfattribs={"layer": layer},
    )


def _array_and_wire(model, *, x=0, label="INV7-01(3)", polarities=("+", "-"), vertical_cross=False):
    for index in range(3):
        _module(model, x + index * 5, 0)
    wire = model.add_lwpolyline([(x - 1, 4), (x + 14, 4)], dxfattribs={"layer": "WIRE", "color": 1})
    if label:
        model.add_text(label, dxfattribs={"insert": (x + 5, 4.45), "height": 0.5})
    if polarities:
        if polarities[0]:
            model.add_text(polarities[0], dxfattribs={"insert": (x - 0.9, 4.1), "height": 0.4})
        if polarities[1]:
            model.add_text(polarities[1], dxfattribs={"insert": (x + 13.9, 4.1), "height": 0.4})
    if vertical_cross:
        model.add_line((x + 7, -1), (x + 7, 9), dxfattribs={"layer": "WIRE", "color": 1})
    return wire


def _scene(tmp_path: Path, *builders, layout="Model"):
    doc = ezdxf.new("R2010")
    for builder in builders:
        builder(doc)
    path = tmp_path / "wiring.dxf"
    doc.saveas(path)
    return cad.load_scene(path, layout)


def test_only_unlabelled_native_cable_needs_unique_adjacent_mppt_row(tmp_path: Path):
    def build(doc):
        model = doc.modelspace()
        for n, x in enumerate((0, 4.25, 8.5), 1):
            for y in (0, 8.25, 16.5):
                _module(model, x, y)
            model.add_lwpolyline([(x + 2, 2), (x + 2, 22)], dxfattribs={"layer": "WIRE", "color": 1})
            if n != 2:
                model.add_text(f"INV7-{n:02d}(3)", dxfattribs={"insert": (x + 1.8, 6), "height": .3})

    scene = _scene(tmp_path, build)
    view = scene.primitives[0]["view_id"]
    rows = [cad_access.CadAccessRow("INV7", f"INV7-{n:02d}", "MPPT1", "", 3, n, (0, n, 2, n + 1), str(n),
                                    evidence=dict(occurrence_ids=["merged", f"row-{n}"])) for n in (1, 2, 3)]
    table = cad_access.CadAccessTable("INV7", (0, 1, 2, 4), {}, rows, ("no_terminal_column",),
                                      {}, "table", (view,), "supported")
    routes = {r.code: r for r in cad_wiring.observe_wiring(scene, tables=[table]).routes}
    assert set(routes) == {row.code for row in rows}
    missing = routes["INV7-02"]
    assert not missing.directed and missing.evidence["label"] is None
    assert missing.evidence["inferred_label"]["peers"] == ["INV7-01", "INV7-03"]
    rows[1].evidence["occurrence_ids"] = ["another", "row-2"]
    assert {r.code for r in cad_wiring.observe_wiring(scene, tables=[table]).routes} == {"INV7-01", "INV7-03"}


def test_native_wire_path_recovers_members_and_polarity_direction(tmp_path: Path):
    scene = _scene(tmp_path, lambda doc: _array_and_wire(doc.modelspace()))
    observation = cad_wiring.observe_wiring(scene)
    route, = observation.routes
    assert route.code == "INV7-01"
    assert len(route.panels) == 3
    assert route.directed is True
    assert route.polyline[0] == pytest.approx([-1.0, 4.0])
    assert route.polyline[-1] == pytest.approx([14.0, 4.0])
    assert route.evidence["polarity"]["status"] == "supported"
    assert route.evidence["wire"]["entity_id"]
    assert len(route.evidence["panels"]) == 3


def test_missing_or_one_sided_polarity_keeps_members_but_never_outputs_direction(tmp_path: Path):
    scene = _scene(tmp_path, lambda doc: _array_and_wire(doc.modelspace(), polarities=("+", None)))
    observation = cad_wiring.observe_wiring(scene)
    route, = observation.routes
    assert len(route.panels) == 3
    assert route.directed is False
    assert route.evidence["polarity"]["status"] == "not_checked"


def test_crossing_lines_without_shared_endpoint_are_not_joined(tmp_path: Path):
    scene = _scene(tmp_path, lambda doc: _array_and_wire(doc.modelspace(), vertical_cross=True))
    observation = cad_wiring.observe_wiring(scene)
    route, = observation.routes
    assert [list(point) for point in route.polyline] == [[-1.0, 4.0], [14.0, 4.0]]
    assert all(point[0] != 7.0 for point in route.polyline)


def test_block_internal_decoration_is_not_a_wire(tmp_path: Path):
    handles = {}

    def build(doc):
        module = doc.blocks.new("PV_MODULE")
        module.add_lwpolyline([(0, 0), (4, 0), (4, 8), (0, 8)], close=True, dxfattribs={"layer": "PV"})
        decoration = module.add_line((0, 4), (4, 4), dxfattribs={"layer": "DECOR"})
        handles["decoration"] = decoration.dxf.handle
        model = doc.modelspace()
        for index in range(3):
            model.add_blockref("PV_MODULE", (index * 5, 0))
        wire = model.add_lwpolyline([(-1, 4), (14, 4)], dxfattribs={"layer": "WIRE", "color": 1})
        model.add_text("INV7-01(3)", dxfattribs={"insert": (5, 4.45), "height": 0.5})
        handles["wire"] = wire.dxf.handle

    scene = _scene(tmp_path, build)
    observation = cad_wiring.observe_wiring(scene)
    route, = observation.routes
    assert len(route.panels) == 3
    assert route.evidence["wire"]["handle"] == handles["wire"]
    assert route.evidence["wire"]["entity_id"].endswith(handles["wire"])
    assert all(panel["handle"] != handles["decoration"] for panel in route.evidence["panels"])


def test_repeated_viewports_report_one_physical_route_with_two_views(tmp_path: Path):
    def build(doc):
        _array_and_wire(doc.modelspace())
        sheet = doc.layouts.get("Layout1")
        sheet.add_viewport(center=(10, 10), size=(30, 20), view_center_point=(6, 4), view_height=20, status=1)
        sheet.add_viewport(center=(45, 10), size=(30, 20), view_center_point=(6, 4), view_height=20, status=1)

    scene = _scene(tmp_path, build, layout="Layout1")
    observation = cad_wiring.observe_wiring(scene)
    route, = observation.routes
    assert len(route.panels) == 3
    assert len(route.evidence["views"]) == 2


def test_same_printed_code_on_two_independent_subjects_is_not_confirmed(tmp_path: Path):
    def build(doc):
        model = doc.modelspace()
        _array_and_wire(model, x=0, polarities=())
        _array_and_wire(model, x=40, polarities=())

    scene = _scene(tmp_path, build)
    observation = cad_wiring.observe_wiring(scene)
    assert not observation.routes
    assert any(item.reason == "duplicate_subject" for item in observation.unresolved)


def test_label_count_alone_without_a_wire_never_creates_a_route(tmp_path: Path):
    def build(doc):
        model = doc.modelspace()
        for index in range(3):
            _module(model, index * 5, 0)
        model.add_text("INV7-01(3)", dxfattribs={"insert": (5, 4.45), "height": 0.5})

    scene = _scene(tmp_path, build)
    observation = cad_wiring.observe_wiring(scene)
    assert not observation.routes
    assert not [item for item in observation.unresolved if item.code == "INV7-01"]


@pytest.mark.parametrize(("code", "unit"), [(0, "unitless"), (7, "km")])
def test_generic_inventory_unit_reads_the_native_document_without_rescaling(code, unit):
    doc = ezdxf.new()
    doc.units = code
    doc.modelspace().add_line((2, 3), (4, 9))
    scene = cad.scene_from_document(doc, "Model", unit="drawing_unit")
    assert scene.unit == unit
    assert list(scene.primitives[0]["bbox"]) == [2, 3, 4, 9]
    if code == 0:
        with pytest.raises(ValueError, match="Unitless"):
            cad.convert_units(1, scene.unit, "mm")


@pytest.mark.parametrize("case", ["complete", "other_wire", "two_label_choices", "extra_label", "duplicate_panel"])
def test_counted_cad_layer_requires_unique_ownership_in_the_entire_view(tmp_path: Path, case):
    def build(doc):
        model = doc.modelspace()
        for n, x in enumerate((0, 4.25), 1):
            for y in (0, 8.25, 16.5):
                _module(model, x, y)
            model.add_lwpolyline([(x + 2, 2), (x + 2, 22)], dxfattribs={"layer": "WIRE", "color": 1})
            start = 3.22 if case == "two_label_choices" else x + 1.1
            model.add_text(f"INV7-{n:02d}(3)", dxfattribs={"insert": (start, 3 * n), "height": .4})
        if case == "other_wire":
            # Other layer, far from either caption, still crosses both end modules.
            model.add_line((.5, 20), (7.5, 20), dxfattribs={"layer": "EXTRA"})
        if case == "extra_label":
            model.add_text("INV8-01(3)", dxfattribs={"insert": (1.1, 16), "height": .4})
        if case == "duplicate_panel":
            _module(model, 0, 0, layer="DUP")

    scene = _scene(tmp_path, build)
    view = scene.primitives[0]["view_id"]
    rows = [cad_access.CadAccessRow("INV7", f"INV7-{n:02d}", "MPPT1", "", 3, n, (0, n, 2, n + 1), str(n),
                                    evidence=dict(occurrence_ids=["merged", f"row-{n}"])) for n in (1, 2)]
    table = cad_access.CadAccessTable("INV7", (0, 1, 2, 3), {}, rows, ("no_terminal_column",),
                                      {}, "table", (view,), "supported")
    routes = cad_wiring.observe_wiring(scene, tables=[table]).routes
    covers = [r for r in routes if "counted_array" in r.evidence]
    if case != "complete":
        assert not covers
        return
    assert [(r.code, len(r.panels)) for r in covers] == [("INV7-01", 3), ("INV7-02", 3)]
    assert len({tuple(panel) for r in covers for panel in r.panels}) == 6
    assert all(not r.directed for r in covers)
