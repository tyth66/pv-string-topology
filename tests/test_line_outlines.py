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


def _array(page, *, missing=False):
    for y, code in ((60, 1), (80, 2), (100, 3)):
        for x in (50, 70, 90, 110):
            page.draw_rect((x, y, x + 15, y + 15), color=(.5, .5, .5), width=.25)
        if not (missing and code == 3):
            page.draw_line((57, y + 7), (118, y + 7), width=.5)
        page.insert_text((79, y + 8), f"Q-{code}(4)", fontsize=5)


def _observe_partitions(tmp_path, doc, rotation=0):
    from pv_topology.tools.reverse import _observe
    doc[0].set_rotation(rotation)
    path = tmp_path / "book.pdf"
    doc.save(path)
    return _observe(path, [dict(unit_id="P1", source_ref={"page": 1})])["P1"]


@pytest.mark.parametrize("case", ["dimension", "rotated", "no_dimension", "offset", "different_style", "missing"])
def test_frame_centre_rule_requires_dimension_and_independent_labelled_routes(tmp_path, case):
    with pymupdf.open() as doc:
        page = doc.new_page(width=200, height=160)
        _array(page, missing=case == "missing")
        page.draw_rect((30, 50, 85, 125), color=BLUE)
        x = 58.2 if case == "offset" else 57.5
        page.draw_line((x, 50), (x, 125), color=BLUE)
        if case != "no_dimension":
            shape = page.new_shape()
            shape.draw_line((14, 50), (24, 50))
            shape.draw_line((14, 125), (24, 125))
            shape.draw_line((18, 50), (18, 125))
            shape.finish(color=GREEN if case == "different_style" else BLUE, closePath=False)
            shape.commit()
        data = _observe_partitions(tmp_path, doc, 270 if case == "rotated" else 0)
        excluded = [b for b in data["bands"] if b.get("kind") == "dimensioned_partition"]
        if case in {"dimension", "rotated"}:
            proof, = excluded
            assert len(proof["seqnos"]) == 3 and len(proof["supporting_labels"]) == 3
            assert sorted(len(p["outlines"]) for p in data["paths"]) == [4, 4, 4]
        else:
            assert not excluded and any(len(p["outlines"]) == 3 for p in data["paths"])


@pytest.mark.parametrize("case", ["paired", "rotated", "overlap", "open", "gap", "thin", "single", "uncovered", "labelled"])
def test_overlaid_partition_needs_a_closed_outline_and_distinct_parallel_ink(tmp_path, case):
    from test_local_paths import filled_strip

    with pymupdf.open() as doc:
        page = doc.new_page(width=200, height=160)
        _array(page, missing=case == "uncovered")
        if case == "labelled":
            page.insert_text((56, 87), "X-1(3)", fontsize=5)
        ring = [(57, 28), (117, 28), (117, 145), (57, 145), (57, 28)]
        if case == "overlap":
            ring[0] = (54, 28)
        if case == "gap":
            ring[0] = (65, 28)
        pairs = list(zip(ring, ring[1:]))
        if case == "open":
            pairs.pop(0)
        if case != "single":
            pairs.extend([((60, 28), (60, 145)), ((120, 28), (120, 145))])
        page.draw_line((0, 0), (1, 1))
        stream = "\n".join(filled_strip(a, b, width=1 if case == "thin" else 5) for a, b in pairs)
        doc.update_stream(page.get_contents()[-1], stream.encode())
        data = _observe_partitions(tmp_path, doc, 90 if case == "rotated" else 0)
        separated = [b for b in data["bands"] if b.get("kind") == "filled_partition"]
        if case in ("paired", "rotated", "overlap"):
            assert len(separated) >= 2
            assert all(len(b["supporting_labels"]) == 3 and len(b["seqnos"]) >= 10 for b in separated)
            assert sorted(len(p["outlines"]) for p in data["paths"]) == [4, 4, 4]
        else:
            assert any(len(p["outlines"]) == 3 for p in data["paths"])
