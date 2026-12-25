from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pymupdf

from pv_topology.contracts.facts import parse_facts
from pv_topology.engineering import cad, cad_wiring, wiring, wiring_geometry
from pv_topology.workflow import fact_hints
from pv_topology.workflow.fact_inventory import DrawingInventory


def _fold_panels() -> list[tuple[float, float, float, float]]:
    top = [(x, 0.0, x + 16.0, 16.0) for x in (0.0, 18.0, 36.0, 54.0)]
    bottom = [(x, 18.0, x + 16.0, 34.0) for x in (0.0, 18.0, 36.0, 54.0)]
    return [*top, *reversed(bottom)]


def _fold_path() -> list[tuple[float, float]]:
    return [(-2.0, 8.0), (55.5, 8.0), (55.5, 26.0), (-2.0, 26.0)]


def _route(polyline, panels, *, code="N13-1", directed=False):
    return SimpleNamespace(
        code=code,
        polyline=list(polyline),
        panels=list(panels),
        directed=directed,
        evidence={},
    )


def test_offset_fold_retains_competing_membership_interpretations():
    panels = _fold_panels()
    evidence = wiring_geometry.analyze_route(_fold_path(), panels)

    interpretations = {item["id"]: item for item in evidence["interpretations"]}
    assert evidence["ambiguous"] is True
    assert len(interpretations["through_passage"]["panels"]) == 6
    assert len(interpretations["interior_passage"]["panels"]) == 8

    partial = [
        item
        for item in evidence["passages"]
        if tuple(item["panel"]) in {(54.0, 0.0, 70.0, 16.0), (54.0, 18.0, 70.0, 34.0)}
    ]
    assert len(partial) == 2
    assert all(item["kind"] == "edge_turn" for item in partial)
    assert all(not item["x_center_crossed"] for item in partial)


def test_off_center_full_passage_is_not_rejected_by_center_distance():
    panel = (0.0, 0.0, 20.0, 40.0)
    evidence = wiring_geometry.analyze_route([(-5.0, 1.0), (25.0, 1.0)], [panel])

    interpretation = next(item for item in evidence["interpretations"] if item["id"] == "through_passage")
    assert interpretation["panels"] == [list(panel)]
    assert evidence["passages"][0]["kind"] == "through"
    assert evidence["passages"][0]["center_distance"] > 1.0


def test_boundary_grazing_is_evidence_but_never_membership():
    panels = [(0.0, 0.0, 16.0, 16.0), (20.0, 8.0, 36.0, 24.0)]
    evidence = wiring_geometry.analyze_route([(-2.0, 8.0), (40.0, 8.0)], panels)

    assert [item["panel"] for item in evidence["passages"]] == [list(panels[0])]
    assert evidence["grazing"]
    assert evidence["grazing"][0]["panel"] == list(panels[1])
    assert all(len(item["panels"]) == 1 for item in evidence["interpretations"])


def test_turn_in_and_out_same_edge_is_not_promoted_to_through_membership():
    panel = (20.0, 20.0, 60.0, 60.0)
    evidence = wiring_geometry.analyze_route(
        [(10.0, 30.0), (40.0, 30.0), (40.0, 50.0), (10.0, 50.0)],
        [panel],
    )

    assert evidence["passages"][0]["kind"] == "turn_out"
    interpretations = {item["id"]: item for item in evidence["interpretations"]}
    assert interpretations["interior_passage"]["panels"] == [list(panel)]
    assert interpretations["through_passage"]["panels"] == []


def test_wire_relations_distinguish_crossing_junction_and_t_contact():
    relations = wiring_geometry.wire_relations(
        {
            "horizontal": [(0.0, 5.0), (10.0, 5.0)],
            "vertical": [(5.0, 0.0), (5.0, 10.0)],
            "endpoint": [(10.0, 5.0), (15.0, 9.0)],
            "tee": [(5.0, 5.0), (5.0, 12.0)],
        },
        tolerance=0.1,
    )
    kinds = {(item["left"], item["right"]): item["kind"] for item in relations}

    assert kinds[("horizontal", "vertical")] == "crossing_no_junction"
    assert kinds[("horizontal", "endpoint")] == "endpoint_junction"
    assert kinds[("horizontal", "tee")] == "endpoint_on_interior"


def test_wire_relations_keep_collinear_overlap_distinct_from_junction():
    relations = wiring_geometry.wire_relations(
        {
            "outer": [(0.0, 0.0), (20.0, 0.0)],
            "inner": [(4.0, 0.0), (12.0, 0.0)],
        },
        tolerance=0.5,
    )

    assert [(item["left"], item["right"], item["kind"]) for item in relations] == [
        ("outer", "inner", "overlapping_wire")
    ]


def test_geometry_hook_supports_unique_membership_and_blocks_ambiguous_or_contended_sets():
    panels = _fold_panels()
    ids = [f"m{index:02d}" for index in range(1, len(panels) + 1)]
    route = _route(_fold_path(), panels)
    verdict = wiring_geometry.verify_series_geometry(
        [("U1", route, ids)],
        ids,
        submitted_order=None,
    )

    assert verdict.membership == "insufficient"
    assert verdict.reason == "membership_ambiguous"
    assert {len(item["panels"]) for item in verdict.interpretations} == {6, 8}

    straight_panels = [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)]
    straight = _route([(-2.0, 2.0), (34.0, 2.0)], straight_panels, code="S1")
    supported = wiring_geometry.verify_series_geometry(
        [("U1", straight, ["m1", "m2"])],
        ["m1", "m2"],
    )
    assert supported.membership == "supported"
    assert supported.order is None

    wrong = wiring_geometry.verify_series_geometry(
        [("U1", straight, ["m1", "m2"])],
        ["m1"],
    )
    assert wrong.membership == "contradicted"

    competitor = _route([(-2.0, 4.0), (34.0, 4.0)], straight_panels, code="S2")
    contested = wiring_geometry.verify_series_geometry(
        [("U1", straight, ["m1", "m2"])],
        ["m1", "m2"],
        competitors=[("U1", competitor, ["m1", "m2"])],
    )
    assert contested.membership == "insufficient"
    assert contested.reason == "competing_route"


def test_geometry_hook_verifies_order_only_from_directed_routes():
    panels = [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)]
    directed = _route([(2.0, 2.0), (28.0, 2.0)], panels, code="S1", directed=True)

    supported = wiring_geometry.verify_series_geometry(
        [("U1", directed, ["m1", "m2"])],
        ["m1", "m2"],
        ["m1", "m2"],
    )
    contradicted = wiring_geometry.verify_series_geometry(
        [("U1", directed, ["m1", "m2"])],
        ["m1", "m2"],
        ["m2", "m1"],
    )
    undirected = _route(directed.polyline, panels, code="S1", directed=False)
    unknown_direction = wiring_geometry.verify_series_geometry(
        [("U1", undirected, ["m1", "m2"])],
        ["m1", "m2"],
        ["m1", "m2"],
    )

    assert (supported.membership, supported.order, supported.reason) == ("supported", "supported", None)
    assert (contradicted.membership, contradicted.order, contradicted.reason) == (
        "supported",
        "contradicted",
        "order_conflict",
    )
    assert (unknown_direction.membership, unknown_direction.order, unknown_direction.reason) == (
        "supported",
        "insufficient",
        "direction_unverified",
    )


def _draw_fold_pdf(*, scale=1.0, reverse=False):
    document = pymupdf.open()
    page = document.new_page(width=80 * scale, height=40 * scale)
    for x0, y0, x1, y1 in _fold_panels():
        page.draw_rect((x0 * scale, y0 * scale, x1 * scale, y1 * scale), color=(0.3, 0.3, 0.3), width=0.5)
    points = [(x * scale, y * scale) for x, y in _fold_path()]
    if reverse:
        points.reverse()
    page.draw_polyline(points, color=(0.8, 0.1, 0.1), width=1.2)
    page.insert_text((3.0 * scale, 4.5 * scale), "N13-1", fontsize=6 * scale)
    return document


def test_pdf_observer_preserves_geometry_evidence_under_scale_and_reversal():
    for scale, reverse in ((1.0, False), (1.5, True)):
        with _draw_fold_pdf(scale=scale, reverse=reverse) as document:
            observation = wiring.inspect(document[0])

        route = next(route for route in observation.routes if route.code == "N13-1")
        interpretations = {item["id"]: item for item in route.evidence["geometry"]["interpretations"]}
        assert len(interpretations["through_passage"]["panels"]) == 6
        assert len(interpretations["interior_passage"]["panels"]) == 8
        assert route.evidence["geometry"]["ambiguous"] is True


def test_pdf_crossing_routes_report_non_junction_contact_and_contention():
    document = pymupdf.open()
    page = document.new_page(width=240, height=140)
    for bounds in (
        (30.0, 50.0, 50.0, 60.0),
        (110.0, 50.0, 130.0, 60.0),
        (190.0, 50.0, 210.0, 60.0),
        (115.0, 15.0, 125.0, 25.0),
        (115.0, 90.0, 125.0, 100.0),
    ):
        page.draw_rect(bounds, color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_line((20.0, 55.0), (220.0, 55.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.draw_line((120.0, 5.0), (120.0, 125.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.insert_text((22.0, 45.0), "H01(3)", fontsize=8)
    page.insert_text((126.0, 12.0), "V01(3)", fontsize=8)

    observation = wiring.inspect(page)
    routes = {route.code: route for route in observation.routes}
    assert set(routes) == {"H01", "V01"}
    for route in routes.values():
        assert route.evidence["geometry"]["contention"]
        assert any(
            relation["kind"] == "crossing_no_junction"
            for relation in route.evidence["geometry"]["wire_topology"]["relations"]
        )
    route = routes["H01"]
    ids = [f"m{index}" for index in range(len(route.panels))]
    verdict = wiring_geometry.verify_series_geometry([("U1", route, ids)], ids)
    assert verdict.membership == "insufficient"
    assert verdict.reason == "panel_contention"
    assert verdict.evidence["parts"][0]["seqnos"] == route.seqnos
    assert verdict.evidence["parts"][0]["polyline"]


def test_pdf_unbound_crossing_wire_is_evidence_but_not_panel_contention():
    document = pymupdf.open()
    page = document.new_page(width=240, height=140)
    for bounds in (
        (30.0, 50.0, 50.0, 60.0),
        (110.0, 50.0, 130.0, 60.0),
        (190.0, 50.0, 210.0, 60.0),
        (115.0, 15.0, 125.0, 25.0),
        (115.0, 90.0, 125.0, 100.0),
    ):
        page.draw_rect(bounds, color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_line((20.0, 55.0), (220.0, 55.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.draw_line((120.0, 5.0), (120.0, 125.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.insert_text((22.0, 45.0), "H01(3)", fontsize=8)

    observation = wiring.inspect(page)
    (route,) = observation.routes

    assert route.code == "H01"
    assert route.evidence["geometry"]["contention"] == []
    assert any(
        relation["kind"] == "crossing_no_junction"
        for relation in route.evidence["geometry"]["wire_topology"]["relations"]
    )
    assert any(item.details.get("geometry", {}).get("passages") for item in observation.unresolved)


def test_pdf_overlapping_panels_remain_unresolved_with_candidate_evidence():
    document = pymupdf.open()
    page = document.new_page(width=100, height=80)
    page.draw_rect((20.0, 20.0, 60.0, 60.0), color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_rect((40.0, 20.0, 80.0, 60.0), color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_line((5.0, 40.0), (95.0, 40.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.insert_text((5.0, 32.0), "O01(2)", fontsize=6)

    observation = wiring.inspect(page)

    assert observation.routes == []
    unresolved = next(item for item in observation.unresolved if item.reason == "overlapping_panels")
    assert len(unresolved.details["geometry"]["passages"]) == 2
    assert unresolved.details["wire_topology"]["relations"] == []


def test_pdf_branch_reports_every_branch_as_a_candidate_interpretation():
    document = pymupdf.open()
    page = document.new_page(width=100, height=100)
    for bounds in ((20.0, 35.0, 40.0, 45.0), (50.0, 35.0, 70.0, 45.0), (20.0, 60.0, 40.0, 80.0)):
        page.draw_rect(bounds, color=(0.3, 0.3, 0.3), width=0.5)
    for start, end in (
        ((5.0, 40.0), (30.0, 40.0)),
        ((30.0, 40.0), (80.0, 40.0)),
        ((30.0, 40.0), (30.0, 70.0)),
    ):
        page.draw_line(start, end, color=(0.8, 0.1, 0.1), width=1.0)
    page.insert_text((5.0, 32.0), "B01", fontsize=6)

    observation = wiring.inspect(page)

    assert observation.routes == []
    unresolved = next(item for item in observation.unresolved if item.reason == "branch_or_jump")
    geometry = unresolved.details["geometry"]
    assert len(geometry["branches"]) == 3
    assert {item["branch_index"] for item in geometry["interpretations"]} == {0, 1, 2}
    assert any(item["kind"] == "endpoint_junction" for item in unresolved.details["wire_topology"]["relations"])


def test_pdf_shared_wire_endpoint_is_recorded_as_a_junction():
    document = pymupdf.open()
    page = document.new_page(width=240, height=80)
    for x in (30.0, 110.0, 190.0):
        page.draw_rect((x, 50.0, x + 20.0, 60.0), color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_line((20.0, 55.0), (120.0, 55.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.draw_line((120.0, 55.0), (220.0, 55.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.insert_text((22.0, 45.0), "H02(3)", fontsize=8)

    (route,) = wiring.observe(page)
    assert len(route.seqnos) == 2
    assert len(route.evidence["geometry"]["wire_topology"]["joined_sequences"]) == 2


def _bar(page, cx, cy, horizontal, radius):
    half_length, half_width = 1.05 * radius, 0.12 * radius
    if horizontal:
        x0, y0, x1, y1 = cx - half_length, cy - half_width, cx + half_length, cy + half_width
    else:
        x0, y0, x1, y1 = cx - half_width, cy - half_length, cx + half_width, cy + half_length
    page.draw_polyline([(x0, y0), (x0, y1), (x1, y0)], fill=(0, 0, 0), color=None, closePath=True)
    page.draw_polyline([(x0, y1), (x1, y0), (x1, y1)], fill=(0, 0, 0), color=None, closePath=True)


def _polarity_symbol(page, cx, cy, radius, kind):
    page.draw_circle((cx, cy), radius, color=(0, 0, 0), width=0.2, fill=None)
    _bar(page, cx, cy, True, radius)
    if kind == "+":
        _bar(page, cx, cy, False, radius)


def _polarity_pdf(*, text_conflict=False):
    document = pymupdf.open()
    page = document.new_page(width=300, height=90)
    for x in (70.0, 190.0):
        page.draw_rect((x, 40.0, x + 24.0, 60.0), color=(0.35, 0.35, 0.35), width=0.5)
    _polarity_symbol(page, 30.0, 50.0, 6.0, "-")
    _polarity_symbol(page, 270.0, 50.0, 6.0, "+")
    page.draw_line((30.0, 50.0), (270.0, 50.0), color=(0.1, 0.1, 0.1), width=0.8)
    page.insert_text((115.0, 44.0), "P01-01(2)", fontsize=6)
    if text_conflict:
        page.insert_text((20.0, 58.0), "+", fontsize=8)
        page.insert_text((263.0, 58.0), "-", fontsize=8)
    return document


def test_pdf_polarity_keeps_source_evidence_and_refuses_conflicting_sources():
    with _polarity_pdf(text_conflict=False) as document:
        route = next(route for route in wiring.observe(document[0]) if route.code == "P01-01")
    assert route.directed is True
    assert route.evidence["polarity"]["status"] == "supported"
    assert route.evidence["polarity"]["sources"]["vector_terminals"]["direction"] == "reverse"

    with _polarity_pdf(text_conflict=True) as document:
        route = next(route for route in wiring.observe(document[0]) if route.code == "P01-01")
    assert route.directed is False
    assert route.evidence["polarity"]["status"] == "conflict"
    assert route.evidence["polarity"]["sources"]["text_signs"]["direction"] == "forward"
    assert route.evidence["polarity"]["sources"]["vector_terminals"]["direction"] == "reverse"


def test_ambiguous_text_sign_prevents_a_supported_polarity_direction():
    record = {
        "words": [
            {"text": "+", "bbox_pt": [-0.05, 0.95, 0.05, 1.05]},
            {"text": "-", "bbox_pt": [4.95, 0.95, 5.05, 1.05]},
            {"text": "+", "bbox_pt": [6.35, 0.95, 6.45, 1.05]},
        ]
    }
    wires = [
        wiring._Wire([(0.0, 1.0), (5.0, 1.0)], [1], ("wire",)),
        wiring._Wire([(7.8, 1.0), (10.0, 1.0)], [2], ("wire",)),
    ]

    details = wiring._text_direction_details(record, wires)
    polarity = wiring._polarity_evidence(details[0], None)

    assert details[0]["status"] == "conflict"
    assert details[0]["ambiguous"]
    assert polarity == {"status": "conflict", "direction": None, "sources": {"text_signs": details[0]}}


def test_cad_ambiguous_terminal_sign_prevents_a_supported_direction():
    proposals = [
        cad_wiring._Proposal([(0.0, 1.0), (5.0, 1.0)], [], [], "0"),
        cad_wiring._Proposal([(7.8, 1.0), (10.0, 1.0)], [], [], "0"),
    ]
    primitives = [
        {
            "entity_type": "TEXT",
            "text": text,
            "points": [point],
            "handle": handle,
            "occurrence_id": handle,
            "height": 0.1,
        }
        for text, point, handle in (
            ("+", (0.0, 1.0), "plus-start"),
            ("-", (5.0, 1.0), "minus-end"),
            ("+", (6.4, 1.0), "ambiguous-plus"),
        )
    ]

    cad_wiring._polarity(proposals, primitives, tolerance=0.01)

    assert proposals[0].polarity["status"] == "conflict"
    assert proposals[0].polarity["ambiguous"]
    assert proposals[0].directed is False


def test_cad_route_exposes_fold_evidence_and_crossing_without_junction(tmp_path: Path):
    def build(document):
        model = document.modelspace()
        for row, y in enumerate((0.0, 9.0)):
            for index, x in enumerate((0.0, 5.0, 10.0, 15.0)):
                model.add_lwpolyline(
                    [(x, y), (x + 4.0, y), (x + 4.0, y + 8.0), (x, y + 8.0)],
                    close=True,
                    dxfattribs={"layer": "PV"},
                )
        model.add_lwpolyline(
            [(-1.0, 4.0), (16.5, 4.0), (16.5, 13.0), (-1.0, 13.0)],
            dxfattribs={"layer": "WIRE", "color": 1},
        )
        model.add_line((8.0, -1.0), (8.0, 18.0), dxfattribs={"layer": "WIRE", "color": 2})
        model.add_text("INV7-01", dxfattribs={"insert": (4.0, 4.45), "height": 0.5})

    document = ezdxf.new("R2010")
    build(document)
    path = tmp_path / "p5_geometry.dxf"
    document.saveas(path)
    observation = cad_wiring.observe_wiring(cad.load_scene(path, "Model"))

    route = next(route for route in observation.routes if route.code == "INV7-01")
    interpretations = {item["id"]: item for item in route.evidence["geometry"]["interpretations"]}
    assert len(interpretations["through_passage"]["panels"]) == 6
    assert len(interpretations["interior_passage"]["panels"]) == 8
    assert any(
        item["kind"] == "crossing_no_junction" for item in route.evidence["geometry"]["wire_topology"]["relations"]
    )


def test_hint_rebuild_attaches_worker_geometry_and_polarity_evidence():
    from test_p3_hints import default_hints, fixture_doc, synthetic_pdf

    data, details = synthetic_pdf(polarity="normal")
    parsed = parse_facts(json.dumps(fixture_doc(DrawingInventory.from_bytes(data), details)))
    objects = {row["id"]: row for row in parsed["objects"]}
    evidence = {row["id"]: row for row in parsed["evidence"]}
    record = details["record"]

    route = fact_hints._series_route(
        record,
        1,
        "U1",
        "INV3-07",
        default_hints(details),
        wiring.contour_roles(record),
        objects,
        evidence,
    )

    assert route.evidence["geometry"]["passages"]
    assert route.evidence["polarity"]["sources"]


def test_segmented_route_retains_both_extremes_and_each_fragment_explanation():
    route = _route(_fold_path(), _fold_panels())
    parts = [(f"U{i}", route, [f"{i}-{j}" for j in range(8)]) for i in range(12)]
    result = wiring_geometry.verify_series_geometry(parts, [mid for _, _, ids in parts for mid in ids])
    assert result.membership == "insufficient"
    assert [len(i["panel_ids"]) for i in result.interpretations] == [72, 96]
    assert all(len(p["analysis"]["interpretations"]) == 2 for p in result.evidence["parts"])


def test_grouped_lines_retain_distinct_contact_types_after_repeat_hits():
    horizontal = [(0, 0), (10, 0)]
    repeated = [[(5, 0), (12, 0)], [(10, 0), (10, 4)], [(3, 0), (3, 5)]] * 3
    paths = [horizontal, *repeated, [(7, -2), (7, 2)]]
    found = wiring_geometry.wire_relations(paths, groups=["bus", *(["branch"] * (len(paths) - 1))])
    contacts = {item["kind"]: item["point"] for item in found if item["left"] == "bus"}
    assert contacts == dict(overlapping_wire=[7.5, 0], endpoint_junction=[10, 0],
                            endpoint_on_interior=[3, 0], crossing_no_junction=[7, 0])
