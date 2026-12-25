"""P3-4e multi-page access-table resolution and traceable CAD evidence."""

from __future__ import annotations

from copy import deepcopy

import ezdxf
import pymupdf

from pv_topology.engineering import access, cad
from pv_topology.extract.sources import pdf_page


def _text(page, x, y, value, size=6):
    page.insert_text((x, y), str(value), fontsize=size, fontname="china-s")


def _centered_text(page, center, y, value, size=6):
    value = str(value)
    width = pymupdf.get_text_length(value, fontname="china-s", fontsize=size)
    _text(page, center - width / 2, y, value, size)


def _divider(page, x, top, bottom):
    page.draw_rect(pymupdf.Rect(x, top, x + 0.2, bottom), fill=(0, 0, 0), color=None)


def _table_body(page, x0, top, columns, *, merged_mppt=False):
    for field, label, offset in (
        ("mppt", "MPPT编号", 25),
        ("terminal", "MPPT端子编号", 37),
        ("string", "组串编号", 48),
        ("count", "组串块数", 59),
    ):
        _text(page, x0 + 55, top + offset, label)

    centers = [x0 + 120 + 40 * index for index in range(len(columns))]
    boundaries = [x0 + 100 + 40 * index for index in range(len(columns) + 1)]
    if merged_mppt:
        if len(columns) != 2 or columns[0]["mppt"] != columns[1]["mppt"]:
            raise ValueError("Merged fixture expects two columns sharing one MPPT cell")
        _centered_text(page, (centers[0] + centers[1]) / 2, top + 25, columns[0]["mppt"])
        _divider(page, boundaries[0], top + 20, top + 66)
        _divider(page, boundaries[-1], top + 20, top + 66)
        _divider(page, boundaries[1], top + 31, top + 66)
        value_columns = columns
    else:
        for center, column in zip(centers, columns, strict=True):
            _centered_text(page, center, top + 25, column["mppt"])
        for boundary in boundaries:
            _divider(page, boundary, top + 20, top + 66)
        value_columns = columns

    for center, column in zip(centers, value_columns, strict=True):
        _centered_text(page, center, top + 37, column["terminal"])
        if column.get("string") is not None:
            _centered_text(page, center, top + 48, column["string"])
        if column.get("count") is not None:
            _centered_text(page, center, top + 59, column["count"])


def _draw_section(page, x0, top, group, columns, *, title=True, continuation=False,
                  merged_mppt=False):
    if title:
        _text(page, x0 + 115, top, "逆变器接入表格")
    _text(page, x0 + 5, top, "逆变器编号")
    _centered_text(page, x0 + 17, top + 12, group)
    if continuation:
        _text(page, x0 + 215, top, "续表")
    _table_body(page, x0, top, columns, merged_mppt=merged_mppt)


def _page(document, number=0):
    return pdf_page(document[number], True)


def _two_column_rows(first_code, second_code):
    return [
        dict(mppt="MPPT1", terminal="1", string=first_code, count=6),
        dict(mppt="MPPT2", terminal="2", string=second_code, count=6),
    ]


def test_resolve_pages_joins_marked_continuation_with_explicit_terminal_numbers():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
            dict(mppt="MPPT2", terminal="2", string="/", count=None),
        ])
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT3", terminal="3", string="07", count=6),
            dict(mppt="MPPT4", terminal="4", string="/", count=None),
        ], continuation=True)
        records = {"U1": _page(document, 0), "U2": _page(document, 1)}

    before = deepcopy(records)
    resolved = access.resolve_pages(records)
    assert records == before
    assert [(row.code, row.order, row.order_status) for row in resolved["U1"]] == [
        ("INV3-08", 1, "supported"),
    ]
    assert [(row.code, row.order, row.order_status) for row in resolved["U2"]] == [
        ("INV3-07", 2, "supported"),
    ]
    for rows in resolved.values():
        scope = rows[0].order_scope
        assert {(unit, page) for unit, page, _ in scope} == {("U1", 1), ("U2", 2)}
        assert rows[0].order_issues == ()


def test_resolve_blocks_uses_cached_blocks_without_reparsing(monkeypatch):
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
        ])
        first_record = _page(document, 0)
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT2", terminal="2", string="07", count=6),
        ], continuation=True)
        second_record = _page(document, 1)

    first_blocks = access.observe_blocks(first_record)
    second_blocks = access.observe_blocks(second_record, unit_id="U2")
    cached = {"U1": first_blocks, "U2": second_blocks, "U3": []}
    before = deepcopy(cached)

    def forbidden(*args, **kwargs):
        raise AssertionError("cached blocks must not be reparsed")

    monkeypatch.setattr(access, "native_access_search", forbidden)
    monkeypatch.setattr(access, "_observe_blocks", forbidden)
    resolved = access.resolve_blocks(cached)
    assert cached == before
    assert [(row.code, row.order, row.order_status) for row in resolved["U1"]] == [
        ("INV3-08", 1, "supported"),
    ]
    assert [(row.code, row.order, row.order_status) for row in resolved["U2"]] == [
        ("INV3-07", 2, "supported"),
    ]
    assert resolved["U3"] == []
    assert {(unit, page) for unit, page, _ in resolved["U2"][0].order_scope} == {
        ("U1", 1), ("U2", 2),
    }

    flat = access.resolve_blocks([{**first_blocks[0], "unit_id": "U1"}, *second_blocks])
    assert [row.order for row in flat["U1"]] == [1]
    assert [row.order for row in flat["U2"]] == [2]


def test_cross_page_terminal_gap_stays_not_checked_and_duplicate_marks_conflict():
    with pymupdf.open() as gap_document:
        page = gap_document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
            dict(mppt="MPPT2", terminal="2", string="/", count=None),
        ])
        page = gap_document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT3", terminal="4", string="07", count=6),
        ], continuation=True)
        gap_records = {"U1": _page(gap_document, 0), "U2": _page(gap_document, 1)}

    gap = access.resolve_pages(gap_records)
    assert all(row.order is None for rows in gap.values() for row in rows)
    assert all(row.order_status == "not_checked" for rows in gap.values() for row in rows)
    assert all("terminal_gap" in row.order_issues for rows in gap.values() for row in rows)

    with pymupdf.open() as conflict_document:
        page = conflict_document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
            dict(mppt="MPPT2", terminal="2", string="/", count=None),
        ])
        page = conflict_document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT3", terminal="2", string="07", count=6),
        ], continuation=True)
        conflict_records = {"U1": _page(conflict_document, 0), "U2": _page(conflict_document, 1)}

    conflict = access.resolve_pages(conflict_records)
    assert all(row.order is None for rows in conflict.values() for row in rows)
    assert all(row.order_status == "conflict" for rows in conflict.values() for row in rows)
    assert all("duplicate_terminal_number" in row.order_issues
               for rows in conflict.values() for row in rows)


def test_incomplete_continuation_block_prevents_partial_rank_confirmation():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("08", "07"))
        first_record = _page(document, 0)
        page = document.new_page(width=300, height=140)
        _text(page, 115, 15, "逆变器接入表格")
        _text(page, 5, 15, "逆变器编号")
        _centered_text(page, 17, 27, "INV3")
        _text(page, 215, 15, "续表")
        second_record = _page(document, 1)

    assert [row.order for row in access.observe_record(first_record)] == [1, 2]
    first_blocks = access.observe_blocks(first_record)
    second_blocks = access.observe_blocks(second_record)
    assert len(second_blocks) == 1 and second_blocks[0]["incomplete"] is True

    resolved = access.resolve_blocks({"U1": first_blocks, "U2": second_blocks})
    assert [row.code for row in resolved["U1"]] == ["INV3-08", "INV3-07"]
    assert all(row.order is None for row in resolved["U1"])
    assert all(row.order_status == "not_checked" for row in resolved["U1"])
    assert all("incomplete_table_block" in row.order_issues for row in resolved["U1"])

    from_pages = access.resolve_pages({"U1": first_record, "U2": second_record})
    assert [(row.code, row.order, row.order_status) for row in from_pages["U1"]] == [
        ("INV3-08", None, "not_checked"),
        ("INV3-07", None, "not_checked"),
    ]


def test_unmarked_same_inverter_pages_are_not_merged():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("08", "07"))
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("06", "05"))
        records = {"U1": _page(document, 0), "U2": _page(document, 1)}

    resolved = access.resolve_pages(records)
    assert all(row.order is None for rows in resolved.values() for row in rows)
    assert all(row.order_status == "not_checked" for rows in resolved.values() for row in rows)
    assert all(row.order_issues == ("multiple_origin_blocks",)
               for rows in resolved.values() for row in rows)
    assert all(len(row.order_scope) == 2 for rows in resolved.values() for row in rows)


def test_continuation_before_origin_is_a_cross_page_conflict():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("08", "07"), continuation=True)
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("06", "05"))
        records = {"U1": _page(document, 0), "U2": _page(document, 1)}

    resolved = access.resolve_pages(records)
    assert all(row.order is None for rows in resolved.values() for row in rows)
    assert all(row.order_status == "conflict" for rows in resolved.values() for row in rows)
    assert all("continuation_order_conflict" in row.order_issues
               for rows in resolved.values() for row in rows)


def test_repeated_mppt_parent_cells_do_not_confirm_order():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
            dict(mppt="MPPT1", terminal="2", string="07", count=6),
        ])
        record = _page(document)

    rows = access.resolve_pages({"U1": record})["U1"]
    assert [row.code for row in rows] == ["INV3-08", "INV3-07"]
    assert all(row.order is None and row.order_status == "conflict" for row in rows)
    assert all("duplicate_mppt_parent" in row.order_issues for row in rows)


def test_terminal_cell_mismatch_does_not_confirm_order(monkeypatch):
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("08", "07"))
        record = _page(document)

    original = access.native_access_search

    def shifted(region, bounds, **kwargs):
        found = original(region, bounds, **kwargs)
        for row in found.get("rows") or ():
            ref = row["terminal_source_ref"]
            ref["bbox"] = [ref["bbox"][0] + 5, *ref["bbox"][1:]]
        return found

    monkeypatch.setattr(access, "native_access_search", shifted)
    rows = access.observe_record(record)
    assert [row.code for row in rows] == ["INV3-08", "INV3-07"]
    assert all(row.order is None and row.order_status == "conflict" for row in rows)
    assert all("row_terminal_unmapped" in row.order_issues for row in rows)


def test_multi_inverter_sections_side_by_side_and_merged_mppt_cells():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=240)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("08", "07"))
        _draw_section(page, 0, 115, "INV4", _two_column_rows("02", "01"))
        stacked = _page(document)
    stacked_rows = access.resolve_pages({"U1": stacked})["U1"]
    assert [(row.inverter, row.code, row.order) for row in stacked_rows] == [
        ("INV3", "INV3-08", 1),
        ("INV3", "INV3-07", 2),
        ("INV4", "INV4-02", 1),
        ("INV4", "INV4-01", 2),
    ]

    with pymupdf.open() as document:
        page = document.new_page(width=620, height=140)
        _draw_section(page, 0, 15, "INV3", _two_column_rows("08", "07"))
        _draw_section(page, 300, 15, "INV4", _two_column_rows("02", "01"))
        side_by_side = _page(document)
    parallel_rows = access.resolve_pages({"U1": side_by_side})["U1"]
    assert [(row.inverter, row.code, row.order) for row in parallel_rows] == [
        ("INV3", "INV3-08", 1),
        ("INV3", "INV3-07", 2),
        ("INV4", "INV4-02", 1),
        ("INV4", "INV4-01", 2),
    ]

    with pymupdf.open() as document:
        page = document.new_page(width=300, height=140)
        _draw_section(page, 0, 15, "INV3", [
            dict(mppt="MPPT1", terminal="1", string="08", count=6),
            dict(mppt="MPPT1", terminal="2", string="07", count=6),
        ], merged_mppt=True)
        merged = _page(document)
    merged_rows = access.resolve_pages({"U1": merged})["U1"]
    assert [(row.code, row.mppt, row.terminal, row.order, row.order_status) for row in merged_rows] == [
        ("INV3-08", "MPPT1", "1", 1, "supported"),
        ("INV3-07", "MPPT1", "2", 2, "supported"),
    ]


def test_shared_inverter_header_splits_two_complete_stacked_tables():
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=250)
        _text(page, 115, 15, "逆变器接入表格")
        _text(page, 5, 15, "逆变器编号")
        _centered_text(page, 17, 27, "INV3")
        _table_body(page, 0, 15, _two_column_rows("08", "07"))
        _centered_text(page, 17, 107, "INV4")
        _table_body(page, 0, 115, _two_column_rows("02", "01"))
        record = _page(document)

    rows = access.resolve_pages({"U1": record})["U1"]
    assert [(row.inverter, row.code, row.order, row.order_status) for row in rows] == [
        ("INV3", "INV3-08", 1, "supported"),
        ("INV3", "INV3-07", 2, "supported"),
        ("INV4", "INV4-02", 1, "supported"),
        ("INV4", "INV4-01", 2, "supported"),
    ]


def test_ocr_or_raster_claims_do_not_create_access_rows():
    record = {
        "page": 1,
        "display_bbox_pt": [0, 0, 300, 200],
        "words": [],
        "paths": [],
        "ocr_rows": [{
            "inverter_id": "INV3", "string_id": "INV3-08", "mppt": "MPPT1",
            "terminal": "1", "count": 6, "connection_order": 1,
            "bbox": [10, 10, 80, 20],
        }],
        "visual_rank_confirmed": True,
    }
    assert access.resolve_pages({"U1": record}) == {"U1": []}


def test_cad_local_evidence_keeps_layout_block_paths_and_exact_render_transform(tmp_path):
    path = tmp_path / "traceable.dxf"
    document = ezdxf.new("R2010")
    document.units = 4
    document.layers.add("WIRE", color=5)
    inner = document.blocks.new("INNER")
    inner.add_line((0, 0), (2, 0), dxfattribs={"layer": "0"})
    outer = document.blocks.new("OUTER")
    outer.add_blockref("INNER", (1, 0), dxfattribs={"layer": "0"})
    model = document.modelspace()
    model.add_blockref("OUTER", (10, 10), dxfattribs={"layer": "WIRE"})
    sheet = document.layouts.get("Layout1")
    layout_line = sheet.add_line((0, 0), (30, 0), dxfattribs={"layer": "WIRE"})
    sheet.add_blockref("OUTER", (15, 20), dxfattribs={"layer": "WIRE"})
    viewport = sheet.add_viewport(
        center=(20, 20), size=(30, 20), view_center_point=(11, 10), view_height=10, status=1,
    )
    document.saveas(path)

    scene = cad.load_scene(path, "Layout1")
    before = deepcopy(scene)
    evidence = cad.local_evidence(scene, [0, 0, 40, 35], scale=2)
    assert scene == before
    assert evidence["auxiliary_only"] is True
    assert evidence["layout"] == "Layout1"
    assert evidence["coordinate_frame"] == "cad_layout"
    assert evidence["render"]["png"].startswith(b"\x89PNG")
    assert evidence["render"]["bounds"] == [0.0, 0.0, 40.0, 35.0]

    layout_segment = next(item for item in evidence["line_segments"]
                          if item["handle"] == layout_line.dxf.handle)
    assert layout_segment["block_path"] == []
    assert layout_segment["source"] == "layout"
    nested = next(item for item in evidence["primitives"]
                  if item["block_path"] == ["OUTER", "INNER"])
    assert nested["insert_handles"] and nested["handle"]
    assert ["OUTER", "INNER"] in evidence["block_paths"]
    viewport_segment = next(item for item in evidence["line_segments"]
                            if item["source"] == "viewport_modelspace")
    assert viewport_segment["viewport"]["handle"] == viewport.dxf.handle
    assert viewport_segment["clip"] is not None
    assert all("order" not in item for item in evidence["line_segments"])

    frame = evidence["render"]
    pixel = cad.map_point(frame["source_to_pixel"], (20, 20))
    assert cad.map_point(frame["pixel_to_source"], pixel) == [20.0, 20.0]

    model_scene = cad.load_scene(path, "Model")
    model_evidence = cad.local_evidence(model_scene, [8, 8, 16, 14], kinds={"path"})
    assert model_evidence["coordinate_frame"] == "cad_wcs"
    assert model_evidence["line_segments"]
    assert all(item["source"] == "modelspace" for item in model_evidence["line_segments"])
    assert all("path" in item["kinds"] for item in model_evidence["primitives"])


def test_cad_ellipse_and_open_elliptical_arc_have_distinct_outline_roles(tmp_path):
    from math import pi

    document = ezdxf.new()
    model = document.modelspace()
    ellipse = model.add_ellipse((0, 0), major_axis=(3, 1), ratio=0.5)
    arc = model.add_ellipse((10, 5), major_axis=(3, 1), ratio=0.5, start_param=pi, end_param=0)
    path = tmp_path / "drawing.dxf"
    document.saveas(path)
    items = {row["handle"]: row for row in cad.load_scene(path).primitives}
    loop = items[ellipse.dxf.handle]
    partial = items[arc.dxf.handle]
    assert loop["closed"] and "outline" in loop["kinds"]
    assert loop["points"][0] == loop["points"][-1]
    assert not partial["closed"] and "outline" not in partial["kinds"]
    assert partial["points"][0] != partial["points"][-1]
