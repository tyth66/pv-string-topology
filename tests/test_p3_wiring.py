"""Native PDF counterexamples for crowded labels, leaders and path continuity."""
import pymupdf
import pytest

from pv_topology.engineering import geometry, wiring
from pv_topology.extract.sources import pdf_page
from test_engineering_wiring import add_panel


def _parallel(*, y=78, count=6, reverse=False, color=(.1, .3, .7), distance=90):
    doc = pymupdf.open()
    page = doc.new_page(width=540, height=300)
    page.draw_rect((6, 6, 525, 272), width=.8)
    for height in (90, 90 + distance):
        for i in range(6):
            add_panel(page, 70 + i * 75, height)
        line = [(22, height), (490, height)]
        page.draw_polyline(line[::-1] if reverse else line, color=color, width=1.8)
        page.insert_text((12, height + 4), "+", fontsize=12)
        page.insert_text((500, height + 4), "-", fontsize=12)
    page.insert_text((230, y), f"INV3-07({count})", fontsize=10)
    return doc


@pytest.mark.parametrize("reverse,color", [(False, (.6, 0, 0)), (True, (0, .3, .9))])
def test_interior_caption_and_polarity_survive_reversed_drawing_commands(reverse, color):
    with _parallel(reverse=reverse, color=color) as doc:
        page = doc[0]
        contours = wiring.contour_roles(pdf_page(page, True))
        assert sum(row["role"] == "component" for row in contours) == 12
        frame, = [row for row in contours if row["role"] == "drawing_frame"]
        assert frame["reason"] == "page_frame" and frame["seqnos"]
        route, = wiring.observe(page)
        assert route.directed and route.code == "INV3-07"
        assert [((x + r)/2, (y + b)/2) for x, y, r, b in route.panels] == [
            (70 + i * 75, 90) for i in range(6)]


def test_unique_count_does_not_overrule_competing_paths_or_wrong_panel_count():
    with _parallel(y=115, distance=44) as doc:
        view = wiring.inspect(doc[0])
        assert not view.routes and len(view.unresolved) == 2
        for row in view.unresolved:
            assert row.reason == "ambiguous_label"
            other, = row.details["competing_routes"]
            assert other["seqnos"] == next(r.seqnos for r in view.unresolved if r is not row)
            assert row.details["solution_count"] == 2
    with _parallel(count=7) as doc:
        view = wiring.inspect(doc[0])
        assert not view.routes
        assert any(row.code == "INV3-07" and row.reason == "count_conflict" for row in view.unresolved)


def test_overlap_and_crossing_require_different_investigations():
    assert geometry.continuity_issue([(0, 0), (3, 0), (2, 0)]) == "collinear_overlap"
    assert geometry.continuity_issue([(0, 0), (2, 2), (0, 2), (2, 0)]) == "jump_or_self_intersection"
    assert geometry.continuity_issue([(0, 0), (2, 0), (3, 0)]) is None


@pytest.mark.parametrize("vertical", [False, True])
def test_adjacent_folded_routes_keep_ownership_when_text_and_geometry_rotate_together(vertical):
    def point(x, y):
        return (y, 580-x) if vertical else (x, y)

    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=600)
        for y in (70, 160, 250, 340):
            for i in range(7):
                add_panel(page, *point(58+45*i, y), width=66 if vertical else 38, height=38 if vertical else 66)
        for idx, y in enumerate((70, 250)):
            page.draw_polyline([point(328, y), point(58, y), point(58, y+90), point(328, y+90)],
                               color=(0, 0, 0), width=1.9)
            page.insert_text(point(200, y+53), f"S0{idx+1}(14)", fontsize=21, rotate=90 if vertical else 0)
        routes = wiring.observe(page)
        assert len(routes) == 2
        for route in routes:
            y = {"S01": 70, "S02": 250}[route.code]
            assert {((x+r)/2, (t+b)/2) for x, t, r, b in route.panels} == {
                point(58 + 45*i, y + dy) for i in range(7) for dy in (0, 90)}
            assert not route.directed
