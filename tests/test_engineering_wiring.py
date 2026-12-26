from math import cos, dist, radians, sin

import pymupdf
import pytest

from pv_topology.engineering import wiring
from pv_topology.extract.sources import pdf_page


PANEL_STYLE = dict(width=0.8, color=(0.11, 0.26, 0.48), fill=(0.92, 0.95, 0.99))
WIRE_COLOR = (0.7, 0.1, 0.1)


def add_panel(page, x, y, width=52, height=36, *, filled=True):
    style = PANEL_STYLE if filled else dict(width=0.8, color=(0.11, 0.26, 0.48))
    page.draw_rect((x - width / 2, y - height / 2, x + width / 2, y + height / 2), **style)


def filled_strip(start, end, width=2.0):
    length = dist(start, end)
    dx = (start[1] - end[1]) / (2 * length) * width
    dy = (end[0] - start[0]) / (2 * length) * width
    a = (start[0] + dx, start[1] + dy)
    b = (start[0] - dx, start[1] - dy)
    c = (end[0] + dx, end[1] + dy)
    d = (end[0] - dx, end[1] - dy)
    return [[a, b, c], [b, d, c]]


def add_filled_wire(page, points, *, width=2.0, color=WIRE_COLOR):
    for start, end in zip(points, points[1:]):
        for triangle in filled_strip(start, end, width):
            page.draw_polyline(triangle, fill=color, color=None, closePath=True)


def sample_page():
    doc = pymupdf.open()
    page = doc.new_page(width=440, height=380)
    page.insert_text((20, 26), "ROOF A  /  DC WIRING   -   string order: + to -", fontsize=12)
    expected = {}
    for code, y, reverse in (("INV3-07", 82, False), ("INV3-08", 244, True)):
        xs = [132, 208, 284]
        if reverse:
            xs.reverse()
        centers = [(x, y) for x in xs] + [(x, y + 62) for x in reversed(xs)]
        for x, center_y in centers:
            add_panel(page, x, center_y)
        left, right = (340, 76) if reverse else (76, 340)
        page.draw_polyline([(left, y), (right, y), (right, y + 62), (left, y + 62)], color=WIRE_COLOR, width=1.5)
        anchor = 346 if reverse else 60
        page.insert_text((anchor, y + 4), "+", fontsize=14)
        page.insert_text((anchor, y + 66), "-", fontsize=14)
        page.insert_text((340 if reverse else 14, y - 13), f"{code}(6)", fontsize=10)
        expected[code] = centers
    return doc, page, expected


def test_sample_page_exactly_recovers_both_six_panel_routes_and_directions():
    doc, page, expected = sample_page()
    observation = wiring.inspect(page)

    assert observation.unresolved == []
    assert [route.code for route in observation.routes] == ["INV3-07", "INV3-08"]
    for route in observation.routes:
        assert route.directed is True
        assert len(route.seqnos) == 1
        assert len(route.panels) == 6
        assert [((panel[0] + panel[2]) / 2, (panel[1] + panel[3]) / 2) for panel in route.panels] == expected[route.code]
        assert route.bbox[0] <= route.label_bbox[0] and route.bbox[2] >= route.label_bbox[2]
        assert route.bbox[0] <= min(x for x, _ in route.polyline)
        assert route.bbox[2] >= max(x for x, _ in route.polyline)
        assert route.bbox[1] <= min(y for _, y in route.polyline)
        assert route.bbox[3] >= max(y for _, y in route.polyline)
        assert len(route.edges) == 5


def test_minimal_straight_line_through_two_plain_panels_is_undirected():
    doc = pymupdf.open()
    page = doc.new_page(width=140, height=90)
    for x in (32, 60):
        page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_line((25, 45), (84, 45), color=(0, 0.5, 0), width=0.65)
    page.insert_text((34, 41), "Q1-01(2)", fontsize=8)

    route, = wiring.observe(page)

    assert route.code == "Q1-01"
    assert route.directed is False
    assert route.evidence["label_text"] == "Q1-01(2)"
    assert route.panels == [(32.0, 40.0, 52.0, 50.0), (60.0, 40.0, 80.0, 50.0)]
    assert route.seqnos == [2]


def test_filled_panels_and_filled_ribbon_are_observed_with_all_wire_seqnos():
    doc = pymupdf.open()
    page = doc.new_page(width=140, height=90)
    for x in (32, 84):
        page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4, fill=(0.9, 0.9, 0.9))
    add_filled_wire(page, [(25, 45), (55, 45), (76, 45), (110, 45)])
    page.insert_text((30, 35), "S07(2)", fontsize=8)

    route, = wiring.observe(page)

    assert route.code == "S07"
    assert route.directed is False
    assert [((box[0] + box[2]) / 2) for box in route.panels] == [42.0, 94.0]
    assert len(route.seqnos) == 6


def test_centered_caption_prefers_u_route_over_adjacent_straight_line():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=150)
    for y in (35, 100):
        for x in (60, 140):
            add_panel(page, x, y, width=64, height=28)
    add_filled_wire(page, [(20, 35), (180, 35), (180, 100), (20, 100)])
    page.draw_line((20, 23), (180, 23), color=WIRE_COLOR, width=1.2)
    page.insert_text((80, 38), "N05-6(4)", fontsize=10)

    observation = wiring.inspect(page)

    assert [route.code for route in observation.routes] == ["N05-6"]
    assert len(observation.routes[0].panels) == 4
    assert observation.unresolved == []


def test_filled_text_glyph_is_not_a_connector_marker():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=100)
    glyph = [(10, 10)] + [(10 + 5 * i, 10 + (3 if i % 2 else 0)) for i in range(1, 12)] + [(10, 10)]
    page.draw_polyline(glyph, fill=(0, 0, 0), color=None, closePath=True)
    page.draw_rect((60, 10, 68, 18), fill=(0, 0, 0), color=None)

    markers = wiring._connector_markers(pdf_page(page, True), excluded=set(), maximum_side=20)

    assert [bbox for _, bbox in markers] == [(60.0, 10.0, 68.0, 18.0)]


def test_arrowhead_attached_to_straight_stroke_is_not_a_connector_marker():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=100)
    page.draw_line((20, 30), (70, 30), color=(0, 0, 0), width=1)
    page.draw_polyline([(70, 30), (60, 27), (60, 33), (70, 30)], fill=(0, 0, 0), color=None, closePath=True)
    page.draw_rect((120, 20, 128, 28), fill=(0, 0, 0), color=None)

    markers = wiring._connector_markers(pdf_page(page, True), excluded=set(), maximum_side=20)

    assert [bbox for _, bbox in markers] == [(120.0, 20.0, 128.0, 28.0)]


def test_only_arrowheads_touching_an_actual_stroke_endpoint_are_excluded_across_batches():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=100)
    page.draw_line((20, 30), (70, 30), color=(0, 0, 0), width=1)
    for x in [70, 100, 150]:
        page.draw_polyline([(x, 30), (x-10, 27), (x-10, 33), (x, 30)], fill=(0, 0, 0), color=None, closePath=True)
    page.draw_line((30, 30), (150, 30), color=(0, 0, 0), width=1)
    record = pdf_page(page, True)
    first, *others = record["paths"]
    record["paths"] = [first] * 2048 + others
    markers = wiring._connector_markers(record, excluded=set(), maximum_side=20)
    assert [bbox for _, bbox in markers] == [(90.0, 27.0, 100.0, 33.0)]


def test_walkway_rectangles_and_non_component_shapes_are_excluded():
    doc = pymupdf.open()
    page = doc.new_page(width=700, height=400)
    for row in range(4):
        for column in range(4):
            x, y = 100 + column * 50, 80 + row * 32
            page.draw_rect((x, y, x + 40, y + 20), color=(0.2, 0.2, 0.2), width=0.5)
        page.draw_line((80, 90 + row * 32), (330, 90 + row * 32), color=WIRE_COLOR, width=1)
    page.draw_rect((400, 80, 560, 90), color=(0.2, 0.2, 0.2), width=0.5)
    page.draw_line((390, 85), (570, 85), color=WIRE_COLOR, width=1)
    page.draw_rect((500, 150, 502, 152), color=(0.2, 0.2, 0.2), width=0.5)
    page.draw_line((490, 151), (512, 151), color=WIRE_COLOR, width=1)
    page.draw_rect((500, 220, 525, 235), color=(0.2, 0.2, 0.2), width=0.5)

    roles = wiring.contour_roles(pdf_page(page, True))
    by_bbox = {tuple(item["bbox"]): item for item in roles}

    assert sum(item["role"] == "component" for item in roles) == 16
    assert (by_bbox[(400.0, 80.0, 560.0, 90.0)]["role"],
            by_bbox[(400.0, 80.0, 560.0, 90.0)]["reason"]) == ("line_or_fill", "thin_contour")
    assert (by_bbox[(500.0, 150.0, 502.0, 152.0)]["role"],
            by_bbox[(500.0, 150.0, 502.0, 152.0)]["reason"]) == (
                "line_or_fill", "inconsistent_component_size")
    assert (by_bbox[(500.0, 220.0, 525.0, 235.0)]["role"],
            by_bbox[(500.0, 220.0, 525.0, 235.0)]["reason"]) == (
                "line_or_fill", "inconsistent_component_size")


def test_component_legend_is_excluded_from_panel_members():
    doc = pymupdf.open()
    page = doc.new_page(width=220, height=100)
    for x in (20, 80, 140):
        page.draw_rect((x, 40, x + 24, 50), color=(0.4, 0.4, 0.4), width=0.4)
    page.insert_text((0, 49), "图例", fontsize=10, fontname="china-s")
    page.draw_line((15, 45), (175, 45), color=(0, 0.5, 0), width=0.8)
    page.insert_text((78, 34), "S08(2)", fontsize=8)

    route, = wiring.observe(page)

    assert [panel[0] for panel in route.panels] == [80.0, 140.0]


def test_rotated_quadrilateral_panels_keep_true_panel_outlines():
    def rotated(cx, cy, width, height, degrees):
        angle = radians(degrees)
        cosine, sine = cos(angle), sin(angle)
        return [(cx + dx * cosine - dy * sine, cy + dx * sine + dy * cosine)
                for dx, dy in ((-width / 2, -height / 2), (width / 2, -height / 2),
                               (width / 2, height / 2), (-width / 2, height / 2))]

    doc = pymupdf.open()
    page = doc.new_page(width=220, height=120)
    for cx in (60, 130):
        points = rotated(cx, 60, 40, 20, 20)
        page.draw_polyline(points + [points[0]], color=(0.2, 0.2, 0.2), width=0.8, closePath=True)
    page.draw_line((30, 60), (160, 60), color=WIRE_COLOR, width=1.0)
    page.insert_text((50, 50), "Q1-01(2)", fontsize=8)

    route, = wiring.observe(page)

    outlines = route.evidence["panel_outlines"]
    assert len(outlines) == len(route.panels) == 2
    assert all(len(outline) == 4 for outline in outlines)
    assert all(abs(outline[0][1] - outline[1][1]) > 1.0 for outline in outlines)


@pytest.mark.parametrize("rotation", [0, 90, 270])
def test_rotation_returns_page_display_coordinates_in_positive_to_negative_order(rotation):
    doc = pymupdf.open()
    page = doc.new_page(width=120, height=80)
    for x in (30, 70):
        page.draw_rect((x, 35, x + 20, 45), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_line((15, 40), (105, 40), color=(0, 0.5, 0), width=0.8)
    page.insert_text((26, 31), "R01(2)", fontsize=8)
    page.insert_text((8, 44), "+", fontsize=10)
    page.insert_text((108, 44), "-", fontsize=10)
    page.set_rotation(rotation)
    matrix = page.rotation_matrix

    route, = wiring.observe(page)

    expected = [tuple(pymupdf.Rect(bounds) * matrix) for bounds in ((30, 35, 50, 45), (70, 35, 90, 45))]
    assert route.directed is True
    assert route.panels == expected
    assert all(0 <= value <= max(page.rect.width, page.rect.height) for panel in route.panels for value in panel)


def test_wire_grazing_panel_boundary_does_not_claim_membership():
    doc = pymupdf.open()
    page = doc.new_page(width=120, height=80)
    for x in (30, 60):
        page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_line((20, 40), (90, 40), color=(0, 0.5, 0), width=0.8)
    page.insert_text((30, 34), "S09(2)", fontsize=8)

    assert wiring.observe(page) == []


def test_backtracking_through_the_same_panels_is_exposed_as_ambiguous():
    doc = pymupdf.open()
    page = doc.new_page(width=120, height=80)
    for x in (30, 60):
        page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_polyline([(20, 47), (90, 47), (90, 42), (20, 42)], color=(0, 0.5, 0), width=0.8)
    page.insert_text((30, 34), "S10(2)", fontsize=8)

    observation = wiring.inspect(page)

    assert observation.routes == []
    assert any(candidate.reason == "repeated_panel" for candidate in observation.unresolved)


def test_equal_distance_label_has_no_unique_route_but_duplicate_codes_are_preserved():
    doc = pymupdf.open()
    page = doc.new_page(width=140, height=120)
    for y in (25, 95):
        for x in (30, 70):
            page.draw_rect((x, y, x + 20, y + 10), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((20, y + 5), (100, y + 5), color=(0, 0.5, 0), width=0.8)
    page.insert_text((58, 70), "S11(2)", fontsize=14)

    observation = wiring.inspect(page)
    assert observation.routes == []
    assert {candidate.reason for candidate in observation.unresolved} == {"ambiguous_label"}

    doc = pymupdf.open()
    page = doc.new_page(width=140, height=120)
    for y in (25, 95):
        for x in (30, 70):
            page.draw_rect((x, y, x + 20, y + 10), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((20, y + 5), (100, y + 5), color=(0, 0.5, 0), width=0.8)
    page.insert_text((30, 20), "S12(2)", fontsize=8)
    page.insert_text((30, 90), "S12(2)", fontsize=8)
    routes = wiring.observe(page)
    assert [route.code for route in routes] == ["S12", "S12"]


def test_crossing_wires_remain_separate_and_branches_or_jump_gaps_are_candidates():
    doc = pymupdf.open()
    page = doc.new_page(width=160, height=120)
    for x in (25, 105):
        page.draw_rect((x, 52, x + 18, 62), color=(0.4, 0.4, 0.4), width=0.4)
    for y in (20, 82):
        page.draw_rect((62, y, 72, y + 18), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_line((10, 57), (145, 57), color=(0, 0.5, 0), width=0.8)
    page.draw_line((67, 10), (67, 110), color=(0, 0.5, 0), width=0.8)
    page.insert_text((15, 48), "H01(2)", fontsize=8)
    page.insert_text((72, 24), "V01(2)", fontsize=8)

    routes = wiring.observe(page)
    assert [(route.code, len(route.panels)) for route in routes] == [("H01", 2), ("V01", 2)]

    doc2 = pymupdf.open()
    page2 = doc2.new_page(width=140, height=90)
    for x in (32, 84):
        page2.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
    page2.draw_line((25, 45), (57, 45), color=(0, 0.5, 0), width=0.8)
    page2.draw_line((62, 45), (110, 45), color=(0, 0.5, 0), width=0.8)
    page2.insert_text((38, 34), "J01(2)", fontsize=8)
    observation = wiring.inspect(page2)

    assert observation.routes == []
    assert any("jump" in candidate.reason for candidate in observation.unresolved)


def test_incomplete_or_same_sign_polarity_does_not_invent_direction():
    doc = pymupdf.open()
    page = doc.new_page(width=120, height=80)
    for x in (30, 60):
        page.draw_rect((x, 35, x + 20, 45), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_line((15, 40), (105, 40), color=(0, 0.5, 0), width=0.8)
    page.insert_text((28, 31), "S13(2)", fontsize=8)
    page.insert_text((8, 44), "+", fontsize=10)
    page.insert_text((108, 44), "+", fontsize=10)

    route, = wiring.observe(page)
    assert route.directed is False
    assert [panel[0] for panel in route.panels] == [30.0, 60.0]


def test_inspect_record_reuses_one_page_parse_and_rejects_invalid_page_number(monkeypatch):
    doc, page, _ = sample_page()
    record = pdf_page(page, True)

    direct = wiring.inspect(page)
    reused = wiring.inspect_record(record, 1)
    assert reused == direct
    with pytest.raises(ValueError, match="1-based"):
        wiring.inspect_record(record, 0)
    with pytest.raises(ValueError, match="1-based"):
        wiring.inspect_record(record, False)

    def fail(_):
        raise ValueError("broken original label parser")

    monkeypatch.setattr(wiring, "original_labels", fail)
    with pytest.raises(ValueError, match="broken original label parser"):
        wiring.inspect_record(record, 1)


def test_verifier_retains_all_identifiable_panel_paths_including_conflicts():
    with pymupdf.open() as doc:
        page = doc.new_page(width=260, height=250)
        for i, code in enumerate(("S01(2)", "S02(3)", "")):
            y = 45 + i * 85
            for x in (70, 132):
                add_panel(page, x, y)
            page.draw_line((60, y), (140, y), color=WIRE_COLOR, width=0.8)
            if code:
                page.insert_text((70, y - 4), code, fontsize=9)
        record = pdf_page(page, True)
        full = wiring.inspect_record(record, 1)
        identified = wiring.inspect_record(record, 1, identified_only=True)
        assert identified.routes == full.routes and len(full.routes) == 1
        assert identified.unresolved == [u for u in full.unresolved if u.code and u.panels]
        assert [u.code for u in identified.unresolved] == ["S02"]
        assert any(not u.code for u in full.unresolved)


def test_self_intersecting_wire_is_exposed_instead_of_claiming_a_route():
    doc = pymupdf.open()
    page = doc.new_page(width=90, height=80)
    for y in (25, 50):
        page.draw_rect((25, y, 40, y + 15), color=(0.4, 0.4, 0.4), width=0.4)
    page.draw_polyline([(15, 30), (75, 60), (15, 60), (75, 30)], color=(0, 0.5, 0), width=0.8)
    page.insert_text((20, 18), "X01(2)", fontsize=8)

    observation = wiring.inspect(page)

    assert observation.routes == []
    assert any(candidate.reason == "jump_or_self_intersection" for candidate in observation.unresolved)


def test_verifier_skips_pages_without_codes_but_full_inspection_keeps_unlabelled_cables(monkeypatch):
    with pymupdf.open() as doc:
        page = doc.new_page(width=220, height=120)
        for x in (70, 132):
            add_panel(page, x, 60)
        page.draw_line((60, 60), (140, 60), color=WIRE_COLOR, width=0.8)
        record = pdf_page(page, True)
    assert any(item.panels and not item.code for item in wiring.inspect_record(record, 1).unresolved)
    monkeypatch.setattr(wiring, "_partition_contours", lambda _: pytest.fail("no route label"))
    assert wiring.inspect_record(record, 1, identified_only=True) == wiring.WiringObservation([], [])
