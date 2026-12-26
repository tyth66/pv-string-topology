"""Native PDF access-table calibration through Python and the professional MCP."""

import asyncio
import json

import pymupdf
import pytest

from pv_topology import tools


def _text(page, x, y, value, size=6):
    page.insert_text((x, y), str(value), fontsize=size, fontname="china-s")


def _centered_text(page, center, y, value, size=6):
    value = str(value)
    width = pymupdf.get_text_length(value, fontname="china-s", fontsize=size)
    _text(page, center - width / 2, y, value, size)


def _centered_values(page, center, y, values, size=4, gap=0.8):
    texts = [str(value) for value in values]
    widths = [pymupdf.get_text_length(text, fontname="china-s", fontsize=size) for text in texts]
    left = center - (sum(widths) + gap * (len(texts) - 1)) / 2
    for text, width in zip(texts, widths):
        _text(page, left, y, text, size)
        left += width + gap


def _table_section(page, top, group, columns):
    _text(page, 5, top, "逆变器编号")
    _text(page, 115, top, "逆变器接入表格")
    _centered_text(page, 17, top + 12, group)
    for label, offset in (("MPPT编号", 25), ("MPPT端子编号", 37), ("组串编号", 48), ("组串块数", 59)):
        _text(page, 55, top + offset, label)
    centers = (120, 160, 200, 240)
    for center, column in zip(centers, columns):
        mppt, terminal, string_id, count = (
            column.get("mppt"), column.get("terminal"), column.get("string"), column.get("count"))
        _centered_text(page, center, top + 25, mppt)
        if isinstance(terminal, list):
            _centered_values(page, center, top + 37, terminal)
        elif terminal is not None:
            _centered_text(page, center, top + 37, terminal)
        _centered_text(page, center, top + 48, string_id)
        if isinstance(count, list):
            _centered_values(page, center, top + 59, count)
        elif count is not None:
            _centered_text(page, center, top + 59, count)
    for x in (100, 140, 180, 220, 260):
        page.draw_rect(pymupdf.Rect(x, top + 20, x + 0.2, top + 66), fill=(0, 0, 0), color=None)


def _table_pdf(path, sections):
    with pymupdf.open() as document:
        page = document.new_page(width=280, height=max(200, 90 * len(sections) + 20))
        for index, section in enumerate(sections):
            _table_section(page, 15 + 90 * index, section["group"], section.get("columns") or [])
        document.save(path)


def _wiring_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        _text(page, 34, 41, "Q1-01(2)", size=8)
        document.save(path)


def _raster_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=200)
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 64, 64))
        pixmap.set_rect(pixmap.irect, (255, 255, 255))
        page.insert_image(pymupdf.Rect(10, 10, 190, 190), pixmap=pixmap)
        document.save(path)


def test_raster_table_roundtrip_keeps_page_and_booklet_on_every_cell(tmp_path, monkeypatch):
    from pv_topology.extract.access import raster_table
    from pv_topology.extract.access.region import read_region_access

    def read_fixture(path, page):
        ref = dict(page=page, coordinate_frame="pdf_display_pt", bbox=[4, 8, 12, 16])
        row = dict(string_id="S1", group_id="I1", mppt="MPPT1", terminal="PV01", count=12,
                   source_ref=ref.copy(), terminal_source_ref=ref.copy())
        return dict(rows=[row], unresolved=[], inverters=[dict(inverter_id="I1", source_refs=[ref.copy()])],
                    terminal_inventory=[dict(usage_source_ref=ref.copy())])

    monkeypatch.setattr(raster_table, "raster_access", read_fixture)
    path = tmp_path / "table.pdf"
    _raster_pdf(path)
    store = tools.TaskStore(tmp_path / "workspace")
    task = tools.discover(store, path)["task_id"]
    report = tools.calibrate_region(store, task, "P1", mode="pdf_access")
    assert report["summary"]["rows"] == 1
    assert report["access"] == {"raster_table": True}
    scope = dict(source_id="other", region_id="R2", unit_id="other-P1")
    region = dict(scope, page=1, bounds=report["source_ref"]["bbox"], access=report["access"])
    result = read_region_access(path, region)
    for ref in [result["rows"][0]["terminal_source_ref"], result["inverters"][0]["source_ref"],
                result["terminal_inventory"][0]["usage_source_ref"]]:
        assert scope.items() <= ref.items()
    with pytest.raises(ValueError, match="whole original page"):
        read_region_access(path, dict(region, bounds=[20, 20, 80, 80]))


def test_first_measurement_and_reverse_check_use_original_raster_cells(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pv_topology.extract.access import raster_table
    from pv_topology.tools.original_text import _raster_cells
    from pv_topology.tools.survey import trial_plan

    path = tmp_path / "image.pdf"
    _raster_pdf(path)
    task = dict(drawing=str(path), sources={"main": dict(drawing=str(path))})
    unit = dict(kind="page", unit_id="P1", source_ref=dict(source_id="main", page=1),
                signals=dict(access_title_hints=["直流侧系统图"], raster_fraction=.8, bounds=[0, 0, 200, 200]),
                suggested=dict(roles=["access"]))
    plan = trial_plan("t", task, [unit], inputs={})
    assert [r["role"] for r in plan.regions] == ["access"]
    bbox = (20, 30, 50, 45)
    ref = dict(unit_id="P1", source_id="main", page=1, bbox=bbox, raster_xref=3)
    rows = [dict(terminal="PV02", terminal_source_ref=ref)]

    def observe(frames, **kwargs):
        assert len(frames) == 1 and frames[0][1].min() == 255
        return {0: "PV04"}, None

    monkeypatch.setattr(raster_table, "_ocr_frames", observe)
    assert dict(_raster_cells(SimpleNamespace(task=task), rows, None)) == {("P1", bbox): "PV04"}


def _cad_dxf(path):
    import ezdxf

    document = ezdxf.new()
    model = document.modelspace()
    for x in (0, 10):
        model.add_lwpolyline([(x, 0), (x + 8, 0), (x + 8, 4), (x, 4)], close=True,
                             dxfattribs={"layer": "MOD"})
    model.add_lwpolyline([(2, 2), (16, 2)], dxfattribs={"layer": "WIRE"})
    model.add_text("A-01(2)", dxfattribs={"layer": "TXT", "insert": (4, 6), "height": 1.5})
    document.saveas(path)


def _snapshot(directory):
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def test_pdf_access_calibration_is_read_only_and_roundtrips_to_extract(tmp_path):
    _table_pdf(tmp_path / "table.pdf", [
        {"group": "UNIT1", "columns": [
            {"mppt": "MPPT1", "terminal": "2", "string": "01", "count": 12},
            {"mppt": "MPPT2", "terminal": "3", "string": "02", "count": 14},
        ]},
        {"group": "UNIT2", "columns": [
            {"mppt": "MPPT1", "terminal": "4", "string": "01", "count": 16},
        ]},
    ])
    store = tools.TaskStore(tmp_path / "workspace")
    found = tools.discover(store, tmp_path / "table.pdf")
    task = found["task_id"]
    before = _snapshot(store.task_directory(task))

    result = tools.calibrate_region(store, task, "P1", mode="pdf_access")
    assert _snapshot(store.task_directory(task)) == before
    assert result["mode"] == "pdf_access"
    assert set(result["access"]) == {
        "title", "row_tolerance_pt", "column_tolerance_pt", "data_x_bounds_pt"}
    assert result["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    assert result["source_ref"]["bbox"] == [0.0, 0.0, 280.0, 200.0]
    summary = result["summary"]
    assert summary["status"] == "parsed"
    assert summary["rows"] == 3 and summary["unique_ids"] == 3
    assert summary["single_row_ids"] == 3 and summary["duplicate_ids"] == 0
    assert summary["conflicting_ids"] == 0 and summary["ambiguous_ids"] == 0
    assert summary["complete_ids"] == 3 and summary["groups"] == 2
    assert summary["coverage"]["mppt"]["rows"] == 3
    assert summary["coverage"]["terminal"]["rows"] == 3
    assert summary["coverage"]["count"]["rows"] == 3
    assert summary["unresolved"] == {"total": 0, "by_type": {}, "missing_mppt_cell_rows": 0}
    kinds = {record["kind"] for record in result["records"]}
    assert kinds == {"group"}
    assert sorted(record["rows"] for record in result["records"]) == [1, 2]
    assert any("read_trial(section='rows')" in note for note in result["notes"])

    default = tools.calibrate_region(store, task, "P1")
    assert "summary" not in default and "access" not in default
    explicit_wiring = tools.calibrate_region(store, task, "P1", mode="pdf")
    assert "summary" not in explicit_wiring and "access" not in explicit_wiring

    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "decision": "extract", "roles": ["access"], "reason": "native access table",
        "bounds": result["source_ref"]["bbox"], "access": result["access"],
    }})
    extracted = tools.extract(store, task, {})
    assert extracted["region_results"]["P1-R1"]["status"] == "done"
    assert extracted["region_results"]["P1-R1"]["rows"] == 3


def test_pdf_access_duplicate_conflict_coverage_and_bounded_records(tmp_path):
    _table_pdf(tmp_path / "table.pdf", [{"group": "UNIT7", "columns": [
        {"mppt": "MPPT1", "terminal": "2", "string": "11", "count": 12},
        {"mppt": "MPPT2", "terminal": "3", "string": "11", "count": 14},
        {"mppt": "MPPT1", "terminal": None, "string": "12", "count": 16},
        {"mppt": "MPPT2", "terminal": "4", "string": "13", "count": 18},
    ]}])
    store = tools.TaskStore(tmp_path / "workspace")
    task = tools.discover(store, tmp_path / "table.pdf")["task_id"]

    result = tools.calibrate_region(store, task, "P1", mode="pdf_access")
    summary = result["summary"]
    assert summary["status"] == "parsed_with_gaps"
    assert summary["rows"] == 4 and summary["unique_ids"] == 3
    assert summary["single_row_ids"] == 2 and summary["duplicate_ids"] == 1
    assert summary["conflicting_ids"] == 1 and summary["complete_ids"] == 1
    assert summary["coverage"]["mppt"] == {"rows": 4, "ids": 3, "inventory": 2}
    assert summary["coverage"]["terminal"] == {"rows": 3, "ids": 2, "ambiguous_rows": 0}
    assert summary["coverage"]["count"] == {"rows": 4, "ids": 3}

    duplicates = [record for record in result["records"] if record["kind"] == "duplicate"]
    assert len(duplicates) == 1 and duplicates[0]["conflict"] is True
    claims = duplicates[0]["claims"]
    assert len(claims) == 2
    assert {claim["mppt"] for claim in claims} == {"MPPT1", "MPPT2"}
    assert {claim["terminal"] for claim in claims} == {"2", "3"}
    assert {claim["count"] for claim in claims} == {12, 14}
    assert claims[0]["source_ref"] != claims[1]["source_ref"]
    assert "row" not in {record["kind"] for record in result["records"]}

    first = tools.calibrate_region(store, task, "P1", mode="pdf_access", limit=1)
    assert len(first["records"]) == 1 and first["next_offset"] == 1
    assert first["summary"]["rows"] == 4
    second = tools.calibrate_region(store, task, "P1", mode="pdf_access", offset=1, limit=1)
    assert len(second["records"]) == 1 and second["next_offset"] is None
    with pytest.raises(ValueError, match="Only oversized records have fragments"):
        tools.calibrate_region(store, task, "P1", mode="pdf_access", fragment=1)
    with pytest.raises(ValueError, match="limit in 1..200"):
        tools.calibrate_region(store, task, "P1", mode="pdf_access", limit=0)


def test_pdf_access_bounds_crop_and_structured_ambiguity(tmp_path):
    _table_pdf(tmp_path / "table.pdf", [{"group": "UNIT4", "columns": [
        {"mppt": "MPPT1", "terminal": "2", "string": "01", "count": 12},
        {"mppt": "MPPT2", "terminal": "3", "string": "02", "count": 14},
        {"mppt": "MPPT3", "terminal": "4", "string": "03", "count": 16},
    ]}])
    store = tools.TaskStore(tmp_path / "workspace")
    task = tools.discover(store, tmp_path / "table.pdf")["task_id"]

    full = tools.calibrate_region(store, task, "P1", mode="pdf_access")
    assert full["summary"]["rows"] == 3
    crop_bounds = [0.0, 0.0, 175.0, 200.0]
    crop = tools.calibrate_region(store, task, "P1", bounds=crop_bounds, mode="pdf_access")
    assert crop["source_ref"]["bbox"] == crop_bounds
    assert crop["access"]["data_x_bounds_pt"] == [0.0, 175.0]
    assert crop["summary"]["rows"] == 1 and crop["summary"]["unique_ids"] == 1
    assert crop["summary"]["status"] == "parsed_with_gaps"
    assert crop["summary"]["unresolved"]["missing_mppt_cell_rows"] == 1
    missing = [record for record in crop["records"]
               if record["kind"] == "unresolved" and record["type"] == "missing_mppt_cell"]
    assert len(missing) == 1
    assert missing[0]["data_x_bounds_pt"] == [0.0, 175.0]
    assert missing[0]["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    assert any("if cells may lie outside this crop" in note for note in crop["notes"])
    assert "crop_gap" not in crop["summary"]["status"]

    empty_crop = [250.0, 150.0, 279.0, 190.0]
    empty = tools.calibrate_region(store, task, "P1", bounds=empty_crop, mode="pdf_access")
    assert empty["access"] is None and empty["summary"]["rows"] == 0
    assert empty["summary"]["status"] == "no_native_text"
    assert empty["source_ref"]["bbox"] == empty_crop
    with pytest.raises(ValueError, match="xmin<xmax"):
        tools.calibrate_region(store, task, "P1", bounds=[10, 10, 10, 20], mode="pdf_access")


def test_pdf_access_ambiguous_values_use_structured_records(tmp_path):
    _table_pdf(tmp_path / "table.pdf", [{"group": "UNIT8", "columns": [
        {"mppt": "MPPT1", "terminal": "2", "string": "1", "count": 12},
        {"mppt": "MPPT2", "terminal": ["2", "3"], "string": "2", "count": 14},
        {"mppt": "MPPT3", "terminal": "4", "string": "3", "count": [6, 8]},
    ]}])
    store = tools.TaskStore(tmp_path / "workspace")
    task = tools.discover(store, tmp_path / "table.pdf")["task_id"]

    result = tools.calibrate_region(store, task, "P1", mode="pdf_access")
    summary = result["summary"]
    assert summary["rows"] == 3 and summary["unique_ids"] == 3
    assert summary["ambiguous_ids"] == 2 and summary["complete_ids"] == 1
    assert summary["coverage"]["terminal"] == {"rows": 2, "ids": 2, "ambiguous_rows": 1}
    assert summary["coverage"]["count"] == {"rows": 2, "ids": 2}
    assert summary["unresolved"]["by_type"] == {"ambiguous_cell": 1}
    ambiguous_rows = [record for record in result["records"] if record["kind"] == "ambiguous"]
    assert len(ambiguous_rows) == 1
    assert {item["terminal"] for item in ambiguous_rows[0]["terminal_candidates"]} == {"2", "3"}
    assert ambiguous_rows[0]["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    ambiguous_issues = [record for record in result["records"]
                        if record["kind"] == "unresolved" and record["type"] == "ambiguous_cell"]
    assert len(ambiguous_issues) == 1 and len(ambiguous_issues[0]["candidates"]) == 2


def test_pdf_access_no_text_no_match_raster_and_cad_compatibility(tmp_path):
    with pymupdf.open() as document:
        document.new_page(width=200, height=200)
        document.save(tmp_path / "empty.pdf")
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=200)
        _text(page, 10, 20, "unrelated note")
        document.save(tmp_path / "text.pdf")
    _raster_pdf(tmp_path / "raster.pdf")
    _wiring_pdf(tmp_path / "wiring.pdf")
    _cad_dxf(tmp_path / "drawing.dxf")

    store = tools.TaskStore(tmp_path / "workspace")
    empty_task = tools.discover(store, tmp_path / "empty.pdf")["task_id"]
    empty = tools.calibrate_region(store, empty_task, "P1", mode="pdf_access")
    assert empty["access"] is None and empty["summary"]["status"] == "no_native_text"
    assert empty["records"][0]["kind"] == "diagnostic"

    text_task = tools.discover(store, tmp_path / "text.pdf")["task_id"]
    text = tools.calibrate_region(store, text_task, "P1", mode="pdf_access")
    assert text["access"] is None and text["summary"]["status"] == "no_match"

    raster_task = tools.discover(store, tmp_path / "raster.pdf")["task_id"]
    raster = tools.calibrate_region(store, raster_task, "P1", mode="pdf_access")
    assert raster["access"] is None and raster["summary"]["status"] == "raster_region"

    wiring_task = tools.discover(store, tmp_path / "wiring.pdf")["task_id"]
    wiring = tools.calibrate_region(store, wiring_task, "P1")
    assert wiring["records"] and {"module", "cable", "label"} <= set(wiring["records"][0])
    with pytest.raises(ValueError, match="Use mode"):
        tools.calibrate_region(store, wiring_task, "P1", mode="pdf_access_x")

    cad_task = tools.discover(store, tmp_path / "drawing.dxf")["task_id"]
    cad = tools.calibrate_region(store, cad_task, "L1")
    assert cad["records"] and cad["records"][0]["mode"] == "cad_polyline"
    with pytest.raises(ValueError, match="only for PDF pages"):
        tools.calibrate_region(store, cad_task, "L1", mode="pdf_access")


def test_direct_professional_mcp_pdf_access_is_read_only(tmp_path):
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    from _mcp_stdio import stdio_server_parameters

    _table_pdf(tmp_path / "table.pdf", [{"group": "UNIT9", "columns": [
        {"mppt": "MPPT1", "terminal": "2", "string": "01", "count": 12},
    ]}])

    async def exercise():
        server = stdio_server_parameters(tmp_path, "--professional")
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert "calibrate_region" in names and "calibrate_access" not in names
            found = await session.call_tool("discover", {"source": "table.pdf"})
            assert not found.is_error
            task = json.loads(found.content[0].text)["task_id"]
            task_dir = tmp_path / "runs" / task
            before = _snapshot(task_dir)
            response = await session.call_tool("calibrate_region", {
                "task_id": task, "unit_id": "P1", "mode": "pdf_access"})
            assert not response.is_error
            result = json.loads(response.content[0].text)
            assert result["mode"] == "pdf_access" and result["summary"]["rows"] == 1
            assert _snapshot(task_dir) == before
            bad = await session.call_tool("calibrate_region", {
                "task_id": task, "unit_id": "P1", "mode": "pdf_cad"})
            assert bad.is_error and _snapshot(task_dir) == before

    asyncio.run(exercise())


def test_pdf_access_reply_is_compact_and_crop_gaps_are_reported(tmp_path):
    sections = [
        {"group": f"UNIT{index}", "columns": [
            {"mppt": f"MPPT{column}", "terminal": str(column), "string": f"0{column}", "count": 10 + column}
            for column in range(1, 5)
        ]}
        for index in range(1, 9)
    ]
    _table_pdf(tmp_path / "table.pdf", sections)
    store = tools.TaskStore(tmp_path / "workspace")
    task = tools.discover(store, tmp_path / "table.pdf")["task_id"]
    unit_id = "P1"
    before = _snapshot(store.task_directory(task))
    result = tools.calibrate_region(store, task, unit_id, mode="pdf_access")
    assert _snapshot(store.task_directory(task)) == before
    assert result["access"] is not None and result["summary"]["rows"] == 32
    assert result["summary"]["unique_ids"] <= result["summary"]["rows"]
    assert result["summary"]["conflicting_ids"] <= result["summary"]["duplicate_ids"]
    assert "row" not in {record["kind"] for record in result["records"]}
    assert "group" in {record["kind"] for record in result["records"]}

    raw_size = 0
    offset = 0
    while True:
        page = tools.query_primitives(store, task, unit_id, "text", offset=offset, limit=200)
        raw_size += len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    compact_size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert compact_size < 30000 and compact_size * 4 < raw_size

    crop_bounds = [0.0, 0.0, 175.0, 200.0]
    crop = tools.calibrate_region(store, task, unit_id, bounds=crop_bounds, mode="pdf_access")
    assert crop["source_ref"]["bbox"] == crop_bounds
    assert crop["access"]["data_x_bounds_pt"] == [crop_bounds[0], crop_bounds[2]]
    assert crop["summary"]["rows"] < result["summary"]["rows"]
    assert crop["summary"]["unresolved"]["missing_mppt_cell_rows"] > 0
