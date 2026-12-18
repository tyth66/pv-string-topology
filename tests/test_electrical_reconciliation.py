from types import SimpleNamespace

import pytest

from pv_topology.extract.access.pdf_tables import read_page_access
from pv_topology.tools.cross_page import check_cross_page, consolidate_access_checks
from pv_topology.tools.validation import _reviewed_connections
from test_access_calibration import _table_pdf


@pytest.mark.parametrize("marker,count,populated,expected", [
    ("/", None, True, "unused"),
    ("备用", None, False, "unused"),
    ("/", "14", True, "unknown"),
    ("/", None, False, "unknown"),
    ("", None, True, "unknown"),
])
def test_terminal_usage_requires_evidence(tmp_path, marker, count, populated, expected):
    path = tmp_path / "table.pdf"
    columns = [dict(mppt="MPPT1", terminal="1", string="01" if populated else "/", count="14" if populated else None),
               dict(mppt="MPPT2", terminal="2", string=marker, count=count)]
    _table_pdf(path, [dict(group="AB12", columns=columns)])
    spec = dict(page=1, data_x_bounds_pt=[0, 280], row_tolerance_pt=1., column_tolerance_pt=3.)
    data = read_page_access(path, spec, "main", "P1-R1", None)
    first, second = data["terminal_inventory"]
    assert first["usage_status"] == ("used" if populated else "unknown")
    assert second["usage_status"] == expected
    if expected == "unused":
        assert second["usage_source_ref"]["bbox"] != second["source_ref"]["bbox"]
        assert second["usage_marker"] == marker
    spec["data_x_bounds_pt"][1] = 170
    clipped = read_page_access(path, spec, "main", "P1-R1", None)
    assert not any(t["terminal"] == "2" for t in clipped["terminal_inventory"])


def _paired_case():
    units = [dict(unit_id=f"P{i}", source_ref=dict(source_id="book", page=i)) for i in range(1, 4)]
    plan = SimpleNamespace(ledger=dict(units=units, decisions={}), pending=set())
    topology = dict(strings=[], connection_observations=[], summary={})
    labels, rows = [], []
    for i in (1, 2):
        code, mppt = f"AB12-0{i}", f"MPPT{i}"
        bbox = [10*i, 1, 10*i+5, 9]
        text = f"{code}-{mppt}-14"
        labels.append(dict(code=code, text=text, mppt=mppt, count=14, bbox=bbox))
        rows.append(dict(code="AB12-02", inverter_id="AB12", mppt=mppt, terminal=str(i), count=14,
                         bbox=bbox, positions=dict(mppt=[10*i, 1, 10*i+5, 3])))
        topology["strings"].append(dict(string_id=code, string_uid=code, label_text=text, module_count=14,
                                        declared_module_count=14, evidence_status={}))
        topology["connection_observations"].append(dict(
            string_id=code, string_uid=code, inverter_id="AB12", inverter_status="confirmed",
            terminal=None, terminal_status="unresolved", mppt=mppt if i == 1 else None,
            mppt_basis="label" if i == 1 else "access_table_conflict",
            mppt_status="confirmed" if i == 1 else "unresolved"))
    return plan, dict(P1=dict(labels=labels), P2=dict(labels=labels.copy()), P3=dict(labels=[], printed_rows=rows)), topology


def test_pair_confirms_only_mppt():
    plan, observations, topology = _paired_case()
    checks = []
    stats = check_cross_page(plan, observations, topology, checks)
    assert stats["cross_page"]["paired_code_conflicts"] == 1
    assert [i["candidate_terminals"] for i in checks] == [["1"], ["2"]]
    assert all({ref["page"] for ref in i["source_refs"]} == {1, 2, 3} for i in checks)
    updated = _reviewed_connections(topology, [dict(i, status="open") for i in checks])
    assert updated["summary"]["strings_with_mppt"] == 2
    assert updated["connection_observations"][1]["mppt_source_ref"]["page"] == 3
    assert [(r["mppt"], r["terminal"]) for r in updated["connection_observations"]] == [
        ("MPPT1", None), ("MPPT2", None)]
    conflict = dict(type="access_table_conflict", string_id="AB12-02", candidate_mppts=["MPPT1", "MPPT2"])
    extra = dict(conflict, candidate_mppts=["MPPT1", "MPPT3"])
    assert consolidate_access_checks(checks + [conflict, extra], topology) == checks + [extra]


@pytest.mark.parametrize("case", ["single", "different_book", "same_parent", "count", "corrected", "disagree"])
def test_unproven_pair_stays_open(case):
    plan, observations, topology = _paired_case()
    if case == "single":
        observations["P2"]["labels"].clear()
    elif case == "different_book":
        plan.ledger["units"][1]["source_ref"]["source_id"] = "other"
    elif case == "same_parent":
        observations["P3"]["printed_rows"][0]["mppt"] = "MPPT2"
    elif case == "count":
        topology["strings"][1]["module_count"] = 13
    elif case == "corrected":
        topology["connection_observations"][0]["access_row_correction_ids"] = ["change"]
    else:
        observations["P2"]["labels"][0] = dict(observations["P1"]["labels"][0], mppt="MPPT3")
    checks = []
    check_cross_page(plan, observations, topology, checks)
    assert len(checks) == 2
    assert all("confirmed_mppt" not in i and "candidate_terminals" not in i for i in checks)


def test_count_group_requires_matching_counts_and_located_routes():
    cell = dict(page=1, bbox=[1, 2, 3, 4])
    table = dict(type="access_table_count_conflict", string_id="S", candidate_counts=[14],
                 declared_count=None, traced_count=13, source_refs=[cell])
    routes = [dict(region_id=f"P{i}", seqnos=[1]) for i in (2, 3)]
    plans = [dict(type="pdf_plan_count", string_id="S", declared_count=14, traced_count=13,
                  route_source_ref=r, source_ref=dict(cell, page=i)) for i, r in enumerate(routes, 2)]
    checks = [plans[0], dict(type="other"), table, plans[1]]
    refs = [dict(r, bbox=[0, 0, 10, 10]) for r in routes]
    topology = dict(strings=[dict(string_id="S", source_refs=refs)])
    other, result = consolidate_access_checks(checks, topology)
    assert other == checks[1]
    assert result["reason"] == "plan_table_agree_trace_differs"
    assert len(result["source_refs"]) == 5
    assert result["traced_count"] == 13
    assert consolidate_access_checks(checks, dict(strings=[])) == checks
    plans[0]["declared_count"] = 15
    assert consolidate_access_checks(checks, topology) == checks


@pytest.mark.parametrize("states", [("used", "unused"), ("unused", "used")])
def test_conflicting_usage_is_order_independent(states):
    from pv_topology.contracts.devices import build_devices
    from pv_topology.contracts.drawing import Drawing

    ref = dict(unit_id="P1", page=1, bbox=[1, 2, 3, 4])
    scope = dict(units=[dict(unit_id="P1", source_ref=ref, signals={"bounds": [0, 0, 100, 100]})], decisions={})
    rows = [dict(inverter_id="A", mppt="MPPT1", terminal="7", usage_status=state, source_ref=ref)
            for state in states]
    manifest = dict(source=dict(terminal_inventory=rows))
    drawing = Drawing("job", None, scope, manifest)
    issues = []
    devices, _ = build_devices(dict(connection_observations=[]), manifest, {}, drawing,
                               lambda kind, target, *_: issues.append((kind, target["uid"])), {})
    terminal, = devices["terminals"]
    assert terminal["usage_status"] == "unknown"
    assert [kind for kind, uid in issues if uid == terminal["uid"]] == ["terminal_assignment_conflict"]


def test_grouped_count_review_requires_every_source_page(tmp_path):
    from pv_topology.tools.evidence import _validate_evidence
    from test_original_acceptance import booklet

    store, task, views = booklet(tmp_path, [("Q1-01", 3), ("Q1-01", 3)])
    ledger = store.read_artifact(task, "units")
    issue = dict(type="access_table_count_conflict", reason="plan_table_agree_trace_differs",
                 source_ref=views[0], source_refs=views)
    with pytest.raises(ValueError, match="cover"):
        _validate_evidence(ledger, dict(type="unresolved", checked_refs=views[:1]), issue)
    _validate_evidence(ledger, dict(type="unresolved", checked_refs=views), issue)
