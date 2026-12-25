from copy import deepcopy
import json

import pytest

from pv_topology.engineering import fact_merge, facts
from test_engineering_facts import facts_doc


def _support_key(row):
    return row["relation"], row["subject"], row["field"], json.dumps(row["value"], sort_keys=True)


def _computation(identifier, path, source="program"):
    row = {"id": identifier, "source": source, "fact_paths": [path]}
    if source == "program":
        row.update(archive="scripts", argv=["python", "solve.py"], lock="sandbox",
                   inputs=["drawing.pdf"], outputs=["computed.json"])
    else:
        row["proof_id"] = "proof-" + identifier
    return row


def test_direct_diff_reports_declared_support_paths_tasks_and_scope():
    before = facts.load(facts_doc())
    after = before.copy()
    after.series("S1").replace_order(["M2", "M1"], refs=["wire1"])

    changes = facts.diff(before, after)

    assert changes["scope"] == {"mode": "affected", "reason": None}
    assert changes["support"]["before"] == changes["support"]["after"] == 4
    assert {_support_key(row) for row in changes["support"]["lost"]} == {
        ("R1", "S1", "order", json.dumps(["M1", "M2"]))
    }
    assert {_support_key(row) for row in changes["support"]["added"]} == {
        ("R1", "S1", "order", json.dumps(["M2", "M1"]))
    }
    assert {"/relations/R1/order", "/relations/R1/edges"} <= set(changes["paths"]["changed"])
    assert changes["paths"]["invalidated"] == ["/relations/R1/order"]
    task = next(row for row in changes["affected_tasks"] if row["id"] == "order-computation")
    assert task["action"] == "rerun_program"
    assert task["fact_paths"] == ["/relations/R1/order"]


def test_subject_rebinding_is_explicit_and_does_not_inflate_support():
    before = facts.load(facts_doc())
    after_doc = facts_doc()
    next(row for row in after_doc["relations"] if row["id"] == "R1")["subject"] = "S2"
    after = facts.load(after_doc)

    changes = facts.diff(before, after)

    assert changes["subject_rebinding"] == [
        {"relation": "R1", "kind": "series", "from": "S1", "to": "S2"}
    ]
    assert changes["support"]["after"] == changes["support"]["before"]
    assert changes["support"]["added"] and changes["support"]["lost"]
    assert not changes["support"]["deleted"]
    assert not changes["support"]["unresolved"]
    assert {row["subject"] for row in changes["support"]["lost"]} == {"S1"}


def test_deleted_support_and_unresolved_support_are_distinct():
    before = facts.load(facts_doc())
    deleted_doc = facts_doc()
    deleted_doc["relations"] = [row for row in deleted_doc["relations"] if row["id"] != "R2"]
    deleted = facts.diff(before, facts.load(deleted_doc))

    assert {"section": "relations", "id": "R2"} in deleted["deleted"]
    assert {_support_key(row) for row in deleted["support"]["deleted"]} == {
        ("R2", "S2", "membership", json.dumps(["M3"])),
        ("R2", "S2", "order", json.dumps(["M3"])),
    }
    assert deleted["support"]["added"] == []

    unresolved_after = before.copy()
    unresolved_after.series("S1").replace_order(None, refs=["wire1"], basis="方向无法确认")
    unresolved = facts.diff(before, unresolved_after)
    assert {_support_key(row) for row in unresolved["support"]["unresolved"]} == {
        ("R1", "S1", "order", json.dumps(["M1", "M2"]))
    }
    assert unresolved["support"]["added"] == []
    assert unresolved["unresolved"]["degraded"] == [
        {"relation": "R1", "subject": "S1", "field": "order",
         "from": "confirmed", "to": "unresolved"}
    ]


def test_competition_is_added_and_removed_without_hiding_other_changes():
    before = facts.load(facts_doc())
    raw = facts_doc()
    raw["relations"][1]["membership"]["value"] = ["M3", "M2"]
    competing = facts.load(raw)

    added = facts.diff(before, competing)["competition"]
    assert added["added"] == [
        {"kind": "membership", "target": "M2", "subjects": ["S1", "S2"]}
    ]
    assert added["removed"] == []

    removed = facts.diff(competing, before)["competition"]
    assert removed["removed"] == [
        {"kind": "membership", "target": "M2", "subjects": ["S1", "S2"]}
    ]
    assert removed["added"] == []


@pytest.mark.parametrize("mutation,reason", [
    ("survey", "survey_changed"),
    ("identity", "incomparable_object_identity"),
])
def test_unknown_or_station_wide_dependency_falls_back_to_station(mutation, reason):
    before_doc = facts_doc()
    after_doc = deepcopy(before_doc)
    if mutation == "survey":
        after_doc["survey"][0]["decision"] = "ignore"
    else:
        for obj in after_doc["objects"]:
            if obj["kind"] == "module":
                obj["id"] = obj["id"] + "-new"
                left = 100 + 20 * int(obj["id"].split("M")[1].split("-")[0])
                obj["polygon"] = [[left, 0], [left + 10, 0], [left + 10, 10], [left, 10]]

    before, after = facts.load(before_doc), facts.load(after_doc)
    changes = facts.diff(before, after)

    assert changes["scope"] == {"mode": "station", "reason": reason}
    assert {"M1", "M2", "M3", "S1", "S2"} <= set(changes["affected"]["objects"])
    assert {"R1", "R2"} <= set(changes["affected"]["relations"])
    assert {"S1", "S2"} <= set(changes["affected"]["strings"])


def test_scripts_change_invalidates_every_program_task_and_paths_include_repairs():
    raw = facts_doc()
    raw["computations"].append(_computation("membership-computation", "/relations/R1/membership"))
    raw["scripts"] = ["solve.py"]
    before = facts.load(raw)
    after_doc = deepcopy(raw)
    after_doc["scripts"].append("helper.py")
    after_doc["gaps"].append({
        "target": "R1", "field": "order", "refs": ["wire1"],
        "candidates": ["M1", "M2"], "attempts": ["复核原图"], "reason": "待复核",
    })
    after = facts.load(after_doc)

    changes = facts.diff(before, after)

    assert {row["id"] for row in changes["proof"]["invalidated"]} == {
        "order-computation", "membership-computation"
    }
    assert {row["id"] for row in changes["affected_tasks"]} == {
        "order-computation", "membership-computation"
    }
    assert {row["action"] for row in changes["affected_tasks"]} == {"rerun_program"}
    assert "/scripts" in changes["paths"]["changed"]
    assert "/gaps/R1/order" in changes["paths"]["changed"]
    assert {"section": "gaps", "id": "R1/order"} in changes["added"]


def test_merge_does_not_inherit_incoming_program_receipt():
    base_doc = facts_doc()
    base_doc["computations"] = []
    base_doc.pop("scripts", None)
    incoming = deepcopy(base_doc)
    incoming["computations"] = [_computation("incoming-order", "/relations/R1/order")]
    incoming["scripts"] = ["solve.py"]

    merged, report = fact_merge.apply_merge(facts.load(base_doc), incoming)

    assert merged.to_dict()["computations"] == []
    assert report["proofs"]["invalidated"] == [{
        "id": "incoming-order", "source": "program",
        "fact_paths": ["/relations/R1/order"], "reason": "cross_draft_computation", "removed": True,
    }]
    assert {row["id"] for row in report["affected_tasks"]} == {"incoming-order"}
    assert any(step["step"] == "rerun_program" and step["task"] == "incoming-order"
               for step in report["required_steps"])


def test_preview_revision_batch_matches_single_steps_and_never_mutates_base():
    raw = facts_doc()
    raw["relations"].append({
        "id": "R3", "kind": "series", "subject": "S2",
        "membership": {"value": ["M3"], "status": "confirmed", "refs": ["e-M3", "wire2"], "basis": "原图"},
        "order": {"value": ["M3"], "status": "confirmed", "refs": ["wire2"], "basis": "原图"},
        "edges": [],
    })
    draft = facts.load(raw)
    before = draft.to_dict()
    operations = [
        {"op": "replace_field", "relation": "R1", "field": "order", "value": ["M2", "M1"], "refs": ["wire1"]},
        {"op": "set_unresolved", "relation": "R2", "field": "order", "refs": ["wire2"],
         "basis": "方向待确认", "gap": {"candidates": ["M3"], "refs": ["wire2"],
         "attempts": ["复查极性"], "reason": "端子遮挡"}},
    ]

    preview = fact_merge.preview_revision(draft, operations, expected_digest=facts.digest(draft))
    assert draft.to_dict() == before
    assert preview["applicable"] is True
    assert preview["support"] == preview["changes"]["support"]
    assert preview["paths"] == preview["changes"]["paths"]
    assert preview["affected_tasks"] == preview["changes"]["affected_tasks"]

    batch, report = fact_merge.apply_revision(draft, operations, expected_digest=facts.digest(draft))
    single, _ = fact_merge.apply_revision(draft, operations[:1])
    single, _ = fact_merge.apply_revision(single, operations[1:])
    assert batch.to_dict() == single.to_dict()
    assert draft.to_dict() == before
    assert next(row for row in batch.to_dict()["relations"] if row["id"] == "R3") == raw["relations"][-1]
    assert report["scope"] == {"mode": "affected", "reason": None}
    assert report["competition"] == preview["competition"]
    assert report["deleted"] == preview["deleted"]
    assert report["unresolved"] == preview["unresolved"]

    with pytest.raises(fact_merge.StaleDraftError):
        fact_merge.apply_revision(draft, operations, expected_digest="0" * 64)
    assert draft.to_dict() == before


def test_diagnostics_reuses_problem_report_once_with_bounded_limit(monkeypatch):
    from pv_topology.engineering import fact_problems

    doc = facts_doc()
    doc["relations"][1]["membership"]["value"] = ["M3", "M2"]
    issue = {
        "issue_id": "duplicate-M2",
        "code": "MODULE_MULTIPLE_MEMBERSHIP",
        "severity": "blocking",
        "targets": ["M2", "S1", "S2"],
        "fields": ["/relations/R1/membership", "/relations/R2/membership"],
    }
    report = {"issues": [issue], "blocking": [issue["code"]], "not_checked": []}
    calls = []
    original = fact_problems.problem_report

    def wrapped(value, **kwargs):
        calls.append((value, kwargs))
        return original(value, **kwargs)

    monkeypatch.setattr(fact_problems, "problem_report", wrapped)
    result = facts.diagnostics(report, doc=doc, limit=5)

    assert len(calls) == 1
    assert calls[0][0] == report
    assert calls[0][1] == {"doc": doc, "file": "facts.json", "limit": 2}
    assert result["problem_report"]["summary"]["issues"] == 1
    assert result["problem_report"]["groups"][0]["dependency"]["kind"] in {"member", "series"}
    assert result["issues"] == [issue]


def test_changed_computed_field_without_receipt_requires_new_proof():
    raw = facts_doc()
    raw["computations"] = []
    raw["relations"][0]["order"]["method"] = "computed"
    before = facts.load(raw)
    after = before.copy()
    after.series("S1").replace_order(["M2", "M1"], refs=["wire1"], method="computed")

    changes = facts.diff(before, after)

    assert changes["affected_tasks"] == []
    assert changes["required_steps"] == [{
        "task": "/relations/R1/order",
        "step": "provide_computation",
        "reason": "computed_field_changed_without_current_receipt",
        "fact_paths": ["/relations/R1/order"],
    }]


def test_changed_engine_proof_requires_reexport_not_program_rerun():
    raw = facts_doc()
    raw["computations"] = [_computation("engine-order", "/relations/R1/order", source="engine")]
    before = facts.load(raw)
    after = before.copy()
    after.series("S1").replace_order(["M2", "M1"], refs=["wire1"], method="computed")

    changes = facts.diff(before, after)

    task, = changes["affected_tasks"]
    assert task["id"] == "engine-order"
    assert task["action"] == "reexport_engine_proof"
    assert changes["required_steps"][0]["step"] == "reexport_engine_proof"
