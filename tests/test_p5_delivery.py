from copy import deepcopy

import pytest

from pv_topology.contracts.association import associate, project
from pv_topology.evaluation.delivery import assess_delivery
from test_engineering_verification import PDF, TRUTH, candidate, devices
from test_fact_delivery import submit


@pytest.fixture
def published(tmp_path):
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    accepted = submit(tmp_path, path, candidate()).delivery
    snapshot = accepted.snapshot
    inventory = devices()
    mapping = associate(snapshot, inventory, drawing_version=accepted.version)
    projection = project(mapping, snapshot, inventory)
    return snapshot, inventory, mapping, projection


def test_assess_delivery_preserves_per_subject_evidence_and_denominators(published):
    report = assess_delivery(*published, drawing_version=published[2]["drawing_version"])
    assert report["drawing"]["total"] == 2
    assert report["drawing"]["supported_membership"] == report["drawing"]["supported_parent"] == 2
    assert report["devices"] == dict(active=2, idle=1, confirmed=2, strings_with_members=2, attached_modules=12)
    assert report["score"] is None
    assert all(row["first_gap"] is None and row["method"] == "connection_order"
               and len(row["attached_module_uids"]) == 6 for row in report["strings"].values())
    assert all(row["independent_result"] == "unscored" for row in report["strings"].values())


def test_membership_score_includes_missing_and_wrong_even_when_label_matches(published):
    truth = {f'str{s["connection_order"]}': dict(original_code=code, page=1, centers=s["ordered_centers"])
             for code, s in TRUTH["strings"].items()}
    snapshot, inventory, mapping, projection = published

    def score(answer, **changes):
        report = assess_delivery(snapshot, inventory, mapping, projection,
                                 drawing_version=mapping["drawing_version"], truth=answer, **changes)
        return report["score"]

    assert score(truth)["correct"] == 2
    partial = deepcopy(truth)
    del partial["str1"]
    partial["str2"]["centers"].pop()
    assert score(partial) == dict(expected=1, correct=0, wrong=["str2"], missing=[], unscored_attachments=1)
    mismatched = deepcopy(truth)
    mismatched["str2"]["page"] = 2
    assert score(mismatched)["wrong"] == ["str2"]
    mismatched = deepcopy(truth)
    mismatched["str2"]["original_code"] = mismatched["str1"]["original_code"]
    assert score(mismatched)["wrong"] == ["str2"]
    mismatched = deepcopy(truth)
    mismatched["str2"]["centers"].append(mismatched["str2"]["centers"][0])
    with pytest.raises(ValueError, match="centers"):
        score(mismatched)
    with pytest.raises(ValueError, match="active"):
        score({"idle": truth["str1"]})


@pytest.mark.parametrize("case", ["stale", "missing", "idle", "swap", "duplicate"])
def test_no_credit_for_tampered_projection(published, case):
    _, _, mapping, projection = published
    first, second, idle = [s for m in projection["inverters"][0]["mppts"] for s in m["strings"]]
    version = mapping["drawing_version"]
    if case == "stale":
        version = "another"
    elif case == "idle":
        idle["association"]["module_uids"] = ["hidden"]
    elif case == "missing":
        first["association"]["module_uids"].pop()
    elif case == "swap":
        first["association"], second["association"] = second["association"], first["association"]
    else:
        first["association"]["module_uids"].append(second["association"]["module_uids"][0])
    with pytest.raises(ValueError):
        assess_delivery(*published, drawing_version=version)


def test_trial_distinguishes_open_order_from_member_loss_and_lists_revocations():
    from pv_topology.contracts.device_snapshot import read_devices
    from pv_topology.tools.comparison import association_trial
    from test_association import drawing, inverter
    from test_device_snapshot import _payload

    snapshot, orders = drawing({"A": [["S02", "S01"]]})
    inv = inverter("A", [[-1, 2, 3]])
    inventory = read_devices(_payload([inv]), "819")
    snapshot.topology["inverters"][0]["access_diagram"] = {"status": "present"}

    def solve(data):
        return associate(snapshot, inventory, drawing_version="v", observations=data)

    before, after = solve({}), solve(orders)
    trial = association_trial(snapshot, inventory, before, after)
    assert trial["attachment_changes"]["A-1"] == {
        "before": None, "after": {"device_string_id": "A-s2", "module_uids": ["MA-1"]}}
    assert trial["path_changes"]["A-1"]["excluded"] == ["A-s3"]
    assert trial["path_changes"]["A-1"]["method"] == "connection_order"
    assert "A-s2" not in trial["path_changes"]["A-1"]["excluded"]
    reverse = association_trial(snapshot, inventory, after, before)
    assert reverse["attachment_changes"]["A-1"]["after"] is None
    reasons = reverse["reasons"]["strings"]["A-1"]
    assert reasons["primary_gap"] == "device_string_ambiguous" and reasons["needed_observations"]
    assert reasons["excluded"]["A-s1"] == ["disabled_device_string"]
    assert reasons["retained"].keys() == {"A-s2", "A-s3"}
    assert reverse["strings"]["A-1"]["device_candidates"] == ["A-s2", "A-s3"]
    assert reverse["strings"]["A-1"]["candidate_basis"][0]["active_rank"] == 1
    assert not association_trial(snapshot, inventory, before, before)["attachment_changes"]
    with pytest.raises(ValueError, match="version"):
        association_trial(snapshot, inventory, before, dict(after, drawing_version="stale"))


@pytest.mark.parametrize("old", ["drawing-facts/station-3", "drawing-facts/station-4", "drawing-facts/station-5"])
def test_previous_source_rules_are_readable_but_cannot_authorize_new_submission(published, tmp_path, old):
    import json
    from pv_topology.contracts.artifacts import fingerprint
    from pv_topology.contracts.fact_snapshot import FACT_RULES
    from pv_topology.contracts.integrity import validate_references
    from pv_topology.workflow.fact_validation import DrawingInventory, validate
    from pv_topology.workspace.fact_sources import verify_review

    snapshot, *_ = published
    assert FACT_RULES != old
    review = snapshot.evidence["source_reviews"][0]
    assert review["rules"] == FACT_RULES
    review["rules"] = old
    validate_references(snapshot.bodies())
    path, = (tmp_path / "facts" / "fact-reviews").glob("*.json")
    record = dict(json.loads(path.read_bytes()), rules=old)
    previous = path.with_name(fingerprint(record) + ".json")
    previous.write_text(json.dumps(record))
    context = DrawingInventory.from_bytes(PDF)
    report = validate(json.dumps(candidate()), context=context, task_id=record["task_id"])
    with pytest.raises(ValueError, match="SOURCE_REVIEW_MISMATCH"):
        verify_review(previous, context, record["task_id"], candidate(), report)


def test_exported_revision_retains_support_and_reproof_summary():
    from pv_agent.fact_feedback import highlights

    lost = [dict(subject=f"S{i}", field="membership", relation=f"R{i}", value=list(range(100))) for i in range(20)]
    report = dict(
        delta=dict(added=["issue1"], support=dict(before=25, after=5, added=[], lost=lost, unresolved=lost[:3])),
        affected_tasks=[dict(id="engine", action="reexport", fact_paths=["/objects/S01/original_code"])],
        affected_paths=["/objects/S01/original_code"], scope_impact={"mode": "station", "reason": "subject"},
    )
    result = highlights(report)
    assert result["delta"]["added"] == 1
    assert result["delta"]["support"] == dict(before=25, after=5, added=0, lost=20, unresolved=3)
    assert result["impact"]["lost"][0] == dict(subject="S0", relation="R0", field="membership")
    assert len(result["impact"]["lost"]) <= 3
    assert result["impact"]["tasks"] == [dict(id="engine", action="reexport")]
    assert result["impact"]["scope"] == report["scope_impact"]
