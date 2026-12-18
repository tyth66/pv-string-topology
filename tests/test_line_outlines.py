"""A closed outline can cross an array without providing electrical adjacency."""

import pymupdf
import pytest

from pv_topology.tools.reverse import _paths, _pdf_shapes


BLUE = (0, 0, 1)
ORANGE = (1, .5, 0)
GREEN = (0, 1, 0)


def legend(page):
    page.draw_rect((8, 8, 28, 12), color=BLUE)
    page.draw_rect((8, 21, 28, 25), color=ORANGE)


def strip(page, start, end, color):
    dx, dy = (0, .5) if start[1] == end[1] else (.5, 0)
    a, b = start
    c, d = end
    corners = [(a - dx, b - dy), (a + dx, b + dy), (c + dx, d + dy), (c - dx, d - dy)]
    for i in (1, 2):
        page.draw_polyline([corners[0], corners[i], corners[i + 1], corners[0]], color=None, fill=color)


def band(page, x, top, bottom, color, *, closed=True, width=2):
    corners = [(x, top), (x, bottom), (x + width, bottom), (x + width, top)]
    if closed:
        corners.append(corners[0])
    for start, end in zip(corners, corners[1:]):
        strip(page, start, end, color)


def observe(page):
    records = []
    rectangles, lines = _pdf_shapes(page, page.get_drawings(), bands=records)
    return records, _paths(rectangles, lines)


@pytest.mark.parametrize("rotation", [0, 90, 270])
def test_closed_outline_does_not_join_rows_or_erase_same_colour_wire(rotation):
    with pymupdf.open() as doc:
        page = doc.new_page()
        legend(page)
        for y in (60, 80, 100):
            for x in (60, 80, 100):
                page.draw_rect((x, y, x + 14, y + 14))
            strip(page, (64, y + 7), (110, y + 7), BLUE)
        band(page, 86, 54, 120, BLUE)
        page.set_rotation(rotation)
        records, paths = observe(page)
        record, = records
        assert record["bbox"] == list(pymupdf.Rect(86, 54, 88, 120) * page.rotation_matrix)
        assert record["swatch_bbox"] == list(pymupdf.Rect(8, 8, 28, 12) * page.rotation_matrix)
        assert len(record["seqnos"]) == 8
        assert len(paths) == 3
        for path in paths:
            assert len(path["outlines"]) == 3
            assert len({bounds[0 if rotation else 1] for bounds in path["outlines"]}) == 1


@pytest.mark.parametrize("case", ["open", "unlisted", "no_legend", "wide", "single_sample"])
def test_weak_evidence_preserves_boundary_for_review(case):
    with pymupdf.open() as doc:
        page = doc.new_page()
        if case == "single_sample":
            page.draw_rect((8, 8, 28, 12), color=BLUE)
        elif case != "no_legend":
            legend(page)
        for y in (60, 80, 100):
            page.draw_rect((80, y, 94, y + 14))
        band(page, 86, 54, 120, GREEN if case == "unlisted" else BLUE,
             closed=case != "open", width=16 if case == "wide" else 2)
        records, paths = observe(page)
        assert not records
        assert any(len(path["outlines"]) == 3 for path in paths)


@pytest.mark.parametrize("x,top,expected", [(86, 146, 3), (87, 146, 2), (86, 200, 2)])
def test_other_colour_requires_two_contiguous_aligned_peers(x, top, expected):
    with pymupdf.open() as doc:
        page = doc.new_page()
        legend(page)
        band(page, 86, 60, 100, BLUE)
        band(page, 86, 100, 140, ORANGE)
        band(page, x, top, top + 40, GREEN)
        records, _ = observe(page)
        assert len(records) == expected
        if expected == 3:
            assert records[-1]["aligned_outlines"] == [item["bbox"] for item in records[:2]]
