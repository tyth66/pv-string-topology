from dataclasses import replace
from pathlib import Path

import ezdxf

from pv_topology.engineering import cad, cad_access


def _line(model, a, b):
    model.add_line(a, b)


def _access_table(
    model,
    *,
    x0=0.0,
    y0=0.0,
    inverter="INV7",
    terminal=False,
    drop_header=None,
    spill_first_mppt=False,
    first_count=17,
):
    xs = [0, 1.5, 4, 6.5, 8.5, 10.5, 13] if terminal else [0, 2, 5, 8, 10, 13]
    xs = [x0 + value for value in xs]
    top, header_bottom = y0 + 12, y0 + 9
    boundaries = [top, header_bottom, y0 + 6, y0 + 3, y0, y0 - 3]
    for x in xs:
        _line(model, (x, boundaries[-1]), (x, top))
    for y in (top, header_bottom, y0 + 3, boundaries[-1]):
        _line(model, (xs[0], y), (xs[-1], y))
    # MPPT is merged across rows 1-2 and rows 3-4.
    for y in (y0 + 6, y0):
        _line(model, (xs[0], y), (xs[2], y))
        _line(model, (xs[3], y), (xs[-1], y))

    fields = ["sequence", "string", "mppt"]
    headers = [("序号", "sequence"), ("组串编号", "string"), ("MPPT", "mppt")]
    if terminal:
        fields.append("terminal")
        headers.append(("端子编号", "terminal"))
    fields.extend(["capacity", "count"])
    headers.extend([("容 量", None), ("组串数量", "count")])
    for index, (label, field) in enumerate(headers):
        if field == drop_header:
            continue
        center = (xs[index] + xs[index + 1]) / 2
        model.add_text(label, dxfattribs={"insert": (center, y0 + 10.2), "height": 0.7})
    model.add_text(
        f"{inverter}逆变器接入组串参数",
        dxfattribs={"insert": (xs[0], top + 1.5), "height": 0.7},
    )

    def put(field, row, value):
        index = fields.index(field)
        center = (xs[index] + xs[index + 1]) / 2
        row_y = [y0 + 7.5, y0 + 4.5, y0 + 1.5, y0 - 1.5][row]
        model.add_text(value, dxfattribs={"insert": (center, row_y), "height": 0.6})

    put("mppt", 0, "MPPT1")
    put("mppt", 2, "MPPT2")
    if spill_first_mppt:
        # Move the printed value outside its merged cell; it must not spill into a row.
        mppt_entities = [e for e in model.query("TEXT") if e.dxf.text == "MPPT1"]
        mppt_entities[-1].dxf.insert = ((xs[2] + xs[3]) / 2, y0 - 12)
    for row in range(4):
        put("sequence", row, str(row + 1))
        put("string", row, f"{inverter}-{row + 1:02d}")
        put("count", row, f"{[first_count, 16, 17, 16][row]}块/串")
        if terminal:
            put("terminal", row, str(row + 1))


def _scene(tmp_path: Path, *builders):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    for builder in builders:
        builder(model)
    path = tmp_path / "access.dxf"
    doc.saveas(path)
    return cad.load_scene(path)


def test_native_table_verifies_fields_without_turning_business_sequence_into_terminal(tmp_path: Path):
    scene = _scene(tmp_path, _access_table)
    observation = cad_access.observe_access(scene)
    table, = observation.tables
    assert table.inverter == "INV7"
    assert table.headers["sequence"] == "序号"
    assert table.headers["string"] == "组串编号"
    assert table.headers["mppt"] == "MPPT"
    assert table.headers["count"] == "组串数量"
    rows = {row.code: row for row in table.rows if row.code}
    assert list(rows) == ["INV7-01", "INV7-02", "INV7-03", "INV7-04"]
    assert rows["INV7-01"].mppt == rows["INV7-02"].mppt == "MPPT1"
    assert rows["INV7-03"].mppt == rows["INV7-04"].mppt == "MPPT2"
    assert [rows[f"INV7-{i:02d}"].count for i in range(1, 5)] == [17, 16, 17, 16]
    assert all(row.terminal == "" for row in rows.values())
    assert all(row.order is None and row.order_status != "supported" for row in rows.values())
    assert "no_terminal_column" in table.issues
    assert table.evidence["entity_ids"]
    assert cad_access.active_row_ranks(table) == {code: rank for rank, code in enumerate(rows, 1)}


def test_active_ranks_require_a_complete_numbered_grid_and_skip_only_unlabelled_rows(tmp_path):
    table, = cad_access.observe_access(_scene(tmp_path, _access_table)).tables
    a, b, c, d = table.rows
    blank = replace(b, code="", count=None)
    table = replace(table, rows=[a, blank, replace(c, code=b.code), replace(d, code=c.code)])
    assert cad_access.active_row_ranks(table) == {a.code: 1, b.code: 2, c.code: 3}
    for invalid in [replace(blank, count=3), replace(blank, sequence="1"), replace(blank, code=a.code)]:
        assert not cad_access.active_row_ranks(replace(table, rows=[a, invalid, *table.rows[2:]]))
    assert not cad_access.active_row_ranks(replace(table, rows=[a, blank, c, d]))
    assert not cad_access.active_row_ranks(replace(table, rows=[a, replace(b, terminal="2")]))


def test_missing_required_header_prevents_any_row_observation(tmp_path: Path):
    scene = _scene(tmp_path, lambda model: _access_table(model, drop_header="mppt"))
    observation = cad_access.observe_access(scene)
    assert not observation.tables
    assert any(item["reason"] == "missing_header" for item in observation.unresolved)


def test_merged_cell_text_outside_its_grid_never_spills_to_rows(tmp_path: Path):
    scene = _scene(tmp_path, lambda model: _access_table(model, spill_first_mppt=True))
    observation = cad_access.observe_access(scene)
    table, = observation.tables
    rows = {row.code: row for row in table.rows if row.code}
    assert rows["INV7-01"].mppt == ""
    assert rows["INV7-02"].mppt == ""
    assert "missing_mppt" in rows["INV7-01"].issues
    assert all(row.order_status != "supported" for row in rows.values())


def test_explicit_terminal_column_is_the_only_source_of_connection_order(tmp_path: Path):
    scene = _scene(tmp_path, lambda model: _access_table(model, terminal=True))
    observation = cad_access.observe_access(scene)
    table, = observation.tables
    rows = {row.code: row for row in table.rows if row.code}
    assert [rows[f"INV7-{i:02d}"].terminal for i in range(1, 5)] == ["1", "2", "3", "4"]
    assert [rows[f"INV7-{i:02d}"].order for i in range(1, 5)] == [1, 2, 3, 4]
    assert all(row.order_status == "supported" for row in rows.values())


def test_two_different_tables_with_same_inverter_name_are_conflicts(tmp_path: Path):
    scene = _scene(
        tmp_path,
        lambda model: _access_table(model, y0=0, first_count=17),
        lambda model: _access_table(model, y0=-25, first_count=16),
    )
    observation = cad_access.observe_access(scene)
    assert len(observation.tables) == 2
    assert all(table.status == "conflict" for table in observation.tables)
    assert any(item["reason"] == "duplicate_inverter_table" for item in observation.unresolved)


def test_repeated_view_of_one_physical_table_is_not_duplicate_evidence(tmp_path: Path):
    doc = ezdxf.new("R2010")
    _access_table(doc.modelspace())
    sheet = doc.layouts.get("Layout1")
    sheet.add_viewport(center=(10, 10), size=(30, 25), view_center_point=(6, 5), view_height=30, status=1)
    sheet.add_viewport(center=(50, 10), size=(30, 25), view_center_point=(6, 5), view_height=30, status=1)
    path = tmp_path / "views.dxf"
    doc.saveas(path)

    observation = cad_access.observe_access(cad.load_scene(path, "Layout1"))
    assert len(observation.tables) == 1
    assert observation.tables[0].status == "supported"
    assert len(observation.tables[0].views) == 2
