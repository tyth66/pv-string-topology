"""Station numbering and review decisions must agree with the delivered connections."""

from collections import Counter

import pytest
pytest.importorskip("pydantic_settings")

from pv_agent.delivery import inspect_delivery
from pv_topology import tools
from test_minimal_pipeline import wiring_config, wiring_pdf


def station(tmp_path, pages):
    import pymupdf

    wiring_pdf(tmp_path / "source.pdf")
    with pymupdf.open(tmp_path / "source.pdf") as source, pymupdf.open() as book:
        for n in range(pages):
            book.insert_pdf(source)
            book[-1].insert_text((10, 17), f"INV{n+1}  MPPT1", fontsize=8)
        book.save(tmp_path / "book.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    units = [f"P{i+1}" for i in range(pages)]
    refs = {u: tools.view_unit(store, task, u)[1]["source_ref"] for u in units}
    tools.classify_units(store, task, {u: dict(decision="extract", roles=["wiring"], reason="array") for u in units})
    config = wiring_config()
    config["scope"]["regions"][0]["pages"] = list(range(1, pages+1))
    tools.extract(store, task, config)
    rows = store.read_artifact(task, "topology")["connection_observations"]
    assert len(rows) == pages
    corrections = [dict(type="electrical", region_id=r["region_id"], route_id=r["route_id"],
                        inverter_id=f"INV{r['source_ref']['page']}", mppt="MPPT1", basis="Printed connection",
                        source_ref=refs[r["source_ref"]["unit_id"]]) for r in rows]
    return store, task, corrections


def test_unmarked_terminal_survives_formal_delivery_without_a_review_task(tmp_path):
    store, task, changes = station(tmp_path, 1)
    result = tools.extract(store, task, dict(corrections=changes))
    assert result["status"] == "completed_with_unresolved"
    metrics = result["quality_metrics"]
    assert metrics["components"]["membership_supported"] == 2
    assert metrics["strings"]["path_and_label_supported"] == 1
    assert metrics["connections"]["terminal"] == {"unresolved": 1}
    assert result["relations"]["terminal"] == {"unresolved": 1}
    assert result["open_issues"] == result["review"]["groups"] == 0
    review = inspect_delivery(store, task, 1, "Checked the wiring sheet", dict(tool="extract", model="test", rules=1))
    assert not review.problems, review.problems
    snapshot = review.delivery.snapshot
    assert snapshot.report["status"] == "completed_with_unresolved"
    link, = snapshot.topology["relations"]["string_connections"]
    assert link["terminal"]["target_uid"] is None and link["terminal"]["status"] == "unresolved"
    assert not snapshot.topology["terminals"]
    gap, = snapshot.issues["issues"]
    assert (gap["target_uid"], gap["field"], gap["status"]) == (link["uid"], "terminal", "unresolved")


def test_printed_number_can_repeat_only_under_distinct_confirmed_inverters(tmp_path):
    store, task, changes = station(tmp_path, 3)
    original = store.read_artifact(task, "topology")
    assert any(i["type"] == "repeated_string" for i in original["unresolved"])
    tools.extract(store, task, dict(corrections=changes))
    topology = store.read_artifact(task, "topology")
    assert not {"repeated_string", "code_conflict"} & {i["type"] for i in topology["unresolved"]}
    assert {r["string_uid"]: r["module_uids"] for r in topology["relations"]["series"]} == {
        r["string_uid"]: r["module_uids"] for r in original["relations"]["series"]}
    tools.extract(store, task, dict(corrections=[dict(changes[1], inverter_id="INV1", mppt="MPPT2")]))
    issues = store.read_artifact(task, "issues")["issues"]
    conflicts = [i for i in issues if i["type"] == "code_conflict"]
    assert {i["source_ref"]["page"] for i in conflicts} == {1, 2}
    assert all(i["status"] == "open" for i in conflicts)
    groups = tools.read_artifact(store, task, "review_groups")["groups"]
    collision, = [g for g in groups if "code_conflict" in g["cause_keys"]]
    assert {m["issue_id"] for m in collision["members"]} == {i["issue_id"] for i in conflicts}
    tools.extract(store, task, dict(corrections=[dict(changes[1], status="inferred")]))
    assert "repeated_string" in {i["type"] for i in store.read_artifact(task, "issues")["issues"]}


@pytest.mark.parametrize("kind", ["inferred", "confirmed", "explicit_unknown"])
def test_terminal_evidence_keeps_the_review_contract(tmp_path, kind):
    store, task, changes = station(tmp_path, 1)
    change = dict(changes[0], terminal="PV1")
    if kind == "inferred":
        change.update(status="inferred")
    if kind == "explicit_unknown":
        change.update(terminal=None)
    result = tools.extract(store, task, dict(corrections=[change]))
    types = Counter(i["type"] for i in store.read_artifact(task, "issues")["issues"])
    if kind == "confirmed":
        assert result["status"] == "completed" and not types
    else:
        assert types["inferred_terminal" if kind == "inferred" else "missing_terminal"] == 1


def test_missing_mppt_groups_only_independent_paths_under_the_same_device_and_page():
    from pv_topology.tools.review import _tile_specs
    from pv_topology.workflow.review import build_review_groups

    items = []
    for index, (unit, inv) in enumerate([("P1", "a"), ("P1", "a"), ("P2", "a"), ("P1", "b"), ("P1", "a")]):
        x = index * 50
        ref = dict(source_id="main", unit_id=unit, coordinate_frame="pdf_display_pt", bbox=[x, 10, x+5, 15])
        items.append(dict(type="missing_mppt", issue_id=str(index), status="open", can_defer=True,
                          string_id=f"S{index}", inverter_id="INV", inverter_uid=inv, source_ref=ref,
                          inverter_source_ref=dict(ref, bbox=[10, 60, 25, 70])))
    items.append(dict(type="original_path_review", issue_id="path", string_id="S4", status="open", can_defer=True))
    groups = build_review_groups(dict(issues=items))["groups"]
    assert len(groups) == 4
    pair, = [g for g in groups if {m["issue_id"] for m in g["members"]} == {"0", "1"}]
    assert "INV" in pair["title"] and "2" in pair["title"]
    tile, = _tile_specs({i["issue_id"]: i for i in items}, [(pair["review_group_id"], pair)], {}, {})
    assert tile["issue_ids"] == ["0", "1"] and tile["bbox"][2] >= 55 and tile["bbox"][3] >= 70


def test_same_sheet_review_retires_only_when_the_whole_local_group_has_owners(tmp_path):
    from pv_topology.tools.validation import _scope_reviews

    store, task, changes = station(tmp_path, 2)
    tools.extract(store, task, dict(corrections=changes))
    work = store.read_artifact(task, "topology")
    public = store.stations[task][1].topology
    plan = tools.prepare_plan(store, task)
    for s in work["strings"]:
        s["source_ref"]["unit_id"] = "P1"
    duplicates = [dict(type="duplicate_label", status="open", string_id=s["string_id"],
                       original_string_id="Q1-01", source_ref=s["source_ref"]) for s in work["strings"]]
    issues = dict(issues=duplicates, open=2, unresolved=0)
    _scope_reviews(plan, store.read_artifact(task, "manifest"), work, issues, public)
    assert not issues["issues"]
    public["relations"]["string_connections"][0]["inverter"].update(status="unresolved", target_uid=None)
    issues = dict(issues=duplicates, open=2, unresolved=0)
    _scope_reviews(plan, store.read_artifact(task, "manifest"), work, issues, public)
    assert issues["open"] == 2


@pytest.mark.parametrize("signal", ["table", "role", "candidate", "existing_review", "other_terminal", "unexplained", "columns"])
def test_unmarked_rule_cannot_hide_access_evidence_or_reviewed_candidates(signal):
    from types import SimpleNamespace
    from pv_topology.tools.validation import _scope_reviews

    plan = SimpleNamespace(regions=[], ledger=dict(decisions={"P1": dict(roles=["wiring"])}))
    manifest = {}
    row = dict(string_id="S", string_uid="s", terminal=None, terminal_basis="access_assignment",
               source_ref=dict(unit_id="P1"))
    work = dict(strings=[row], connection_observations=[row])
    link = dict(string_uid="s", inverter=dict(target_uid="i"), mppt=dict(target_uid="m"), terminal=dict(candidates=[]))
    public = dict(terminals=[], relations=dict(string_connections=[link]))
    issue = dict(type="missing_terminal", status="open", string_id=row["string_id"])
    issues = dict(issues=[issue], open=1, unresolved=0)
    if signal == "table":
        manifest["access_rows"] = [{"terminal": "PV1"}]
    elif signal == "role":
        plan.ledger["decisions"]["P1"]["roles"].append("access")
    elif signal == "candidate":
        row["terminal_candidates"] = ["PV1"]
    elif signal == "existing_review":
        issue.update(status="unresolved", candidate_terminals=["PV1"])
        issues.update(open=0, unresolved=1)
    elif signal == "other_terminal":
        public["terminals"].append(dict(uid="other"))
    elif signal == "unexplained":
        issues["issues"].append(dict(type="unexplained_access", status="open"))
        issues["open"] += 1
    scoped = _scope_reviews(plan, manifest, work, issues, public, access_columns=int(signal == "columns"))
    assert issue in issues["issues"]
    assert not scoped["connection_observations"][0].get("terminal_unmarked")

def test_station_export_preserves_local_numbers_and_station_unique_codes(tmp_path):
    store, task, changes = station(tmp_path, 3)
    tools.extract(store, task, dict(corrections=changes))
    refs = {c["source_ref"]["page"]: c["source_ref"] for c in changes}
    issues = store.read_artifact(task, "issues")["issues"]
    assert Counter(i["type"] for i in issues) == {"registration_unresolved": 3}
    decisions = [dict(type="unresolved", issue_id=i["issue_id"], reason="No registration controls",
                      checked_refs=[refs[i["source_ref"]["page"]]]) for i in issues]
    tools.extract(store, task, dict(corrections=decisions))
    review = inspect_delivery(store, task, 3, "Reviewed original sheets", dict(tool="extract", model="test", rules=1))
    assert not review.problems, review.problems
    snapshot = review.delivery.snapshot
    assert len({s["code"] for s in snapshot.topology["strings"]}) == 3
    assert {s["original_code"] for s in snapshot.topology["strings"]} == {"Q1-01"}
    assert len({m["code"] for m in snapshot.topology["modules"]}) == 6
    assert len({c["inverter"]["target_uid"] for c in snapshot.topology["relations"]["string_connections"]}) == 3


def test_verified_membership_alone_needs_no_agent_even_with_all_devices_known(tmp_path):
    from pv_topology.contracts.integrity import validate_references

    store, task, changes = station(tmp_path, 1)
    row, = store.read_artifact(task, "topology")["strings"]
    route = dict(type="route", region_id=row["region_id"], route_id=row["route_id"],
                 member_ids=row["member_ids"], basis="Only group membership is recorded.")
    result = tools.extract(store, task, dict(corrections=[route, dict(changes[0], terminal="PV1")]))
    assert result["status"] == "completed_with_unresolved"
    assert result["open_issues"] == result["unresolved_issues"] == result["review"]["groups"] == 0
    review = inspect_delivery(store, task, 1, "Members only", dict(tool="extract", model="test", rules=1))
    assert not review.problems, review.problems
    snapshot = review.delivery.snapshot
    gap, = snapshot.issues["issues"]
    assert gap["type"] == "series_order_unresolved"
    series, = snapshot.topology["relations"]["series"]
    assert series["membership_reverse_status"] == "supported"
    series["membership_reverse_status"] = "insufficient"
    with pytest.raises(ValueError, match="Reverse check"):
        validate_references(snapshot.bodies())
