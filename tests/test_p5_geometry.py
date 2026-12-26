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


def test_centered_corner_turn_in_complete_route_is_confirmed_membership():
    panels = [(0.0, 0.0, 20.0, 20.0), (22.0, 0.0, 42.0, 20.0)]
    evidence = wiring_geometry.analyze_route(
        [(-2.0, 10.0), (32.0, 10.0), (32.0, 22.0)],
        panels,
    )

    assert evidence["ambiguous"] is False
    assert [item["kind"] for item in evidence["passages"]] == ["through", "center_turn"]
    interpretations = {item["id"]: item for item in evidence["interpretations"]}
    assert interpretations["through_passage"]["panels"] == [list(panel) for panel in panels]


def test_centered_endpoint_needs_a_multi_module_route_to_become_terminal():
    panels = [(0.0, 0.0, 10.0, 10.0), (12.0, 0.0, 22.0, 10.0)]
    evidence = wiring_geometry.analyze_route([(5.08, 5.0), (25.0, 5.0)], panels)

    assert evidence["ambiguous"] is False
    assert [item["kind"] for item in evidence["passages"]] == ["terminal_passage", "through"]

    single = wiring_geometry.analyze_route([(5.08, 5.0), (11.0, 5.0)], panels[:1])
    assert single["ambiguous"] is True
    assert single["passages"][0]["kind"] == "partial_endpoint"


def test_same_edge_center_turn_is_distinguished_from_off_center_turn_out():
    panel = (20.0, 20.0, 60.0, 60.0)
    centered = wiring_geometry.analyze_route(
        [(10.0, 40.0), (40.0, 40.0), (10.0, 50.0)],
        [panel],
    )
    off_center = wiring_geometry.analyze_route(
        [(10.0, 30.0), (50.0, 30.0), (10.0, 50.0)],
        [panel],
    )

    assert centered["passages"][0]["kind"] == "center_turn"
    assert centered["ambiguous"] is False
    assert off_center["passages"][0]["kind"] == "turn_out"
    assert off_center["ambiguous"] is True


def test_native_wire_with_short_endpoints_needs_both_interiors_and_original_count():
    panels = [(0.0, 0.0, 10.0, 10.0), (12.0, 0.0, 22.0, 10.0), (24.0, 0.0, 34.0, 10.0)]
    route = cad_wiring.CadWiringRoute(
        "N1-01", (0, 0, 34, 10), panels, False, polyline=[(8.5, 5), (25.5, 5)],
        evidence=dict(panel_outlines=[[(x,y), (a,y), (a,b), (x,b)] for x,y,a,b in panels],
                      wire=dict(handles=["W"]), label=dict(code="N1-01", count=3, handle="L")),
    )
    data = [("L1", route, ["A", "B", "C"])]
    verdict = wiring_geometry.verify_series_geometry(data, ["B", "A", "C"])
    assert verdict.membership == "supported"
    assert verdict.interpretations[0]["ordered_panel_ids"] is None
    assert wiring_geometry.verify_series_geometry(data, ["A", "C"]).membership == "contradicted"
    for count in (None, 2):
        route.evidence["label"]["count"] = count
        assert wiring_geometry.verify_series_geometry(data, ["A", "B", "C"]).membership == "insufficient"
    route.evidence["label"]["count"] = 3
    route.evidence["geometry"] = {"contention": ["C"]}
    assert wiring_geometry.verify_series_geometry(data, ["A", "B", "C"]).reason == "panel_contention"
    route.evidence["geometry"] = {}
    original_label = route.evidence.pop("label")
    inferred = dict(code=route.code, count=3, cell="M", peers=["N1-02", "N1-03"])
    route.evidence["inferred_label"] = inferred
    assert wiring_geometry.verify_series_geometry(data, ["A", "B", "C"]).membership == "supported"
    for change in (dict(cell=""), dict(count=2), dict(code="N1-05"), dict(peers=["A", "A"])):
        route.evidence["inferred_label"] = dict(inferred, **change)
        assert wiring_geometry.verify_series_geometry(data, ["A", "B", "C"]).membership == "insufficient"
    route.evidence["inferred_label"] = inferred
    route.polyline[0] = (-2, 5)
    assert wiring_geometry.verify_series_geometry(data, ["A", "B", "C"]).membership == "insufficient"
    route.evidence["label"] = original_label
    assert wiring_geometry.verify_series_geometry(data, ["A", "B", "C"]).membership == "insufficient"


def test_duplicate_contours_cannot_discard_a_competing_module_identity():
    first, second = (0, 0, 10, 10), (12, 0, 22, 10)
    route = _route([(-1, 5), (23, 5)], [first, second, first])
    for ids in (["a", "b", "c"], ["a", "b", None]):
        verdict = wiring_geometry.verify_series_geometry([("U", route, ids)], ["a", "b"])
        assert verdict.reason == "module_outline_unresolved"
    data = [("U", route, ["a", "b", "a"])]
    assert wiring_geometry.verify_series_geometry(data, ["a", "b"]).membership == "supported"


def test_repeated_passage_keeps_unique_members_without_claiming_order():
    panels = [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)]
    route = _route(
        [(-2.0, 5.0), (12.0, 5.0), (12.0, 12.0), (5.0, 12.0),
         (5.0, -2.0), (12.0, -2.0), (32.0, 5.0)],
        panels,
        directed=True,
    )

    verdict = wiring_geometry.verify_series_geometry(
        [("U1", route, ["m1", "m2"])],
        ["m1", "m2"],
        ["m1", "m2"],
    )

    assert verdict.membership == "supported"
    assert (verdict.order, verdict.reason) == ("insufficient", "order_ambiguous")
    passages = verdict.evidence["parts"][0]["analysis"]["passages"]
    repeated = [item for item in passages if item["panel_index"] == 0]
    assert len(repeated) == 2
    assert all(item["kind"] == "through" and item["reentered"] for item in repeated)
    assert verdict.interpretations[0]["ordered_panel_ids"] is None


def test_geometry_evidence_keeps_label_text_and_corroborating_view():
    panels = [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)]
    route = _route([(-2.0, 5.0), (32.0, 5.0)], panels, code="S1")
    route.evidence = {"label_text": "S1-01-MTTP1-2"}
    corroborating = wiring.UnresolvedRoute(
        reason="ambiguous_label",
        bbox=(-2.0, 0.0, 32.0, 10.0),
        panels=panels,
        seqnos=[1],
        code="S1",
        polylines=[[(-2.0, 5.0), (32.0, 5.0)]],
        details={"label_candidates": [{"text": "S1-01-MTTP1-2"}]},
    )

    verdict = wiring_geometry.verify_series_geometry(
        [("U1", route, ["m1", "m2"])],
        ["m1", "m2"],
        corroborating=[("U3", corroborating, ["m1", "m2"])],
    )

    assert verdict.membership == "supported"
    assert verdict.evidence["parts"][0]["label_texts"] == ["S1-01-MTTP1-2"]
    assert verdict.evidence["corroborating"][0]["label_texts"] == ["S1-01-MTTP1-2"]
    assert verdict.evidence["corroborating"][0]["panels"] == panels
    assert verdict.evidence["corroborating"][0]["polyline"] == [[-2.0, 5.0], [32.0, 5.0]]


def test_unresolved_route_keeps_original_label_text_candidate():
    wire = wiring._Wire([(0.0, 5.0), (10.0, 5.0)], [1], ("wire",))
    label = wiring._Label(
        code="S1",
        text="S1-01-MTTP1-2",
        bbox=(0.0, 0.0, 10.0, 5.0),
        seqnos=(1,),
        count=2,
    )

    route = wiring._unresolved("repeated_panel", wire, [(0.0, 0.0, 10.0, 10.0)], [label], code="S1")

    assert route.details["label_candidates"] == [{
        "code": "S1",
        "text": "S1-01-MTTP1-2",
        "bbox": [0.0, 0.0, 10.0, 5.0],
        "seqnos": [1],
    }]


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


def test_rotated_rectangles_use_local_frame_for_membership():
    outlines = [
        [(0.0, 0.0), (10.0, 1.0), (9.0, 11.0), (-1.0, 10.0)],
        [(12.0, 0.0), (22.0, 1.0), (21.0, 11.0), (11.0, 10.0)],
    ]
    panels = [
        (min(x for x, _ in outline), min(y for _, y in outline),
         max(x for x, _ in outline), max(y for _, y in outline))
        for outline in outlines
    ]
    route = _route([(4.5, 5.5), (16.5, 5.5)], panels, code="P1")
    route.evidence["panel_outlines"] = outlines

    verdict = wiring_geometry.verify_series_geometry(
        [("U1", route, ["m1", "m2"])],
        ["m1", "m2"],
    )

    assert verdict.membership == "supported"
    assert len(verdict.interpretations) == 1
    assert verdict.interpretations[0]["panel_ids"] == ["m1", "m2"]


def test_counted_array_proof_supports_complete_fold_and_rejects_incomplete_or_bent_gaps():
    panels = _fold_panels()
    path = [(8.0, 8.0), (55.5, 8.0), (55.5, 26.0), (8.0, 26.0)]
    analysis = wiring_geometry.analyze_route(path, panels)
    proof = wiring_geometry.counted_array_proof(analysis, panels, panels, path)

    assert proof is not None
    assert proof["count"] == 8
    assert proof["traversal"] == list(range(8))
    route = _route(path, panels)
    route.evidence["counted_array"] = proof
    ids = [f"m{index}" for index in range(len(panels))]
    verdict = wiring_geometry.verify_series_geometry([("U1", route, ids)], ids)
    assert verdict.membership == "supported"
    assert len(verdict.interpretations) == 1

    assert wiring_geometry.counted_array_proof(analysis, panels, panels[:-1], path) is None
    assert wiring_geometry.counted_array_proof(analysis, [*panels[:-1], panels[0]], panels, path) is None
    assert wiring_geometry.counted_array_proof(analysis, [*panels, panels[0]], panels, path) is None

    spaced_top = [(x, 0.0, x + 16.0, 16.0) for x in (0.0, 24.0, 48.0, 72.0)]
    spaced_bottom = [(x, 36.0, x + 16.0, 52.0) for x in (0.0, 24.0, 48.0, 72.0)]
    spaced = [*spaced_top, *reversed(spaced_bottom)]
    bent_path = [(8.0, 8.0), (16.0, 8.0), (20.0, 6.0), (24.0, 8.0), (79.5, 8.0),
                 (79.5, 44.0), (8.0, 44.0)]
    bent_analysis = wiring_geometry.analyze_route(bent_path, spaced)
    assert wiring_geometry.counted_array_proof(bent_analysis, spaced, spaced, bent_path) is None

    extra = (24.0, 18.0, 40.0, 34.0)
    assert wiring_geometry.counted_array_proof(
        wiring_geometry.analyze_route([(8.0, 8.0), (79.5, 8.0), (79.5, 44.0), (8.0, 44.0)], spaced),
        spaced,
        [*spaced, extra],
        [(8.0, 8.0), (79.5, 8.0), (79.5, 44.0), (8.0, 44.0)],
    ) is None

    competitor = _route(path, panels, code="N13-2")
    contested = wiring_geometry.verify_series_geometry(
        [("U1", route, ids)], ids, competitors=[("U1", competitor, ids)]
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


def test_pdf_embedded_repeated_annotation_is_not_a_panel():
    document = pymupdf.open()
    page = document.new_page(width=160, height=90)
    for bounds in (
        (20.0, 20.0, 60.0, 60.0),
        (80.0, 20.0, 120.0, 60.0),
        (35.0, 35.0, 45.0, 45.0),
        (95.0, 35.0, 105.0, 45.0),
    ):
        page.draw_rect(bounds, color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_line((10.0, 40.0), (130.0, 40.0), color=(0.8, 0.1, 0.1), width=1.0)
    page.insert_text((10.0, 15.0), "A01(2)", fontsize=8)

    observation = wiring.inspect(page)

    route, = observation.routes
    assert route.code == "A01"
    assert route.panels == [(20.0, 20.0, 60.0, 60.0), (80.0, 20.0, 120.0, 60.0)]
    assert observation.unresolved == []


def test_nested_inverter_symbol_does_not_connect_underlying_panels():
    with pymupdf.open() as document:
        page = document.new_page(width=160, height=90)
        for bounds in ((20, 20, 60, 80), (61, 20, 101, 80),
                       (40, 30, 80, 50), (45, 40, 55, 50), (65, 40, 75, 50)):
            page.draw_rect(bounds)
        page.draw_polyline([(40, 50), (50, 30), (60, 50), (70, 30), (80, 50)])
        page.insert_text((82, 42), "N06", fontsize=10)
        observation = wiring.inspect(page)
        assert not observation.routes
        assert any(item.reason == "overlapping_panels" for item in observation.unresolved)


def test_identified_only_keeps_multi_label_route_with_unique_fold_label():
    from pv_topology.extract.sources import pdf_page

    document = pymupdf.open()
    page = document.new_page(width=120, height=70)
    for bounds in ((20.0, 20.0, 40.0, 40.0), (60.0, 20.0, 80.0, 40.0)):
        page.draw_rect(bounds, color=(0.3, 0.3, 0.3), width=0.5)
    page.draw_polyline(
        [(10.0, 30.0), (90.0, 30.0), (90.0, 10.0), (20.0, 10.0), (20.0, 25.0)],
        color=(0.8, 0.1, 0.1), width=1.0,
    )
    page.insert_text((2.0, 25.0), "A-01(2)", fontsize=6)
    page.insert_text((40.0, 15.0), "B-01(2)", fontsize=6)

    observation = wiring.inspect_record(pdf_page(page, True), 1, identified_only=True)

    assert observation.routes == []
    route, = observation.unresolved
    assert route.code is None
    assert len(route.panels) == 2
    candidates = {item["code"]: item for item in route.details["label_candidates"]}
    assert {"fold_enclosure", "centered_axis_span"} <= set(candidates["B-01"]["evidence"])
    assert not {"fold_enclosure", "centered_axis_span"} <= set(candidates["A-01"]["evidence"])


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


def test_focused_relations_retain_first_contact_with_unlabelled_wires_on_either_side():
    lines = [
        [(1, 5), (1, 9)], [(2, 5), (2, 9)], [(0, 5), (10, 5)],
        [(4, 2), (4, 8)], [(6, 5.25), (6, 9)], [(10, 8), (12, 8)], [(11, 7), (11, 9)],
    ]
    groups = ["lead", "lead", "array", "cross", "tap", "spare", "spare"]
    complete = wiring_geometry.wire_relations(lines, groups=groups, tolerance=.25)
    assert any(r["left"] == r["right"] == "spare" for r in complete)
    for focus in ({"array"}, {"tap", "lead"}, set(), {"spare"}):
        expected = [r for r in complete if r["left"] in focus or r["right"] in focus]
        assert wiring_geometry.wire_relations(lines, groups=groups, tolerance=.25, focus=focus) == expected


def test_perspective_frame_only_corrects_small_corner_distortion():
    from shapely import Polygon, STRtree

    panels = STRtree([
        Polygon([(0, 0), (10, 0), (10.6, 22), (0.7, 21.9)]),
        Polygon([(14, 0), (24, 0), (22, 20), (16, 20)]),
    ])
    passages = wiring_geometry.analyze_route([(-1, 10), (25, 10)], panels)["passages"]
    assert len(passages) == 2
    assert (passages[0]["entry_side"], passages[0]["exit_side"]) == ("left", "right")
    assert passages[0]["kind"] != "nonrectangular"
    assert passages[1]["kind"] == "nonrectangular"
