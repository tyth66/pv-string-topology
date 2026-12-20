"""Exercise actual PDF paths, including zero-padded identifiers and table dividers."""

from types import SimpleNamespace

import pymupdf
import pytest

from pv_topology import tools
from pv_topology.extract.access.pdf_tables import read_page_access
from pv_topology.tools.cross_page import check_cross_page
from pv_topology.tools.reverse import _observe
from pv_topology.tools.survey import initialize_survey
from test_access_calibration import _table_pdf


def outlined_table(tmp_path, group="N01", serial="02"):
    native = tmp_path / "native.pdf"
    _table_pdf(native, [dict(group=group, columns=[
        dict(mppt="MPPT1", terminal="1", string=serial, count=14),
        dict(mppt="MPPT2", terminal="2", string="03", count=16),
    ])])
    path = tmp_path / "outline.pdf"
    with pymupdf.open(native) as doc, pymupdf.open("svg", doc[0].get_svg_image().encode()) as svg:
        path.write_bytes(svg.convert_to_pdf())
    return path


def test_outline_access_discovery_calibration_and_reverse(tmp_path):
    path = outlined_table(tmp_path)
    store = tools.TaskStore(tmp_path / "w")
    task = tools.discover(store, path)["task_id"]
    initialize_survey(store, task)
    unit = store.read_artifact(task, "units")
    assert unit["units"][0]["signals"]["word_count"] == 0
    assert unit["decisions"]["P1"]["roles"] == ["access"]
    result = tools.calibrate_region(store, task, "P1", mode="pdf_access")
    assert result["summary"]["complete_ids"] == 2
    table = read_page_access(path, dict(result["access"], page=1))
    assert [(r["string_id"], r["mppt"], r["terminal"], r["count"]) for r in table["rows"]] == [
        ("N01-02", "MPPT1", "1", 14), ("N01-03", "MPPT2", "2", 16)]
    row = table["rows"][0]
    assert row["source_ref"]["seqnos"] and row["source_ref"]["bbox"] != row["terminal_source_ref"]["bbox"]
    original = _observe(path, unit["units"])["P1"]
    assert [r["code"] for r in original["printed_rows"]] == ["N01-02", "N01-03"]


@pytest.mark.parametrize("case", ["match", "absent", "duplicate", "duplicate_plan", "wrong_terminal"])
def test_short_code_is_checked_against_original_access_column(case):
    plan = SimpleNamespace(ledger=dict(units=[dict(unit_id=k, source_ref={}) for k in ("wire", "table")],
                                       decisions={}), pending=set())
    code = "N01-02"
    label = dict(code=code, count=None, text=code, bbox=[1, 2, 3, 4])
    row = dict(code=code, inverter_id="N01", terminal="1", mppt="MPPT1", count=14,
               bbox=[10, 10, 20, 20], positions={})
    link = dict(string_uid="s", string_id=code, inverter_id="N01", mppt="MPPT1", terminal="1",
                inverter_status="confirmed", mppt_status="confirmed", terminal_status="confirmed")
    if case == "wrong_terminal":
        link["terminal"] = "2"
    rows = [] if case == "absent" else [row, row] if case == "duplicate" else [row]
    labels = [label, label] if case == "duplicate_plan" else [label]
    observed = dict(wire=dict(labels=labels), table=dict(labels=[], printed_rows=rows))
    work = dict(strings=[dict(string_uid="s", string_id=code)], connection_observations=[link])
    issues = []
    result = check_cross_page(plan, observed, work, issues)["cross_page"]
    if case == "absent":
        assert not issues and result["matched"] == 0
    elif case == "duplicate":
        assert issues[0]["reason"] == "duplicate_access_code"
    elif case == "duplicate_plan":
        assert result["matched"] == 0 and issues[0]["reason"] == "duplicate_plan_code"
    elif case == "wrong_terminal":
        assert issues[0]["type"] == "original_access_conflict" and issues[0]["field"] == "terminal"
    else:
        assert not issues and result["matched"] == 1


def test_boxed_groups_cross_pages_without_creating_connections():
    units = [dict(unit_id=f"P{page}", source_ref=dict(source_id="main", page=page)) for page in (1, 2)]
    plan = SimpleNamespace(ledger=dict(units=units, decisions={}), pending=set())
    marker = dict(code="N01", bbox=[10, 20, 30, 40])
    def short(code):
        return dict(code=code, count=None, text=code, bbox=[1, 2, 3, 4])
    observed = dict(P1=dict(labels=[], group_markers=[marker]),
                    P2=dict(labels=[short("N01-1"), short("N01-2"), short("N01-2")], group_markers=[marker]))
    work = dict(strings=[], connection_observations=[])
    def check():
        return check_cross_page(plan, observed, work, [])["cross_page"]
    assert check()["group_markers"] == [dict(group="N01", unique_labels=1, wiring="P2", reference="P1",
                                             boxes=[marker["bbox"], marker["bbox"]])]
    assert check()["matched"] == 0 and not work["connection_observations"]
    units.append(dict(unit_id="P3", source_ref=dict(source_id="main", page=3),
                      signals=dict(vector_title=dict(matched_wiring_page=2))))
    observed["P3"] = dict(labels=[], group_markers=[marker])
    assert check()["group_markers"][0]["reference"] == "P1"
    units[0]["source_ref"]["source_id"] = "other"
    assert not check().get("group_markers")
    units[0]["source_ref"]["source_id"] = "main"
    observed["P1"]["group_markers"].append(marker)
    assert not check().get("group_markers")


@pytest.mark.parametrize("group, serial, expected", [
    ("N01", "N01-03", "N01-03"), ("N01", "N02-03", None), ("N?1", "03", None), ("N01", "?", None),
])
def test_whole_cell_must_agree_with_inverter(tmp_path, group, serial, expected):
    path = outlined_table(tmp_path, group, serial)
    table = read_page_access(path, dict(page=1, data_x_bounds_pt=[0, 280],
                                       row_tolerance_pt=1, column_tolerance_pt=3))
    found = [r for r in table["rows"] if r.get("terminal") == "1"]
    if expected:
        assert found[0]["string_id"] == expected
        assert len(found[0]["source_ref"]["seqnos"]) == len(serial)
    else:
        assert not found and table["unresolved"]
        assert table["unresolved"][0]["source_ref"]["bbox"]
