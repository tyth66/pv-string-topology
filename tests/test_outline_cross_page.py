from types import SimpleNamespace

import numpy as np
import pymupdf
import pytest
from PIL import Image

from pv_topology.extract.glyph.recognition import read_code
from pv_topology.tools.cross_page import check_cross_page, printed_rows
from pv_topology.tools.original_text import check_label
from pv_topology.tools.reverse import _chains, _paths, _pdf_shapes
from pv_topology.tools.validation import _reviewed_connections
from pv_topology.workflow.glyph_evidence import resolve_glyph_map


def test_read_ink_and_reject_missing_digit():
    masks = []
    with pymupdf.open() as doc:
        page = doc.new_page(width=1600, height=110)
        for i, char in enumerate("AB12-03-MPPT1-14"):
            page.insert_text((100 * i + 5, 85), char, fontsize=80, fontname="helv")
        pix = page.get_pixmap(colorspace=pymupdf.csGRAY)
        for ink in np.hsplit(np.frombuffer(pix.samples, np.uint8).reshape(110, 1600), 16):
            image = Image.fromarray(255 - ink)
            mask = image.crop(image.getbbox()).resize((32, 40)).point(lambda v: 255 if v > 125 else 0, "1")
            masks.append(int.from_bytes(mask.tobytes(), "big"))
    assert read_code(masks) == "AB12-03-MPPT1-14"
    masks[-1] = 0
    assert read_code(masks) is None
    assert resolve_glyph_map({"automatic_glyphs": {"G": "A"}}, "r", {"glyph_map": {"G": "?"}}) == {"G": "?"}


def test_outline_can_refute_the_forward_reading():
    observed = dict(text="AB12-03-MTTP1-14", code="AB12-03", mppt="MPPT1", count=14, bbox=[0, 1, 2, 3])
    row = dict(string_id="AB12-03", label_text="AB12-03-MTTP2-14", source_ref={})
    issues = []
    assert check_label(row, [observed], issues) == "review"
    assert issues[0]["observed_label"] == observed["text"]


def test_segmented_turn_and_branch():
    legs = [([(0, 1), (8, 1)], .4), ([(8, 1), (8, 9)], .45)]
    line, = _chains({"red": legs})
    assert line.length == 16
    assert len(list(_chains({"red": legs + [([(8, 1), (12, 1)], .4)]}))) == 3
    assert len(list(_chains({"red": [legs[0], (legs[1][0], 2)]}))) == 2


@pytest.mark.parametrize("variant", ["joined", "gap", "branch", "layer", "dashed", "width", "between_cells"])
def test_reverse_joins_only_unambiguous_polyline_ends_and_preserves_bends(variant):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.draw_rect((1, 1, 100, 60), width=.2)
        for x, y in [(10, 10), (30, 10), (30, 30), (10, 30), (70, 10), (70, 30)]:
            page.draw_rect((x, y, x + 10, y + 18), width=.25)
        x = 8 if variant == "between_cells" else 15
        page.draw_polyline([(x, 19), (35, 19), (35, 39), (15, 39)], width=.6)
        page.draw_polyline([(15.1 if variant == "gap" else x, 19), (x, 5), (75, 5), (75, 39)],
                           width=1.5 if variant == "width" else .6,
                           dashes="[2 1] 0" if variant == "dashed" else None)
        if variant == "branch":
            page.draw_line((15, 19), (5, 19), width=.6)
        drawings = page.get_drawings()
        if variant == "layer":
            drawings[-1]["layer"] = "Roof"
        paths = _paths(*_pdf_shapes(page, drawings))
        if variant == "joined":
            path, = paths
            assert len(path["outlines"]) == 6
            assert len(path["axis"]) == 7
        else:
            assert all(len(path["outlines"]) < 6 for path in paths)


def test_short_stroke_and_bent_glyph_do_not_make_a_two_cell_passage():
    with pymupdf.open() as doc:
        page = doc.new_page()
        for y in (10, 30):
            page.draw_rect((10, y, 20, y + 20), width=.25)
        page.draw_line((15, 25), (15, 29), width=.5)
        page.draw_polyline([(15, 29), (14.9, 32), (14.8, 36)], width=.5)
        assert not _paths(*_pdf_shapes(page, page.get_drawings()))


def test_component_holes_and_separate_strokes():
    with pymupdf.open() as doc:
        page = doc.new_page()
        for x in (20, 40):
            for y in (10, 20):
                page.draw_line((x, y), (x + 12, y))
            for dx in (0, 12):
                page.draw_line((x + dx, 10), (x + dx, 20))
            page.draw_rect((x + 2, 11, x + 5, 13))
        page.draw_line((21, 15), (34, 15), color=(1, 0, 0))
        page.draw_line((34, 15), (49, 15), color=(1, 0, 0))
        paths = _paths(*_pdf_shapes(page, page.get_drawings()))
        assert [p["outlines"] for p in paths] == [[[20, 10, 32, 20], [40, 10, 52, 20]]]


def cell(text, x, y):
    return dict(text=text, bbox=[x - 2, y - 2, x + 2, y + 2])


def table():
    data = dict(headings=[cell("逆变器编号", 10, 5), cell("MPPT编号", 30, 15),
                          cell("MPPT端子编号", 30, 25), cell("组串编号", 30, 35), cell("组串块数", 30, 45)],
                values=[cell("AB12", 10, 30), cell("MPPT1", 60, 15), cell("1", 50, 25),
                        cell("2", 70, 25), cell("03", 50, 35), cell("14", 50, 45)])
    rules = [dict(rect=pymupdf.Rect(x, 10, x + .3, 50)) for x in (40, 80)]
    return list(printed_rows(data, rules, pymupdf.Identity))


@pytest.mark.parametrize("case", ["match", "duplicate", "swapped", "disagreement", "missing"])
def test_cross_page_uses_printed_parent_and_column(case):
    row, = table()
    assert (row["code"], row["terminal"], row["mppt"], row["count"]) == ("AB12-03", "1", "MPPT1", 14)
    plan = SimpleNamespace(ledger=dict(units=[dict(unit_id=k, source_ref={}) for k in ("a", "b")],
                                       decisions={}), pending=set())
    label = dict(code="AB12-03", count=14, mppt="MPPT1", text="AB12-03-MTTP1-14", bbox=[1, 2, 3, 4])
    observed = {"a": dict(labels=[label]), "b": dict(labels=[], printed_rows=[row])}
    link = dict(string_id="AB12-03", string_uid="s", terminal="1", inverter_id="AB12", mppt="MPPT1",
                terminal_status="confirmed", mppt_status="confirmed", inverter_status="confirmed")
    work = dict(strings=[dict(string_id="AB12-03", string_uid="s", evidence_status={})],
                connection_observations=[link], summary={})
    if case == "duplicate":
        observed["b"]["printed_rows"].append(dict(row, mppt="MPPT2"))
    elif case == "swapped":
        link["terminal_source_ref"] = dict(unit_id="b", bbox=cell("1", 70, 25)["bbox"])
    elif case == "disagreement":
        label["mppt"] = "MPPT3"
    elif case == "missing":
        row["code"] = "AB12-04"
    issues = []
    summary = check_cross_page(plan, observed, work, issues)["cross_page"]
    if case == "match":
        assert summary["matched"] == 1 and not issues
    elif case == "swapped":
        assert issues[0]["type"] == "original_access_conflict"
    else:
        issue, = issues
        assert issue["reason"] == {"duplicate": "duplicate_access_code", "disagreement": "plan_access_disagreement",
                                   "missing": "missing_access_code"}[case]
        if case != "missing":
            issue["status"] = "unresolved"
            revised = _reviewed_connections(work, issues)["connection_observations"][0]
            assert revised["terminal"] is revised["mppt"] is None
            assert revised["mppt_candidate"] == "MPPT1"
