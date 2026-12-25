from math import cos, radians, sin

import ezdxf
import pytest
from shapely.geometry import box

from pv_topology.engineering import cad, cad_wiring, wiring_geometry
from pv_topology.workflow.fact_validation import ValidationReport
from pv_topology.workflow.fact_verification import Observations, verify_relations
from test_p4_cad_delivery import _mixed_document


def _wire(angle, pitch=5):
    doc = ezdxf.new()
    model = doc.modelspace()
    a = radians(angle)

    def transform(x, y):
        return (1000 + x*cos(a) - y*sin(a), 2000 + x*sin(a) + y*cos(a))

    panels = []
    for x in [0, pitch, 2*pitch]:
        contour = [transform(x, 0), transform(x+4, 0), transform(x+4, 8), transform(x, 8)]
        model.add_lwpolyline(contour, close=True)
        panels.append(contour)
    model.add_line(transform(-1, 4), transform(15, 4))
    model.add_text("INV7-01(3)", dxfattribs={"insert": transform(4, 4.1), "height": .5})
    scene = cad.scene_from_document(doc, "Model", source_id="main")
    return cad_wiring.observe_wiring(scene), panels


def _facts(polygons):
    doc, objects, evidence = _mixed_document()
    evidence["E1"].update(unit_id="L1", bbox=[900, 1900, 1100, 2100])
    doc["survey"][0]["unit_id"] = "L1"
    series, = doc["relations"]
    series["order"].update(value=None, status="unresolved")
    series["edges"] = []
    for key, polygon in zip(["M1", "M2", "M3"], polygons, strict=True):
        objects[key]["polygon"] = polygon
    return doc, objects, evidence


@pytest.mark.parametrize("angle", [0, -17, 32, 142])
def test_rotated_cad_passage_and_fact_check_use_native_contours(angle):
    observation, polygons = _wire(angle)
    route, = observation.routes
    ids = ["M1", "M2", "M3"]
    if angle:
        assert box(*route.panels[0]).intersection(box(*route.panels[1])).area > 1
    verdict = wiring_geometry.verify_series_geometry([("L1", route, ids)], ids)
    assert verdict.membership == "supported"
    for analysis in [route.evidence["geometry"], verdict.evidence["parts"][0]["analysis"]]:
        assert [p["kind"] for p in analysis["passages"]] == ["through"] * 3
        assert [p["interior_length"] for p in analysis["passages"]] == pytest.approx([4] * 3)
    doc, objects, evidence = _facts(polygons)
    sources = Observations(routes={"L1": [route]})

    def check():
        report = ValidationReport(None, "inventory")
        verify_relations(sources, doc, objects, evidence, report, replay=None)
        return report.verification["R1"]["membership"]

    assert check() == "supported"
    if angle:
        objects["M2"]["polygon"] = list(box(*route.panels[1]).exterior.coords)
        assert check() == "insufficient"


def test_true_rotated_overlap_stays_unresolved():
    observation, _ = _wire(32, pitch=3.5)
    assert not observation.routes
    assert [item.reason for item in observation.unresolved] == ["overlapping_panels"]


def test_embedded_symbol_cannot_silently_erase_a_panel_from_the_middle_of_a_row():
    doc = ezdxf.new()
    model = doc.modelspace()
    marker = doc.blocks.new("marker")
    marker.add_lwpolyline([(0, 0), (1, 0), (1, 1), (0, 1)], close=True)
    for x in [0, 5, 10]:
        model.add_lwpolyline([(x, 0), (x+4, 0), (x+4, 8), (x, 8)], close=True)
    model.add_blockref("marker", (6, 1))
    model.add_line((-1, 4), (15, 4))
    model.add_text("INV7-01", dxfattribs={"insert": (5, 4.1), "height": .5})
    scene = cad.scene_from_document(doc, "Model", source_id="main")
    result = cad_wiring.observe_wiring(scene)
    route, = result.routes
    assert route.panels == [(0, 0, 4, 8), (5, 0, 9, 8), (10, 0, 14, 8)]
    model.add_blockref("marker", (6, 3.5))
    alternative = cad_wiring.observe_wiring(cad.scene_from_document(doc, "Model", source_id="main"))
    assert not alternative.routes
    assert any(item.reason == "overlapping_panels" for item in alternative.unresolved)


@pytest.mark.parametrize("angle", [0, -17, 32, 142])
def test_center_terminal_is_rotation_invariant_but_short_endpoint_remains_ambiguous(angle):
    from shapely import Polygon, STRtree

    a = radians(angle)

    def point(x, y=1192):
        return (1e5 + x*cos(a)-y*sin(a), -5e5 + x*sin(a)+y*cos(a))

    width = 1303.2
    shape = Polygon([point(0, 0), point(width, 0), point(width, 2384), point(0, 2384)])
    for end, expected in ((width/2, "terminal_passage"), (width/2-.01, "partial_endpoint")):
        result = wiring_geometry.analyze_route([point(-100), point(end)], STRtree([shape]))
        assert result["passages"][0]["kind"] == expected


def test_overlapping_same_code_competitor_is_not_hidden_by_one_clear_route():
    clear, polygons = _wire(0)
    ambiguous, _ = _wire(32, pitch=3.5)
    sources = Observations(routes={"L1": clear.routes}, ambiguous={"L1": ambiguous.unresolved})
    doc, objects, evidence = _facts(polygons)
    report = ValidationReport(None, "inventory")
    verify_relations(sources, doc, objects, evidence, report, replay=None)
    assert report.verification["R1"]["membership"] == "insufficient"
    assert "SERIES_OWNER_UNRESOLVED" in report.blocking
