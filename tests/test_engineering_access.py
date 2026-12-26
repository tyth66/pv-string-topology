"""Direct access-table observation and public table-location helpers."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys

import pymupdf
import pytest

from pv_topology.engineering.access import Detection, Row, detect, locate_terminal_marker, observe
from pv_topology.extract.sources import pdf_page


_FIXTURE = Path(__file__).parent / "fixtures" / "engineering" / "drawing.pdf"
_TRUTH = Path(__file__).parent / "fixtures" / "engineering" / "truth.json"


def _text(page, x, y, value, size=6):
    page.insert_text((x, y), str(value), fontsize=size, fontname="china-s")


def _centered_text(page, center, y, value, size=6):
    value = str(value)
    width = pymupdf.get_text_length(value, fontname="china-s", fontsize=size)
    _text(page, center - width / 2, y, value, size)


def test_directory_entry_is_not_a_second_access_table():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=240)
        _text(page, 20, 15, "卷 册 图 纸 目 录")
        _text(page, 10, 30, "图 号")
        _text(page, 65, 30, "图 名")
        _text(page, 65, 45, "逆变器接入表格")
        for x in (5, 40, 160):
            page.draw_rect((x, 22, x + 0.2, 57), color=None, fill=(0, 0, 0))
        assert detect(page) == []
        _text(page, 65, 100, "MPPT编号")
        assert detect(page)[0].missing


def _table_section(page, top, group, columns, *, title=True, omit=(), notes=()):
    if title:
        _text(page, 115, top, "逆变器接入表格")
    if "inverter" not in omit:
        _text(page, 5, top, "逆变器编号")
    _centered_text(page, 17, top + 12, group)
    for field, label, offset in (
        ("mppt", "MPPT编号", 25),
        ("terminal", "MPPT端子编号", 37),
        ("string", "组串编号", 48),
        ("count", "组串块数", 59),
    ):
        if field not in omit:
            _text(page, 55, top + offset, label)
    for center, column in zip((120, 160, 200, 240), columns, strict=False):
        if "mppt" not in omit:
            _centered_text(page, center, top + 25, column.get("mppt"))
        if "terminal" not in omit and column.get("terminal") is not None:
            _centered_text(page, center, top + 37, column["terminal"])
        if "string" not in omit and column.get("string") is not None:
            _centered_text(page, center, top + 48, column["string"])
        if "count" not in omit and column.get("count") is not None:
            _centered_text(page, center, top + 59, column["count"])
    for x in (100, 140, 180, 220, 260):
        page.draw_rect(pymupdf.Rect(x, top + 20, x + 0.2, top + 66), fill=(0, 0, 0), color=None)
    for x, y, value in notes:
        _text(page, x, y, value)


@contextmanager
def _document(sections, *, height=180, width=300, notes=()):
    document = pymupdf.open()
    page = document.new_page(width=width, height=height)
    for index, section in enumerate(sections):
        _table_section(page, 15 + 100 * index, **section)
    for x, y, value in notes:
        _text(page, x, y, value)
    data = document.tobytes()
    document.close()
    with pymupdf.open(stream=data, filetype="pdf") as reopened:
        yield reopened


def _page(columns, **section):
    return _document([{"group": "INV3", "columns": columns, **section}])


def test_fixture_observes_exact_printed_rows_and_truth_fields():
    truth = json.loads(_TRUTH.read_text())["strings"]
    with pymupdf.open(_FIXTURE) as document:
        rows = observe(document[1])
        detections = detect(document[1])
        assert observe(document[0]) == []
        assert detect(document[0]) == []

    assert all(isinstance(row, Row) for row in rows)
    assert [(row.inverter, row.code, row.mppt, row.terminal, row.count, row.order) for row in rows] == [
        ("INV3", "INV3-08", "MPPT1", "1", 6, 1),
        ("INV3", "INV3-07", "MPPT2", "2", 6, 2),
    ]
    assert [row.bbox[:2] for row in rows] == [pytest.approx((105.0, 35.0)), pytest.approx((145.0, 35.0))]
    for row in rows:
        assert row.bbox[0] < row.bbox[2] and row.bbox[1] < row.bbox[3]
        expected = truth[row.code]
        assert (int(row.mppt.removeprefix("MPPT")), int(row.terminal), row.order) == (
            expected["mppt"], expected["terminal"], expected["connection_order"])
    assert detections == [Detection(
        inverter="INV3",
        bbox=(5.0, 10.0, 175.0, pytest.approx(76.2)),
        signals=(
            "access_title", "header:inverter", "header:mppt", "header:terminal", "header:string",
            "header:count", "mppt_values", "terminal_values", "count_values", "grid_dividers",
        ),
        missing=(),
        rows=2,
    )]


def test_rows_keep_reverse_code_order_instead_of_sorting_by_number():
    columns = [
        dict(mppt="MPPT1", terminal="1", string="09", count=6),
        dict(mppt="MPPT2", terminal="2", string="08", count=6),
    ]
    with _page(columns) as document:
        rows = observe(document[0])
    assert [(row.code, row.order) for row in rows] == [("INV3-09", 1), ("INV3-08", 2)]


def test_explicit_empty_terminal_is_skipped_and_does_not_create_a_row():
    columns = [
        dict(mppt="MPPT1", terminal="1", string="08", count=6),
        dict(mppt="MPPT2", terminal="2", string="/", count=None),
        dict(mppt="MPPT3", terminal="3", string="07", count=6),
    ]
    with _page(columns) as document:
        rows = observe(document[0])
    assert [(row.code, row.mppt, row.order) for row in rows] == [
        ("INV3-08", "MPPT1", 1),
        ("INV3-07", "MPPT3", 2),
    ]


def test_duplicate_printed_code_is_preserved_as_two_physical_observations():
    columns = [
        dict(mppt="MPPT1", terminal="1", string="07", count=6),
        dict(mppt="MPPT2", terminal="2", string="07", count=6),
    ]
    with _page(columns) as document:
        rows = observe(document[0])
    assert [(row.code, row.mppt, row.terminal, row.order) for row in rows] == [
        ("INV3-07", "MPPT1", "1", 1),
        ("INV3-07", "MPPT2", "2", 2),
    ]
    assert rows[0].bbox != rows[1].bbox


def test_mixed_inverters_keep_independent_scopes_and_optional_counts():
    sections = [
        {"group": "INV3", "columns": [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
            dict(mppt="MPPT2", terminal="2", string="/"),
            dict(mppt="MPPT3", terminal="3", string="07", count=6),
        ]},
        {"group": "INV4", "columns": [
            dict(mppt="MPPT1", terminal="1", string="02"),
            dict(mppt="MPPT2", terminal="2", string="01", count=14),
        ]},
    ]
    with _document(sections, height=220) as document:
        rows = observe(document[0])
    assert [(row.inverter, row.code, row.count, row.order) for row in rows] == [
        ("INV3", "INV3-08", 6, 1),
        ("INV3", "INV3-07", 6, 2),
        ("INV4", "INV4-02", None, 1),
        ("INV4", "INV4-01", 14, 2),
    ]


@pytest.mark.parametrize("missing, expected", [
    ("inverter", "header:inverter"),
    ("mppt", "header:mppt"),
    ("terminal", "header:terminal"),
    ("string", "header:string"),
])
def test_missing_required_header_is_detected_but_not_observed(missing, expected):
    columns = [
        dict(mppt="MPPT1", terminal="1", string="08", count=6),
        dict(mppt="MPPT2", terminal="2", string="07", count=6),
    ]
    with _page(columns, omit=(missing,)) as document:
        rows = observe(document[0])
        detections = detect(document[0])
    assert rows == []
    candidate, = detections
    assert expected in candidate.missing
    assert candidate.rows == 0
    assert "access_title" in candidate.signals
    assert candidate.bbox[0] < candidate.bbox[2] and candidate.bbox[1] < candidate.bbox[3]
    if missing == "inverter":
        assert candidate.inverter is None
    else:
        assert candidate.inverter == "INV3"


def test_missing_terminal_cells_are_distinguished_from_a_missing_terminal_header():
    columns = [
        dict(mppt="MPPT1", string="08", count=6),
        dict(mppt="MPPT2", string="07", count=6),
    ]
    with _page(columns) as document:
        rows = observe(document[0])
        detections = detect(document[0])
    assert rows == []
    candidate, = detections
    assert candidate.inverter == "INV3"
    assert candidate.missing == ("terminal_values",)
    assert candidate.rows == 0
    assert "header:terminal" in candidate.signals


def test_unmarked_named_mppt_slot_prevents_order_confirmation():
    columns = [
        dict(mppt="MPPT1", terminal="1", string="08", count=6),
        dict(mppt="MPPT2", string="07", count=6),
    ]
    with _page(columns) as document:
        rows = observe(document[0])
    assert [(row.code, row.mppt, row.terminal, row.order) for row in rows] == [
        ("INV3-08", "MPPT1", "1", None),
    ]


def test_missing_title_does_not_prevent_observation():
    columns = [
        dict(mppt="MPPT1", terminal="1", string="08", count=6),
        dict(mppt="MPPT2", terminal="2", string="07", count=6),
    ]
    with _page(columns, title=False) as document:
        rows = observe(document[0])
        candidate, = detect(document[0])
    assert [row.code for row in rows] == ["INV3-08", "INV3-07"]
    assert candidate.missing == ()
    assert "access_title" not in candidate.signals


def test_continuation_marker_keeps_rows_but_withholds_physical_order():
    columns = [
        dict(mppt="MPPT1", terminal="1", string="08", count=6),
        dict(mppt="MPPT2", terminal="2", string="07", count=6),
    ]
    with _page(columns, notes=((215, 15, "续表"),)) as document:
        rows = observe(document[0])
    assert [(row.code, row.order) for row in rows] == [("INV3-08", None), ("INV3-07", None)]


def test_multiple_blocks_for_one_inverter_keep_rows_without_guessing_continuation_order():
    sections = [
        {"group": "INV3", "columns": [dict(mppt="MPPT1", terminal="1", string="08", count=6)]},
        {"group": "INV3", "columns": [dict(mppt="MPPT2", terminal="2", string="07", count=6)]},
    ]
    with _document(sections, height=220) as document:
        rows = observe(document[0])
    assert [(row.code, row.order) for row in rows] == [("INV3-08", None), ("INV3-07", None)]


def test_public_terminal_locator_reuses_display_coordinates():
    columns = [dict(mppt="MPPT1", terminal="1", string="08", count=6)]
    with _page(columns) as document:
        page_record = pdf_page(document[0], True)
        terminal_word = next(word for word in page_record["words"] if word["text"] == "1")
        words = [(word["text"], pymupdf.Rect(word["bbox_pt"])) for word in page_record["words"]]
        refs = [{"uid": "terminal-1", "bbox": terminal_word["bbox_pt"]}]
        location, uid, marker = locate_terminal_marker(words, "1", refs)
    assert uid == "terminal-1"
    assert marker[0] == next(index for index, word in enumerate(page_record["words"])
                             if word["text"] == "08")
    assert marker[1] == "08"
    assert location == pytest.approx((
        terminal_word["bbox_pt"][1],
        (terminal_word["bbox_pt"][0] + terminal_word["bbox_pt"][2]) / 2,
    ))


def test_import_stays_outside_workflow_tools_agents_and_pydantic():
    script = """
import importlib.abc
import sys

class Block(importlib.abc.MetaPathFinder):
    forbidden = ("pydantic", "pv_topology.workflow", "pv_topology.tools", "pv_agent", "pv_service")
    def find_spec(self, fullname, path, target=None):
        if any(fullname == name or fullname.startswith(name + ".") for name in self.forbidden):
            raise AssertionError(f"forbidden import: {fullname}")
        return None

sys.meta_path.insert(0, Block())
from pv_topology.engineering.access import detect, observe
assert callable(detect) and callable(observe)
"""
    subprocess.run([sys.executable, "-c", script], check=True)


@pytest.mark.parametrize("terminals,expected", [(("2", "1"), [2, 1]), (("1", "1"), [None, None]),
                                                (("1", "3"), [None, None])])
def test_display_order_is_not_proof_of_inverter_rank(terminals, expected):
    columns = [dict(mppt=f"MPPT{terminal}", terminal=terminal, string=code, count=6)
               for terminal, code in zip(terminals, ("08", "07"))]
    if terminals[0] == terminals[1]:
        columns[1]["mppt"] = "MPPT2"
    with _page(columns) as document:
        rows = observe(document[0])
    assert [r.order for r in rows] == expected
