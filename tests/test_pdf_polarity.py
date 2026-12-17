"""PDF circled plus/minus polarity, evidence, and preserved route identity."""

import copy
import math

import pymupdf
import pytest

from pv_topology import tools
from pv_topology.extract.pdf import strings as pdf_strings
from pv_topology.extract.pdf.polarity import annotate_polarity
from pv_topology.extract.pdf.strings import build_manifest, prepare_region
from pv_topology.extract.region_extraction import fingerprint, locate_objects
from pv_topology.extract.sources import load_pdf_page, source_info
from pv_topology.topology.compile import compile_manifest, polarity_state


def _bar(page, cx, cy, horizontal, radius, *, triangles=True):
    half_length, half_width = 1.05 * radius, 0.12 * radius
    if horizontal:
        x0, y0, x1, y1 = cx - half_length, cy - half_width, cx + half_length, cy + half_width
    else:
        x0, y0, x1, y1 = cx - half_width, cy - half_length, cx + half_width, cy + half_length
    if triangles:
        page.draw_polyline([(x0, y0), (x0, y1), (x1, y0)], fill=(0, 0, 0), color=None, closePath=True)
        page.draw_polyline([(x0, y1), (x1, y0), (x1, y1)], fill=(0, 0, 0), color=None, closePath=True)
    else:
        page.draw_rect((x0, y0, x1, y1), fill=(0, 0, 0), color=None)


def _oblique_bar(page, cx, cy, radius):
    half_length, half_width = 1.05 * radius, 0.12 * radius
    angle = 0.45 * 3.141592653589793
    cos_angle, sin_angle = math.cos(angle), math.sin(angle)
    corners = []
    for x, y in ((-half_length, -half_width), (half_length, -half_width),
                 (half_length, half_width), (-half_length, half_width)):
        corners.append((cx + x * cos_angle - y * sin_angle, cy + x * sin_angle + y * cos_angle))
    page.draw_polyline(corners, fill=(0, 0, 0), color=None, closePath=True)


def _symbol(page, cx, cy, radius, kind):
    page.draw_circle((cx, cy), radius, color=(0, 0, 0), width=.2, fill=None)
    if kind == "+":
        _bar(page, cx, cy, True, radius)
        _bar(page, cx, cy, False, radius)
    elif kind == "-":
        _bar(page, cx, cy, True, radius)
    elif kind == "vertical":
        _bar(page, cx, cy, False, radius)
    elif kind == "two_horizontal":
        _bar(page, cx, cy - .15 * radius, True, radius)
        _bar(page, cx, cy + .15 * radius, True, radius)
    elif kind == "oblique":
        _oblique_bar(page, cx, cy, radius)
    elif kind == "triangle":
        half_length, half_width = 1.05 * radius, 0.12 * radius
        page.draw_polyline([(cx - half_length, cy - half_width), (cx - half_length, cy + half_width),
                            (cx + half_length, cy - half_width)], fill=(0, 0, 0), color=None, closePath=True)


def _wiring_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=120)
        for y in (30, 80):
            for x in (75, 165):
                page.draw_rect((x, y - 15, x + 30, y + 15), color=(.4, .4, .4), width=.4)
        _symbol(page, 30, 30, 6, "-")
        _symbol(page, 270, 30, 6, "+")
        _symbol(page, 30, 80, 6, "+")
        _symbol(page, 270, 80, 6, "-")
        page.draw_line((30, 30), (270, 30), color=(0, 0, 0), width=.8)
        page.draw_line((30, 80), (270, 80), color=(0, 0, 0), width=.8)
        # Labels sit near opposite ends so reversing a route cannot depend on its first point.
        page.insert_text((50, 22), "Q1-01(2)", fontsize=5)
        page.insert_text((245, 72), "Q1-02(2)", fontsize=5)
        document.save(path)


def _wiring_region():
    return {
        "page": 1, "region_id": "P1-R1", "bounds": [0, 0, 300, 120], "bounds_pt": [0, 0, 300, 120],
        "module": {"stroke": [.4, .4, .4], "size_pt": [30, 30], "size_tolerance_pt": .2},
        "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0, 0]], "width_range": [.75, .85],
                  "min_span": 20, "join_tolerance": .5},
        "label": {"style": "native_text", "id_pattern": r"(?P<id>Q[0-9]+-[0-9]+)(?:\((?P<count>[0-9]+)\))?",
                  "match_distance_pt": 15, "match_margin_pt": 2},
    }


def _points(points):
    return [[round(point[0], 2), round(point[1], 2)] for point in points]


def _routes_by_height(manifest):
    return {round(route["source_polyline_pt"][0][1], 1): route for route in manifest["routes"]}


def _series_edges(manifest):
    edges = set()
    for route in manifest["routes"]:
        ordered = route.get("ordered_module_ids") or []
        edges.update(frozenset(pair) for pair in zip(ordered, ordered[1:]))
    return edges


def test_pdf_polarity_pair_normalizes_routes_and_preserves_labels(tmp_path):
    drawing = tmp_path / "wiring.pdf"
    _wiring_pdf(drawing)
    page = load_pdf_page(drawing, 1, detailed=True)
    source = source_info(drawing)
    region = _wiring_region()
    prepared = prepare_region(page, source, region, 0, [], .25)

    routes = _routes_by_height(prepared)
    assert set(routes) == {30.0, 80.0}
    reversed_route, forward_route = routes[30.0], routes[80.0]
    assert reversed_route["direction_basis"] == forward_route["direction_basis"] == "verified_polarity"
    assert _points(reversed_route["source_polyline_pt"]) == [[270.0, 30.0], [30.0, 30.0]]
    assert _points(forward_route["source_polyline_pt"]) == [[30.0, 80.0], [270.0, 80.0]]
    assert _points(reversed_route["source_polyline_xy"]) == [[270.0, 90.0], [30.0, 90.0]]
    assert _points(forward_route["source_polyline_xy"]) == [[30.0, 40.0], [270.0, 40.0]]

    modules = {module["module_id"]: module["source_ref"]["bbox"][0] for module in prepared["modules"]}
    assert modules[reversed_route["ordered_module_ids"][0]] > modules[reversed_route["ordered_module_ids"][1]]
    assert modules[forward_route["ordered_module_ids"][0]] < modules[forward_route["ordered_module_ids"][1]]
    seqnos = {path["seqno"] for path in page["paths"]}
    for route, source_direction, bar_counts in (
            (reversed_route, "negative_to_positive", [4, 2]),
            (forward_route, "positive_to_negative", [4, 2])):
        evidence = route["direction_evidence"]
        assert evidence["page"] == 1 and evidence["region_id"] == "P1-R1"
        assert evidence["coordinate_frame"] == "pdf_display_pt"
        assert evidence["source_direction"] == source_direction
        assert evidence["ordered_direction"] == "positive_to_negative"
        assert [end["polarity"] for end in evidence["ends"]] == ["+", "-"]
        assert [end["endpoint_pt"] for end in evidence["ends"]] == _points(route["source_polyline_pt"])
        assert all(end["radius_pt"] == pytest.approx(6.0, abs=.02) for end in evidence["ends"])
        assert [len(end["bar_seqnos"]) for end in evidence["ends"]] == bar_counts
        for end in evidence["ends"]:
            assert set(end["circle_seqnos"] + end["bar_seqnos"]) <= seqnos
            assert end["center_pt"] == pytest.approx(end["endpoint_pt"], abs=.02)
        assert "terminal" not in route and "terminal_handles" not in route
        assert "terminal" not in evidence

    manifest = build_manifest({"source": source, "regions": [prepared]}, {})
    locate_objects(manifest, region)
    assert manifest["unresolved"] == []
    by_string = {route["string_id"]: route for route in manifest["routes"]}
    assert by_string["Q1-01"]["ordered_module_ids"] == reversed_route["ordered_module_ids"]
    assert by_string["Q1-02"]["ordered_module_ids"] == forward_route["ordered_module_ids"]


def test_pdf_polarity_preserves_route_ids_labels_and_undirected_edges(tmp_path, monkeypatch):
    drawing = tmp_path / "wiring.pdf"
    _wiring_pdf(drawing)
    page = load_pdf_page(drawing, 1, detailed=True)
    source = source_info(drawing)
    region = _wiring_region()
    with monkeypatch.context() as patch:
        patch.setattr(pdf_strings, "annotate_polarity", lambda *args, **kwargs: None)
        old_prepared = prepare_region(page, source, region, 0, [], .25)
        old_manifest = build_manifest({"source": source, "regions": [old_prepared]}, {})
        locate_objects(old_manifest, region)
    new_prepared = prepare_region(page, source, region, 0, [], .25)
    new_manifest = build_manifest({"source": source, "regions": [new_prepared]}, {})
    locate_objects(new_manifest, region)

    def by_path(manifest):
        return {tuple(route["source_ref"]["seqnos"]): route for route in manifest["routes"]}

    old_routes, new_routes = by_path(old_manifest), by_path(new_manifest)
    assert set(old_routes) == set(new_routes)
    for key, new_route in new_routes.items():
        old_route = old_routes[key]
        assert new_route["route_id"] == old_route["route_id"]
        assert new_route["string_id"] == old_route["string_id"]
        assert set(new_route["ordered_module_ids"]) == set(old_route["ordered_module_ids"])
    assert _series_edges(old_manifest) == _series_edges(new_manifest)
    assert [(label["string_id"], label["source_ref"]["bbox"], label["route_id"])
            for label in old_manifest["labels"]] == [
                (label["string_id"], label["source_ref"]["bbox"], label["route_id"])
                for label in new_manifest["labels"]]
    old_topology, new_topology = compile_manifest(old_manifest), compile_manifest(new_manifest)
    assert sorted({polarity_state(item) for item in old_topology["strings"]}) == ["unknown"]
    assert sorted({polarity_state(item) for item in new_topology["strings"]}) == ["verified"]
    old_strings = {item["string_id"]: item for item in old_topology["strings"]}
    new_strings = {item["string_id"]: item for item in new_topology["strings"]}
    assert set(old_strings) == set(new_strings)
    for string_id, new_string in new_strings.items():
        old_string = old_strings[string_id]
        assert new_string["route_id"] == old_string["route_id"]
        assert set(new_string["member_ids"]) == set(old_string["member_ids"])
        assert set(new_string["ordered_module_ids"]) == set(old_string["ordered_module_ids"])
        assert {frozenset(edge) for edge in new_string["edges"]} == {
            frozenset(edge) for edge in old_string["edges"]}
        assert polarity_state(new_string) == "verified"

    restored = copy.deepcopy(new_manifest)
    for route in restored["routes"]:
        route.pop("route_id", None)
    for label in restored["labels"]:
        label.pop("route_id", None)
    with monkeypatch.context() as patch:
        patch.setattr("pv_topology.extract.sources.load_pdf_page", lambda *args, **kwargs: pytest.fail("re-read PDF"))
        patch.setattr(pymupdf, "open", lambda *args, **kwargs: pytest.fail("re-read PDF"))
        locate_objects(restored, region)
    assert [route["route_id"] for route in restored["routes"]] == [
        route["route_id"] for route in new_manifest["routes"]]

    cad_region = {"source_id": "cad", "unit_id": "P1", "region_id": "P1-R1", "layout": "Model", "bounds": [0, 0, 50, 50]}
    points = [[40.0, 20.0], [10.0, 20.0]]
    ordered = ["M2", "M1"]
    cad_manifest = {
        "source": {}, "inventory": {"modules": []}, "labels": [], "unresolved": [],
        "routes": [{"string_id": "S1", "ordered_module_ids": ordered, "source_polyline_xy": points,
                    "direction_basis": "verified_polarity",
                    "direction_evidence": {"source_direction": "negative_to_positive"}}],
    }
    locate_objects(cad_manifest, cad_region)
    cad_route = cad_manifest["routes"][0]
    expected = f"P1-R1-{fingerprint([cad_route['source_ref'], points, ordered, None])[:16]}"
    reversed_identity = fingerprint([cad_route["source_ref"], list(reversed(points)),
                                     list(reversed(ordered)), None])
    reversed_expected = f"P1-R1-{reversed_identity[:16]}"
    assert cad_route["route_id"] == expected != reversed_expected
    assert cad_route["source_polyline_xy"] == points and cad_route["ordered_module_ids"] == ordered


def test_pdf_polarity_boundaries_keep_unknown_and_ignore_non_target_glyphs(tmp_path):
    drawing = tmp_path / "symbols.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=500)
        _symbol(page, 30, 30, 6, "+")
        _symbol(page, 230, 30, 6, "-")
        _symbol(page, 30, 80, 6, "+")
        _symbol(page, 30, 130, 6, "+")
        _symbol(page, 230, 130, 6, "+")
        _symbol(page, 30, 180, 6, "hollow")
        page.insert_text((27, 182), "+", fontsize=5)
        _symbol(page, 230, 180, 6, "-")
        _symbol(page, 30, 230, 6, "vertical")
        _symbol(page, 230, 230, 6, "-")
        _symbol(page, 30, 280, 6, "two_horizontal")
        _symbol(page, 230, 280, 6, "-")
        _symbol(page, 30, 330, 6, "oblique")
        _symbol(page, 230, 330, 6, "-")
        _symbol(page, 30, 380, 6, "triangle")
        _symbol(page, 230, 380, 6, "-")
        _symbol(page, 30, 430, 6, "+")
        _symbol(page, 130, 430, 6, "-")
        _symbol(page, 230, 430, 6, "-")
        _symbol(page, 30, 470, 6, "+")
        _symbol(page, 150, 470, 6, "-")
        _symbol(page, 270, 470, 6, "+")
        page.draw_rect((223, 23, 237, 37), color=(0, 0, 0), width=.2, fill=None)
        document.save(drawing)
    page = load_pdf_page(drawing, 1, detailed=True)

    def route(seqno, points):
        return {"ordered_module_ids": ["M1", "M2"], "source_ref": {"page": 1, "region_id": "P1-R1", "seqnos": [seqno]},
                "source_polyline_pt": points, "source_polyline_xy": points}

    routes = [
        route(1, [[30, 30], [230, 30]]),
        route(2, [[30, 80], [230, 80]]),
        route(3, [[30, 130], [230, 130]]),
        route(4, [[30, 180], [230, 180]]),
        route(5, [[30, 230], [230, 230]]),
        route(6, [[30, 280], [230, 280]]),
        route(7, [[30, 330], [230, 330]]),
        route(8, [[30, 380], [230, 380]]),
        route(9, [[30, 430], [130, 430], [230, 430]]),
        route(10, [[30, 470], [150, 470]]),
        route(11, [[270, 470], [150, 470]]),
    ]
    annotate_polarity(routes, page["paths"], page=1, region_id="P1-R1", bounds=page["display_bbox_pt"])
    assert routes[0].get("direction_basis") == "verified_polarity"
    assert routes[8].get("direction_basis") == "verified_polarity"
    assert routes[8]["direction_evidence"]["ends"][0]["endpoint_pt"] == [30.0, 430.0]
    assert routes[8]["direction_evidence"]["ends"][1]["endpoint_pt"] == [230.0, 430.0]
    for route_item in (routes[1], routes[2], routes[3], routes[4], routes[5], routes[6], routes[7]):
        assert route_item.get("direction_basis") is None
        assert route_item.get("direction_evidence") is None
        assert route_item["ordered_module_ids"] == ["M1", "M2"]
        assert route_item["source_polyline_pt"] == route_item["source_polyline_xy"]
    # These two routes share the '-' circle at (150, 470): neither may claim polarity.
    for route_item in (routes[9], routes[10]):
        assert route_item.get("direction_basis") is None
        assert route_item.get("direction_evidence") is None


def test_pdf_polarity_keeps_missing_ambiguous_and_adjacent_endpoints_unknown(tmp_path):
    drawing = tmp_path / "ambiguous.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=320)
        _symbol(page, 30, 30, 6, "+")
        _symbol(page, 30, 80, 6, "+")
        _symbol(page, 33, 80, 6, "-")
        _symbol(page, 230, 80, 6, "-")
        _symbol(page, 30, 140, 6, "+")
        _symbol(page, 230, 140, 6, "-")
        _symbol(page, 30, 190, 6, "+")
        _symbol(page, 230, 190, 6, "-")
        _symbol(page, 30, 240, 6, "+")
        document.save(drawing)
    page = load_pdf_page(drawing, 1, detailed=True)

    def route(seqno, points, **extra):
        return {"ordered_module_ids": ["M1", "M2"],
                "source_ref": {"page": 1, "region_id": "P1-R1", "seqnos": [seqno]},
                "source_polyline_pt": points, "source_polyline_xy": points, **extra}

    routes = [
        route(1, [[30, 30], [230, 30]]),
        route(2, [[30, 80], [230, 80]]),
        route(3, [[30, 140], [34, 140], [230, 140]]),
        route(4, [[30, 190], [230, 190]], ambiguous_crossings=[{"module_id": "M1"}]),
        route(5, [[30, 240], [230, 240], [30, 240]]),
    ]
    annotate_polarity(routes, page["paths"], page=1, region_id="P1-R1", bounds=page["display_bbox_pt"])
    for route_item in routes:
        assert route_item.get("direction_basis") is None
        assert route_item.get("direction_evidence") is None
        assert route_item["ordered_module_ids"] == ["M1", "M2"]


def test_pdf_polarity_merges_duplicate_symbol_geometry_and_keeps_all_seqnos(tmp_path):
    drawing = tmp_path / "duplicate.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=100)
        _symbol(page, 30, 50, 6, "-")
        _symbol(page, 30, 50, 6, "-")
        _symbol(page, 270, 50, 6, "+")
        _symbol(page, 270, 50, 6, "+")
        document.save(drawing)
    page = load_pdf_page(drawing, 1, detailed=True)
    route = {"ordered_module_ids": ["M1", "M2"], "source_ref": {"page": 1, "region_id": "P1-R1", "seqnos": [900]},
             "source_polyline_pt": [[33.0, 50.0], [270.0, 50.0]], "source_polyline_xy": [[33.0, 50.0], [270.0, 50.0]]}
    annotate_polarity([route], page["paths"], page=1, region_id="P1-R1", bounds=page["display_bbox_pt"])
    assert route["direction_basis"] == "verified_polarity"
    assert route["ordered_module_ids"] == ["M2", "M1"]
    ends = route["direction_evidence"]["ends"]
    assert [end["polarity"] for end in ends] == ["+", "-"]
    assert len(ends[0]["circle_seqnos"]) == len(ends[1]["circle_seqnos"]) == 2
    assert len(ends[0]["bar_seqnos"]) == 8
    assert len(ends[1]["bar_seqnos"]) == 4


def test_pdf_polarity_publishes_through_normal_extraction(tmp_path):
    drawing = tmp_path / "wiring.pdf"
    _wiring_pdf(drawing)
    store = tools.TaskStore(tmp_path / "workspace")
    task_id = tools.discover(store, drawing)["task_id"]
    tools.view_unit(store, task_id, "P1", scale=1.0)
    tools.classify_units(store, task_id, {
        "P1": {"decision": "extract", "roles": ["wiring"], "reason": "two visible string circuits"}})
    region = _wiring_region()
    result = tools.extract(store, task_id, {
        "parameters": {"wiring_pdf": {key: region[key] for key in ("module", "cable", "label")}},
        "by_role": {"wiring": "wiring_pdf"},
    })
    assert result["topology_summary"]["polarity"] == {"verified": 2, "inferred": 0, "unknown": 0}
    assert result["topology_summary"]["polarity_review"] is None
    manifest = tools.read_artifact(store, task_id, "manifest")
    assert len(manifest["routes"]) == 2
    assert all(route["direction_basis"] == "verified_polarity" for route in manifest["routes"])
    assert all([end["polarity"] for end in route["direction_evidence"]["ends"]] == ["+", "-"]
               for route in manifest["routes"])
    topology = tools.read_artifact(store, task_id, "topology")
    assert {item["route_id"] for item in topology["strings"]} == {
        route["route_id"] for route in manifest["routes"]}
