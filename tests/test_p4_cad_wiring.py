from pathlib import Path

import ezdxf
import pytest

from pv_topology.engineering import cad, cad_wiring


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
