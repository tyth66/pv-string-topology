from collections import Counter

import pymupdf
import pytest

from pv_topology.engineering import access
from pv_topology.extract.access import stroked_tables
from pv_topology.extract.access.pdf_tables import read_page_access
from pv_topology.extract.sources import pdf_page


def _sheet(tmp_path):
    path = tmp_path / "outlined.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=300)
        for x in (20, 80, 130, 220, 270):
            page.draw_line((x, 20), (x, 100), width=.5)
        for y in (20, 40, 60, 80, 100):
            page.draw_line((80 if y == 60 else 20, y), (270, y), width=.5)

        def word(x, y, length):
            for i in range(length):
                page.draw_line((x + 4*i, y), (x + 4*i + 2, y + 5), width=.5)

        for x in (32, 90, 155, 235):
            word(x, 27, 4)
        word(32, 43, 5)
        word(32, 83, 5)
        for y in (47, 67, 87):
            word(90, y, 4)
        for y in (47, 67):
            word(155, y, 9)
            word(235, y, 2)
        doc.save(path)
    return path


def _ocr(monkeypatch, codes=("SHNB01-01", "5#NB01-02"), leading="5", terminals=("PV01", "PV02", "PV03")):
    calls = Counter()

    def read(frames, *, whitelist=None, **kwargs):
        calls[whitelist] += 1
        values = {
            None: ["MPPT 直流端子 组串编号 数量"],
            "MPT0123456789": ["MPPT1", "MPPT2"],
            "PV0123456789": terminals,
            "0123456789": [leading] if len(frames) == 1 else ["12", "13"],
            stroked_tables._CODE_WHITELIST: codes,
        }[whitelist]
        return {key: value for (key, _), value in zip(frames, values, strict=True)}, None

    monkeypatch.setattr(stroked_tables, "_ocr_frames", read)
    return calls


def test_merged_header_rule_and_empty_cell_keep_original_unit(tmp_path, monkeypatch):
    calls = _ocr(monkeypatch)
    path = _sheet(tmp_path)
    table = read_page_access(path, {"page": 1, "stroked_table": True}, "source", "r1", unit_id="P1")
    assert [(r["string_id"], r["mppt"], r["terminal"], r["count"]) for r in table["rows"]] == [
        ("5#NB01-01", "MPPT1", "PV01", 12), ("5#NB01-02", "MPPT1", "PV02", 13),
    ]
    terminals = table["terminal_inventory"]
    assert [r["usage_status"] for r in terminals] == ["used", "used", "unused"]
    assert terminals[-1]["mppt"] == "MPPT2"
    assert terminals[-1]["usage_source_ref"]["unit_id"] == "P1"
    assert {r["source_ref"]["unit_id"] for r in terminals} == {"P1"}
    calls.clear()
    with pymupdf.open(path) as doc:
        blocks, signals = access.inspect_tables(pdf_page(doc[0], True))
    assert calls[None] == 1
    assert signals[0].rows == 2
    observed = access.resolve_blocks({"P1": blocks})
    assert [(r.terminal, r.order) for r in observed["P1"]] == [("PV01", 1), ("PV02", 2)]


@pytest.mark.parametrize("leading", ["", "55", "S"])
def test_unreadable_occupied_cell_does_not_become_spare_or_guessed(tmp_path, monkeypatch, leading):
    _ocr(monkeypatch, leading=leading)
    with pymupdf.open(_sheet(tmp_path)) as doc:
        blocks, _ = access.inspect_tables(pdf_page(doc[0], True))
    assert blocks[0]["incomplete"]
    assert blocks[0]["terminals"][0]["usage_status"] == "unknown"
    assert [r["string_id"] for r in blocks[0]["rows"]] == ["5#NB01-02"]
    assert [r.order for r in access.resolve_blocks({"P1": blocks})["P1"]] == [None]


@pytest.mark.parametrize("terminals", [("PV01", "PV03", "PV04"), ("PV00", "PV01", "PV02"),
                                      ("PV01", "PV02", "PV02"), ("PV01", "2", "PV03")])
def test_terminal_gaps_duplicates_and_mixed_formats_withhold_order(tmp_path, monkeypatch, terminals):
    _ocr(monkeypatch, terminals=terminals)
    with pymupdf.open(_sheet(tmp_path)) as doc:
        blocks, _ = access.inspect_tables(pdf_page(doc[0], True))
    rows = access.resolve_blocks({"P1": blocks})["P1"]
    assert rows and all(row.order is None for row in rows)


def test_multiple_inverter_groups_in_one_unheaded_grid_cannot_be_assigned(tmp_path, monkeypatch):
    _ocr(monkeypatch, codes=("1#NB01-01", "2#NB01-02"))
    with pymupdf.open(_sheet(tmp_path)) as doc:
        assert not stroked_tables.read_stroked_access_tables(pdf_page(doc[0], True))
