"""Cross-string corrections must be supported by independent drawing paths."""

from copy import deepcopy

import pymupdf
import pytest

from pv_topology import tools
from pv_topology.workflow import repair, review
from test_auto_repair import two_string_manifest, two_string_pdf, view_and_classify


@pytest.fixture
def station(tmp_path):
    two_string_pdf(tmp_path / "arrays.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "arrays.pdf")["task_id"]
    view_and_classify(store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
    manifest = two_string_manifest()
    left, right = manifest["routes"]
    left["ordered_module_ids"] = ["R0M0", "R0M1"]
    right["ordered_module_ids"] = ["R0M2", "R1M0", "R1M1", "R1M2"]
    return store, task, {"mode": "manual_pdf", "manifest": manifest}


def artifacts(store, task):
    return {key: store.read_artifact(task, key) for key in ("topology", "manifest", "issues", "result")}


def test_single_transfer_is_atomic_replayable_and_rejectable(station):
    store, task, config = station
    tools.extract(store, task, {**config, "auto_repair": {"disable": True}})
    before = artifacts(store, task)
    result = tools.extract(store, task, config)
    summary = result["automatic_repairs"]
    assert summary["generated"] == summary["accepted"] == 1
    record, = summary["records"]
    assert record["rule"] == "local_membership_from_original_paths"
    changes = store.read_artifact(task, "corrections")["corrections"]
    assert len(changes) == 2
    assert all(c["auto_repair"]["repair_id"] == record["repair_id"] for c in changes)
    assert len(changes[0]["auto_repair"]["evidence_refs"]) >= 2
    fixed = artifacts(store, task)
    topology = fixed["topology"]
    assert topology["modules"]["R0M2"]["string_id"] == "Q1-01"
    assert [s["member_ids"] for s in topology["strings"]] == [
        ["R0M0", "R0M1", "R0M2"], ["R1M0", "R1M1", "R1M2"]]
    assert result["reverse_check"]["supported"] == 2
    assert result["open_issues"] == before["result"]["open_issues"] - 4
    for use_cache in (True, False):
        assert not tools.extract(store, task, config, use_cache=use_cache)["automatic_repairs"]["generated"]
        assert artifacts(store, task) == fixed
    reject = {"reject": [{"repair_id": record["repair_id"], "reason": "复核原始组串边界"}]}
    tools.extract(store, task, {**config, "auto_repair": reject})
    assert store.read_artifact(task, "corrections")["corrections"] == []
    assert tools.extract(store, task, config)["automatic_repairs"]["skipped"] == 1
    assert artifacts(store, task) == before


def test_counts_alone_do_not_justify_moving_a_module(station):
    store, task, config = station
    for n, route in enumerate(config["manifest"]["routes"]):
        route["ordered_module_ids"] = [f"R{n}M{i}" for i in range(3)]
        config["manifest"]["labels"][n]["expected_count"] = 2 + n * 2
    result = tools.extract(store, task, config)
    assert result["automatic_repairs"]["generated"] == 0
    assert store.read_artifact(task, "topology")["modules"]["R0M2"]["string_id"] == "Q1-01"


def test_equal_counts_with_exchanged_endpoints_use_original_paths(station):
    store, task, config = station
    left, right = config["manifest"]["routes"]
    left["ordered_module_ids"].append("R1M2")
    right["ordered_module_ids"] = ["R1M0", "R1M1", "R0M2"]
    result = tools.extract(store, task, config)
    assert result["automatic_repairs"]["accepted"] == 1
    topology = store.read_artifact(task, "topology")
    assert topology["modules"]["R0M2"]["string_id"] == "Q1-01"
    assert topology["modules"]["R1M2"]["string_id"] == "Q2-01"


def test_competing_paths_or_protected_targets_keep_whole_group_unchanged(station):
    store, task, config = station
    tools.extract(store, task, {**config, "auto_repair": {"disable": True}})
    plan = tools.prepare_plan(store, task)
    base = artifacts(store, task)
    row = base["topology"]["strings"][0]
    for kind in ("label", "route"):
        plan.changes = [dict(type=kind, region_id=row["region_id"], route_id=row["route_id"])]
        assert not repair.repair_candidates(plan, base)
    plan.changes = []
    branch = deepcopy(base)
    branch["topology"]["original_paths"][0]["edges"].append(["R0M1", "R1M0"])
    cycle = deepcopy(base)
    cycle["topology"]["original_paths"][0]["edges"].append(["R0M2", "R0M0"])
    gap = deepcopy(base)
    gap["topology"]["original_paths"][1]["edges"].pop()
    counts = deepcopy(base)
    counts["manifest"]["labels"][0]["count_claims"] = [{"count": 3}, {"count": 4}]
    resolved = deepcopy(base)
    next(i for i in resolved["issues"]["issues"] if i["type"] == "original_path_boundary")["status"] = "unresolved"
    for case in (branch, cycle, gap, counts, resolved):
        assert not repair.repair_candidates(plan, case)


def test_acceptance_rechecks_module_owner_series_and_complete_group(station):
    store, task, config = station
    tools.extract(store, task, {**config, "auto_repair": {"disable": True}})
    plan = tools.prepare_plan(store, task)
    base = artifacts(store, task)
    spec, = repair.repair_candidates(plan, base)
    tools.extract(store, task, config)
    fixed = artifacts(store, task)
    assert repair.admissible(base, fixed, spec)[0]
    assert not repair.admissible(base, fixed, {**spec, "targets": spec["targets"][:1]})[0]
    assert not repair.admissible(base, fixed, {**spec, "corrections": spec["corrections"][:1]})[0]
    wrong_owner = deepcopy(fixed)
    wrong_owner["topology"]["modules"]["R0M2"]["string_id"] = "Q2-01"
    wrong_member = deepcopy(fixed)
    wrong_member["topology"]["strings"][0]["member_ids"][2] = "R1M1"
    wrong_series = deepcopy(fixed)
    wrong_series["topology"]["relations"]["series"][0]["module_uids"].pop()
    wrong_connection = deepcopy(fixed)
    wrong_connection["topology"]["relations"]["string_connections"][0]["mppt"]["target_uid"] = "unrelated"
    for case in (wrong_owner, wrong_member, wrong_series, wrong_connection):
        assert not repair.admissible(base, case, spec)[0]


def test_unrepaired_boundary_shows_only_transitions_in_local_evidence(station):
    store, task, config = station
    tools.extract(store, task, {**config, "auto_repair": {"disable": True}})
    groups = review.build_review_groups(store.read_artifact(task, "issues"))["groups"]
    group = next(g for g in groups if any(m["type"] == "original_path_boundary" for m in g["members"]))
    response = tools.review_evidence(store, task, [group["review_group_id"]])
    issue = next(i for i in response["meta"]["groups"][0]["issues"] if i["type"] == "original_path_boundary")
    assert issue["ownership_boundaries"] == [{"module_ids": ["R0M1", "R0M2"], "current_strings": ["Q1-01", "Q2-01"]}]


def test_two_independent_transfers_are_accepted_together(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=560, height=90)
        for n in range(4):
            for x in range(32 + 130 * n, 90 + 130 * n, 28):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25 + 130 * n, 45), (116 + 130 * n, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34 + 130 * n, 41), f"Q{n + 1}-01(3)", fontsize=8)
        doc.save(tmp_path / "four.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "four.pdf")["task_id"]
    view_and_classify(store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
    manifest = {"inventory": {"type": "explicit", "modules": []}, "routes": [], "labels": []}
    for n in range(4):
        mids = [f"R{n}M{i}" for i in range(3)]
        for i, mid in enumerate(mids):
            x = 32 + 130 * n + 28 * i
            manifest["inventory"]["modules"].append({"module_id": mid, "bbox": [x, 40, x + 20, 50]})
        sid = f"Q{n + 1}-01"
        ids = [f"R{n - 1}M2", *mids] if n % 2 else mids[:2]
        manifest["routes"].append(dict(string_id=sid, status="traced", ordered_module_ids=ids))
        manifest["labels"].append(dict(string_id=sid, label_text=f"{sid}(3)", expected_count=3))
    result = tools.extract(store, task, {"mode": "manual_pdf", "manifest": manifest})
    summary = result["automatic_repairs"]
    assert summary["generated"] == 2 and summary["combined_evaluations"] == 1 and summary["accepted"] == 1
    assert summary["evaluated"] == 0 and result["reverse_check"]["supported"] == 4
    first, second = summary["records"][0]["component_repair_ids"]
    tools.extract(store, task, {"auto_repair": {"reject": [{"repair_id": first, "reason": "复核第一组"}]}})
    remaining = store.read_artifact(task, "corrections")["corrections"]
    assert len(remaining) == 2 and all(c["auto_repair"]["repair_id"] == second for c in remaining)


def test_unmeasured_other_page_does_not_block_verified_membership(tmp_path, monkeypatch):
    from pv_topology.tools import extraction
    from test_minimal_pipeline import wiring_config

    two_string_pdf(tmp_path / "arrays.pdf")
    with pymupdf.open(tmp_path / "arrays.pdf") as doc:
        doc.new_page()
        doc.save(tmp_path / "book.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    view_and_classify(store, task, {uid: {"roles": ["wiring"], "decision": "extract"} for uid in ("P1", "P2")})
    config = wiring_config()
    config["parameters"]["view"]["label"]["id_pattern"] = r"(Q\d-\d+)\((\d+)\)"
    run = extraction.run_regions

    def misassigned(*args, **kwargs):
        kwargs["reuse_records"] = {"P2-R1": {"status": "needs_correction", "error": "Review crosshatched outlines."}}
        obs = run(*args, **kwargs)
        left, right = obs.manifests[0]["routes"]
        right["ordered_module_ids"].insert(0, left["ordered_module_ids"].pop())
        return obs

    monkeypatch.setattr(extraction, "run_regions", misassigned)
    tools.extract(store, task, {**config, "auto_repair": {"disable": True}})
    before = artifacts(store, task)
    assert any(i["type"] == "no_calibration" and i["unit_id"] == "P2" for i in before["issues"]["issues"])
    result = tools.extract(store, task, config)
    assert result["automatic_repairs"]["accepted"] == 1
    after = artifacts(store, task)
    assert result["status"] == "needs_correction"
    assert result["reverse_check"]["supported"] == 2
    assert "relations" not in after["topology"] and "devices" not in after["topology"]
    assert any(i["type"] == "no_calibration" and i["unit_id"] == "P2" for i in after["issues"]["issues"])
    assert not tools.extract(store, task, config)["automatic_repairs"]["generated"]


@pytest.mark.parametrize("case", ["same_page", "changed_gap", "failed", "gap_removed", "path_gap",
                                  "missing_target", "mixed", "complete_base"])
def test_local_comparison_keeps_station_and_source_gates(case):
    regions = {"A": dict(unit_id="P1", status="done"),
               "B": dict(unit_id="P2", status="needs_correction")}
    gap = dict(type="no_calibration", unit_id="P2", region_id="B", issue_id="review-B")
    spec = dict(rule=repair.LOCAL_MEMBERSHIP_RULE, targets=[dict(region_id="A")])
    base = dict(topology={}, result=dict(status="needs_correction", region_results=regions),
                issues=dict(issues=[gap]))
    candidate = deepcopy(base)
    if case == "same_page":
        for a in (base, candidate):
            a["result"]["region_results"]["B"]["unit_id"] = "P1"
            a["issues"]["issues"][0]["unit_id"] = "P1"
    elif case == "changed_gap":
        candidate["issues"]["issues"][0]["issue_id"] = "different-B"
    elif case == "failed":
        candidate["result"]["status"] = "failed"
    elif case == "gap_removed":
        candidate["issues"]["issues"].clear()
    elif case == "path_gap":
        candidate["issues"]["issues"].append({"type": "path_gap"})
    elif case == "missing_target":
        spec["targets"][0]["region_id"] = "unknown"
    elif case == "mixed":
        spec["components"] = [dict(rule=repair.LOCAL_MEMBERSHIP_RULE), dict(rule=repair.ACCESS_COLUMN_RULE)]
    elif case == "complete_base":
        base["topology"].update(relations={"series": []}, devices={})
    assert not repair.can_preview_membership(base, candidate, spec)


def test_swapped_members_cannot_pass_acceptance_even_with_correct_totals(station):
    store, task, config = station
    left, right = config["manifest"]["routes"]
    left["ordered_module_ids"].append("R1M2")
    right["ordered_module_ids"] = ["R1M0", "R1M1", "R0M2"]
    result = tools.extract(store, task, {**config, "auto_repair": {"disable": True}})
    assert result["reverse_check"]["membership_ambiguous"] == 2
    work = store.read_artifact(task, "topology")
    assert all(s["evidence_status"]["membership"] == "unresolved" for s in work["strings"])
    for path in work["relations"]["series"]:
        assert path["membership"]["status"] == "unresolved"
        assert all(e["evidence_uids"] for e in path["edge_observations"])
        assert path["order"]["status"] == "unresolved"
    assert tools.extract(store, task, config)["reverse_check"]["membership_supported"] == 2
