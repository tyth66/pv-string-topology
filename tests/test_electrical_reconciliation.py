from types import SimpleNamespace

import pytest

from pv_topology.extract.access.pdf_tables import read_page_access
from pv_topology.tools.cross_page import check_cross_page, consolidate_access_checks
from pv_topology.tools.review import measured_access_disputes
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


@pytest.mark.parametrize("change", ["none", "terminal", "other_mppt", "same_field", "wrong_column",
                                    "extra", "one_view", "other_gap", "unrelated", "duplicate_id"])
def test_automatic_review_keeps_only_a_proven_pair_of_missing_and_duplicate_codes(change):
    plan, observations, work = _paired_case()
    checks = []
    report = check_cross_page(plan, observations, work, checks)
    for issue in checks:
        issue.update(status="open", can_defer=True, issue_id=issue["string_id"])
    topology = _reviewed_connections(work, checks)
    topology["unresolved"] = checks
    links = topology["connection_observations"]
    proofs = {c["string_id"]: dict(units=["P1", "P2"], mppt=c["mppt"], count=14, traced_count=14)
              for c in links}
    report.update(verified_access_views=proofs, access_conflicts=0, unexplained_access_cells=0,
                  access_labels_matched=2, access_fields_unverified=1, unverified_access_fields={"AB12-01": ["mppt"]})
    problems = [dict(reason="access_row_missing", string_id="AB12-01"),
                dict(reason="access_table_conflict", string_id="AB12-02", candidate_mppts=["MPPT1", "MPPT2"]),
                dict(reason="access_table_conflict", string_id="AB12-02", candidate_terminals=["1", "2"])]
    if change == "terminal":
        links[0].update(terminal="1", terminal_status="confirmed")
    elif change == "other_mppt":
        links[1]["mppt"] = "MPPT3"
    elif change == "same_field":
        problems[2] = problems[1]
    elif change == "wrong_column":
        problems[2]["candidate_terminals"] = ["1", "3"]
    elif change == "extra":
        problems.append(dict(reason="missing_label", string_id="AB12-01"))
    elif change == "one_view":
        proofs["AB12-01"]["units"].pop()
    elif change == "other_gap":
        report["unverified_access_fields"] = {"AB12-02": ["terminal"]}
    elif change == "unrelated":
        checks[1]["related_code"] = "AB12-03"
    elif change == "duplicate_id":
        checks[1]["issue_id"] = checks[0]["issue_id"]
    reasons = measured_access_disputes(topology, report, problems)
    if change == "none":
        assert set(reasons) == set(proofs) and all("端子归属未决" in text for text in reasons.values())
        assert all(link["terminal"] is None for link in links)
    else:
        assert reasons == {}


@pytest.mark.parametrize("change", ["none", "different_pair", "one_disjoint", "one_repeated", "same_delta",
                                    "different_count", "wrong_table", "extra", "unmeasured", "unknown_column"])
def test_automatic_count_review_needs_two_adjacent_traces_and_consistent_raw_counts(change):
    issues, problems, proofs, links = [], [], {}, []
    for index, count in enumerate((11, 13)):
        code = f"Z-{index}"
        proofs[code] = dict(units=["P2", "P4"], mppt="M1", count=12, traced_count=count)
        links.append(dict(string_id=code, mppt="M1", inverter_id="Z", inverter_status="confirmed",
                          mppt_status="confirmed", terminal_status="confirmed", terminal=str(index)))
        refs = []
        for page in (2, 4):
            ref = dict(unit_id=f"P{page}", page=page, region_id=f"P{page}-R1", coordinate_frame="pdf_display_pt",
                       bbox=[5, 10*index, 30, 10*index+10])
            refs.append(ref)
            problems.append(dict(reason="pdf_plan_count", string_id=code, declared_count=12, traced_count=count,
                                 source_ref=ref, route_source_ref=dict(ref)))
        problems.append(dict(reason="access_table_count_conflict", string_id=code, candidate_counts=[12],
                             traced_count=count))
        issues.append(dict(status="open", can_defer=True, issue_id=code, string_id=code, region_id="P3-R1",
                           source_refs=refs, candidate_counts=[12], declared_count=12, traced_count=count,
                           type="access_table_count_conflict", reason="plan_table_agree_trace_differs"))
    report = dict(verified_access_views=proofs, access_conflicts=0, unexplained_access_cells=0, access_fields_unverified=0,
                  access_labels_matched=2, cross_page=dict(codes=2, columns=2, matched=2))
    if change == "different_pair":
        links[1]["inverter_id"] = "W"
    elif change == "one_disjoint":
        problems[0]["route_source_ref"]["bbox"] = [100, 5, 140, 45]
    elif change == "one_repeated":
        problems[1] = problems[0]
    elif change == "same_delta":
        issues[1]["traced_count"] = 11
    elif change == "different_count":
        problems[1]["traced_count"] = 10
    elif change == "wrong_table":
        problems[2]["candidate_counts"] = [13]
    elif change == "extra":
        problems.append(dict(reason="missing_label", string_id="Z-1"))
    elif change == "unmeasured":
        proofs["Z-0"]["traced_count"] = 12
    elif change == "unknown_column":
        report["unexplained_access_cells"] = 1
    reasons = measured_access_disputes(dict(unresolved=issues, connection_observations=links), report, problems)
    if change == "none":
        assert set(reasons) == set(proofs) and "11 块" in reasons["Z-0"] and "13 块" in reasons["Z-1"]
    else:
        assert reasons == {}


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
