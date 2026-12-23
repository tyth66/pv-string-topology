"""Original cable observations use source geometry without any draft ownership."""

from itertools import pairwise
from math import cos, radians, sin

import pymupdf
import pytest
from shapely.geometry import LineString

from pv_topology.tools.reverse import _paths, _pdf_shapes


def ribbon(points, width=2, color="0 0 0"):
    # PDF hairline stroke plus fill, with two triangles for each leg.
    commands = [f"q 0 w {color} rg"]
    for (x, y), (u, v) in pairwise(points):
        dx, dy = (0, width / 2) if y == v else (width / 2, 0)
        a, b = f"{x-dx} {y-dy}", f"{x+dx} {y+dy}"
        c, d = f"{u+dx} {v+dy}", f"{u-dx} {v-dy}"
        commands.append(f"{a} m {b} l {c} l {a} l {c} l {d} l {a} l")
    return " ".join(commands + ["B Q"])


def pdf_shapes(commands, rotation=0):
    with pymupdf.open() as doc:
        page = doc.new_page(width=120, height=100)
        page.draw_line((0, 0), (1, 1))
        doc.update_stream(page.get_contents()[0], "\n".join(commands).encode())
        page.set_rotation(rotation)
        return _pdf_shapes(page, page.get_drawings())


def filled_strip(a, b, width=1, color="0 0 0"):
    # Two separate triangle fills, unlike a single stroked ribbon path.
    x, y = a
    u, v = b
    dx, dy = (width / 2, 0) if x == u else (0, width / 2)
    p, q = f"{x-dx} {y-dy}", f"{x+dx} {y+dy}"
    r, s = f"{u+dx} {v+dy}", f"{u-dx} {v-dy}"
    return f"q {color} rg {p} m {q} l {r} l {p} l f {p} m {r} l {s} l {p} l f Q"


@pytest.mark.parametrize("variant", ["join", "branch", "gap", "color", "width", "layer", "dashed", "outside"])
@pytest.mark.parametrize("swap", [False, True])
def test_disconnected_subpaths_can_meet_a_separate_stroke_in_one_module(variant, swap):
    with pymupdf.open() as doc:
        page = doc.new_page(width=120, height=100)
        page.draw_line((0, 0), (1, 1))
        x = 70 if variant == "outside" else 60
        runs = [f"20 20 m {x} 20 l", "20 80 m 60 80 l"]
        first = " ".join(runs[::-1] if swap else runs) + " S"
        turn = f"{60.1 if variant == 'gap' else x} 20 m 60 40 l S"
        commands = ["15 15 10 10 re S 35 15 10 10 re S 55 15 10 10 re S 55 35 10 10 re S",
                    first, {"dashed": "[1 2] 0 d", "color": "1 0 0 RG", "width": "2 w"}.get(variant, ""), turn]
        if variant == "branch":
            commands.append("60 20 m 90 20 l S")
        doc.update_stream(page.get_contents()[0], "\n".join(commands).encode())
        marks = page.get_drawings()
        if variant == "layer":
            marks[-1]["layer"] = "different"
        paths = _paths(*_pdf_shapes(page, marks))
        assert any(len(r["outlines"]) == 4 for r in paths) == (variant == "join")


@pytest.mark.parametrize("rotation", [0, 270])
def test_overlapping_triangle_ink_bridges_quantized_corner_only(rotation):
    first = filled_strip((20, 20), (60, 20))
    turn = filled_strip((60.1, 20.1), (60.1, 60))
    rects, lines = pdf_shapes(["15 15 10 10 re S 55 15 10 10 re S 55 55 10 10 re S", first, turn], rotation)
    path, = _paths(rects, lines)
    assert len(path["outlines"]) == 3
    for others in ([filled_strip((60.1, 20), (90, 20))],
                   [turn, filled_strip((60.1, 20.1), (90, 20.1))],
                   [filled_strip((60.1, 20.1), (60.1, 60), color="1 0 0")],
                   [filled_strip((60.1, 20.1), (60.1, 60), width=2)],
                   [filled_strip((60.4, 20.1), (60.4, 60))]):
        _, lines = pdf_shapes([first, *others], rotation)
        assert len(lines) == 1 + len(others)


@pytest.mark.parametrize("rotation", [0, 90, 270])
def test_ribbon_joins_unique_seam_preserving_turns_and_deduplicates_reverse(rotation):
    first = [(20, 20), (60, 20), (60, 50)]
    second = [(20, 50), (59.6, 50)]
    rects, lines = pdf_shapes([
        "15 15 10 10 re S 55 15 10 10 re S 55 45 10 10 re S 15 45 10 10 re S",
        ribbon(first), ribbon(first[::-1]), ribbon(second),
    ], rotation)
    line, = lines
    assert len(line.coords) == 4
    path, = _paths(rects, lines)
    expected = [list(r) for r in dict.fromkeys(rects)]
    assert path["outlines"] in (expected, expected[::-1])


@pytest.mark.parametrize("others", [
    [ribbon([(60, 20), (60, 50)]), ribbon([(60, 20), (100, 20)])],
    [ribbon([(60, 20), (60, 50), (20, 50), (20, 20)])],
    [ribbon([(60, 20), (60, 50)], color="1 0 0")],
    [ribbon([(60, 20), (60, 50)], width=4)],
    [ribbon([(61.2, 20), (61.2, 50)])],
    [ribbon([(40, 10), (40, 50)])],
])
def test_ribbon_branch_loop_style_change_gap_and_interior_crossing_stay_separate(others):
    _, lines = pdf_shapes([ribbon([(20, 20), (60, 20)]), *others])
    assert len(lines) == 1 + len(others)


def module(x, y):
    return (x - 5, y - 10, x + 5, y + 10)


@pytest.mark.parametrize("order", ["outlier_first", "outlier_last", "interleaved"])
def test_repeated_outline_sizes_win_over_borderline_symbol_regardless_of_draw_order(order):
    cells = [(x, 0, x + w, 20) for x, w in zip((0, 11, 22, 33), (10, 10.1, 10, 10.1))]
    symbol = (0, 30, 10.6, 50)
    other = [(0, 60, 11, 80), (11, 60, 22, 80)]
    boxes = {
        "outlier_first": [symbol, *cells, *other],
        "outlier_last": [*reversed(cells), *other, symbol],
        "interleaved": [*other, cells[2], cells[0], symbol, cells[1], cells[3]],
    }[order]
    lines = [LineString([(5, 10), (38, 10)]), LineString([(5, 70), (16, 70)])]
    paths = _paths(boxes, lines)
    assert sorted(p["outlines"] for p in paths) == [[list(r) for r in row] for row in (cells, other)]


@pytest.mark.parametrize("reverse", [False, True])
def test_clipped_terminals_use_tangent_with_a_measured_neighbor(reverse):
    boxes = [module(x, 0) for x in (0, 10, 20)]
    points = [(3.7, .5, 0), (16.3, .5, 0)]
    line = LineString(points[::-1] if reverse else points)
    path, = _paths(boxes, [line])
    assert path["outlines"] == [list(r) for r in (boxes[::-1] if reverse else boxes)]
    assert path["bbox"] == list(line.bounds)


def test_shallow_terminal_extensions_are_preserved_without_flagging_centered_runs():
    boxes = [module(x, 0) for x in (0, 10, 20)]
    extended, = _paths(boxes, [LineString([(3.7, 0), (16.3, 0)])])
    assert extended["terminal_extensions"] == [list(boxes[0]), list(boxes[2])]
    centered, = _paths(boxes, [LineString([(0, 0), (20, 0)])])
    assert "terminal_extensions" not in centered


@pytest.mark.parametrize("points", [
    [(4.7, 0), (20, 0)],  # grazes the boundary
    [(3.6, 1.6), (10, 0), (20, 0)],  # tangent points away from centre
    [(3.7, 0), (5, 0), (10, 2), (20, 2)],  # neighbour is off-axis
])
def test_weak_tip_does_not_extend_the_route(points):
    boxes = [module(x, 0) for x in (0, 10, 20)]
    path, = _paths(boxes, [LineString(points)])
    assert path["outlines"] == [list(r) for r in boxes[1:]]


def test_short_text_stroke_cannot_supply_its_own_endpoint_evidence():
    assert not _paths([module(0, 0), module(10, 0)], [LineString([(3.7, 0), (10, 0)])])


def test_internal_stroke_inside_nested_borders_does_not_connect_two_modules():
    frames = [(0, 0, 40, 40), (1, .5, 39.5, 39.5)]
    mark = LineString([(30, 33), (30, 9), (10.2, 9), (10.2, 33)])
    assert not _paths(frames, [mark])
    row = [frames[0], (42, 0, 82, 40)]
    path, = _paths(row, [LineString([(20, 20), (62, 20)])])
    assert path["outlines"] == [list(r) for r in row]


def test_crossing_resolved_only_with_unique_centered_evidence():
    left, right = module(0, 0), module(30, 0)
    middle, below, above = module(10, 6), module(10, 30), module(10, -20)
    boxes = [left, middle, right, below, above]
    horizontal = LineString([(0, 0), (30, 0)])
    vertical = LineString([(10, 6), (10, 30)])
    assert _paths(boxes, [horizontal])[0]["outlines"] == [list(left), list(middle), list(right)]
    assert [list(left), list(right)] in [r["outlines"] for r in _paths(boxes, [vertical, horizontal])]
    competing = LineString([(10, 6), (10, -20)])
    paths = _paths(boxes, [horizontal, vertical, competing])
    assert [list(left), list(middle), list(right)] in [r["outlines"] for r in paths]
    assert len(paths) == 3


def test_off_axis_transit_does_not_link_rows_but_centered_branch_remains():
    boxes = [module(x, y) for y in (0, 25) for x in (0, 10, 20)]
    rows = [LineString([(0, y), (20, y)]) for y in (0, 25)]
    assert len(_paths(boxes, rows + [LineString([(13, 0), (13, 25)])])) == 2
    for x in (10, 10.5):
        assert len(_paths(boxes, rows + [LineString([(x, 0), (x, 25)])])) == 3


def test_diagonal_graze_does_not_invalidate_the_entire_run_on_spacing():
    start, end = (-10, -5, 10, 5), (20, 25, 40, 35)
    boxes = [start, end, (-10, 5, 10, 15), (-32, 5, -12, 15)]
    transfer = LineString([(0, 0), (30, 30)])
    assert not _paths(boxes, [transfer])
    paths = _paths(boxes, [transfer, LineString([(0, 10), (-22, 10)])])
    assert [list(start), list(end)] in [p["outlines"] for p in paths]


@pytest.mark.parametrize("case", ["aligned", "reversed", "short", "offset", "branch", "non_terminal"])
def test_diagonal_crossing_an_offset_tip_needs_one_aligned_terminal_run(case):
    start, end = (-10, -5, 10, 5), (20, 25, 40, 35)
    boxes = [start, end, *[(-10, y - 5, 10, y + 5) for y in (10, 20, 30, 40)]]
    transfer = LineString([(0, 0), (30, 30)])
    x = -3 if case == "offset" else -1.5
    run = [(x, 5 if case == "non_terminal" else 10), (x, 20 if case == "short" else 40)]
    wires = [transfer, LineString(run[::-1] if case == "reversed" else run)]
    if case == "branch":
        wires.append(LineString([(1.5, 10), (1.5, 30)]))
    paths = _paths(boxes, wires)
    found = [list(start), list(end)] in [p["outlines"] for p in paths]
    assert found is (case in ("aligned", "reversed"))


@pytest.mark.parametrize("rotate", [False, True])
def test_offset_return_bends_keep_both_disjoint_module_rows(rotate):
    boxes = [module(x, y) for y in (0, 21) for x in (0, 10, 20, 30)]
    points = [(0, 3), (27, 3), (27, 24), (0, 24.03)]
    if rotate:
        boxes = [(y, x, v, u) for x, y, u, v in boxes]
        points = [(y, x) for x, y in points]
    path, = _paths(boxes, [LineString(points)])
    assert path["outlines"] == list(map(list, boxes[:4] + boxes[4:][::-1]))
    assert not _paths(boxes + [tuple(x + .1 for x in boxes[3])], [LineString(points)])


@pytest.mark.parametrize("case", ["tilted", "reverse", "closer", "offset", "branch", "unequal"])
def test_diagonal_near_a_tilted_terminal_uses_only_consistent_centred_pitch(case):
    c, s = cos(radians(2)), sin(radians(2))

    def point(x, y):
        return c * x - s * y, s * x + c * y

    def panel(x, y):
        a, b = point(x, y)
        w, h = 5 * c + 10 * s, 10 * c + 5 * s
        return a - w, b - h, a + w, b + h

    # A 10 x 20 row has pitch 10, but its axis-aligned bounding boxes are wider.
    height = 28 if case == "closer" else 30
    boxes = [panel(50, -height), panel(0, 0), panel(-10, 0), panel(-20, 0), panel(10, 0),
             panel(20, 0), panel(29 if case == "unequal" else 30, 0), panel(40, 0), panel(40, 20)]
    offset = .9 if case == "offset" else 0
    diagonal = [point(50, -height), point(0, 0), point(-20, 0)]
    adjacent = [point(10, offset), point(40, offset), point(40, 19.1)]
    wires = [LineString(points[::-1] if case == "reverse" else points) for points in (diagonal, adjacent)]
    if case == "branch":
        wires.append(LineString([point(10, -1), point(30, -1)]))
    paths = _paths(boxes, wires)
    members = [{tuple(b) for b in p["outlines"]} for p in paths]
    assert set(boxes[4:]) in members
    assert (set(boxes[:4]) in members) is (case in ("tilted", "reverse"))


def test_cross_hatched_symbol_requires_nested_frame_and_cutout():
    commands = ["20 20 20 40 re S", "20 20 20 40 re S"]
    commands += [f"21 {y} m 39 {y + 18} l S" for y in range(21, 32)]
    commands += [f"21 {y} m 39 {y - 18} l S" for y in range(40, 51)]
    commands += ["20.5 20.5 19 39 re S"]
    assert (20, 40, 40, 80) in pdf_shapes(commands)[0]
    commands += ["23 24 14 14 re B"]
    rects, _ = pdf_shapes(commands)
    assert (20, 40, 40, 80) not in rects
    assert (20.5, 40.5, 39.5, 79.5) not in rects


@pytest.mark.parametrize("with_columns", [True, False])
def test_structure_requires_column_supported_beams_and_leaves_electrical_strokes(with_columns):
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=140)
        beam, column, visible, wiring = [doc.add_ocg(s) for s in ("S_BEAM", "COLUMN", "可见线", "PV-WIRE")]
        corners = [(20, 20), (100, 20), (100, 90), (20, 90)]
        for x, y in corners:
            if with_columns:
                page.draw_rect((x-2, y-2, x+2, y+2), oc=column)
        for a, b in pairwise(corners + [corners[0]]):
            page.draw_line(a, b, oc=beam)
        page.draw_line((15, 110), (115, 110), oc=beam)
        page.draw_polyline([(20, 30), (35, 80), (45, 90)], oc=visible)
        page.draw_polyline([(20, 32), (35, 82), (45, 90)], oc=visible)
        page.draw_polyline([(20, 25), (60, 45), (80, 90)], oc=visible)
        page.draw_polyline([(20, 35), (50, 80), (65, 90)], oc=wiring)
        page.draw_polyline([(20, 40), (50, 80), (60, 85)], oc=visible)
        bands = []
        _, lines = _pdf_shapes(page, page.get_drawings(), bands=bands)
        assert sorted(b["kind"] for b in bands) == (["structural_beam"] * 4 + ["structural_brace"] * 2
                                                   if with_columns else [])
        assert any(line.bounds == (15, 110, 115, 110) for line in lines)
        assert any(line.bounds == (20, 25, 80, 90) for line in lines)
        assert any(line.bounds == (20, 35, 65, 90) for line in lines)
        assert any(line.bounds == (20, 40, 60, 85) for line in lines)


def test_leader_needs_marker_and_aligned_glyphs_on_its_own_layer():
    from pv_topology.tools.line_outlines import annotation_leader

    color = (0, 1, 0)
    dot = dict(layer="notes", type="fs", fill=color, rect=pymupdf.Rect(92, 9, 93, 10))
    line = dict(layer="notes", type="s", color=color, width=1, rect=pymupdf.Rect(10, 10, 90, 14),
                items=[("l", pymupdf.Point(90, 10), pymupdf.Point(10, 14))])
    glyphs = [dict(layer="notes", type="f", items=[None]*12,
                   rect=pymupdf.Rect(x, 6, x+7, 14 - (x-10)/20)) for x in range(12, 84, 10)]
    paths = [dot]*4 + [line] + glyphs
    assert annotation_leader(paths, 4)
    assert not annotation_leader(paths[1:], 3)
    assert not annotation_leader(paths[:8], 4)
    glyphs[1]["layer"] = "wiring"
    assert not annotation_leader(paths, 4)


@pytest.mark.parametrize("reverse", [False, True])
def test_consistently_offset_run_requires_two_interior_centres_on_the_same_leg(reverse):
    boxes = [module(x, 0) for x in (0, 10, 20, 30, 40)]
    points = [(3.5, 1.1), (36.5, 1.1), (36.5, 1.1)]
    path, = _paths(boxes, [LineString(points[::-1] if reverse else points)])
    assert path["outlines"] == [list(r) for r in (boxes[::-1] if reverse else boxes)]
    path, = _paths(boxes, [LineString([(3.6, 1.1), (10, 1.1), (20, 0), (40, 0)])])
    assert list(boxes[0]) not in path["outlines"]
