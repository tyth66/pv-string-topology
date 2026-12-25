from copy import deepcopy
import json

import pytest

from pv_topology.workflow.fact_validation import DrawingInventory, diagnose, validate
from test_engineering_verification import PDF, candidate, corrupt, rows
from test_p3_occurrences import _repeat


def _keys(rows):
    return {(row["relation"], row["subject"], row["field"], json.dumps(row["value"], sort_keys=True))
            for row in rows}


@pytest.mark.parametrize("mode", ["owners", "members", "edges", "access", "missing"])
def test_diagnose_reports_real_support_loss_without_fake_gain(mode):
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    corrupt(after, mode)

    result = diagnose(json.dumps(after), context=context, previous=json.dumps(before))
    support = result["delta"]["support"]

    assert support["before"] == 16
    assert support["after"] < support["before"]
    assert support["added"] == []
    assert support["lost"]
    assert result["affected_paths"]
    assert result["scope_impact"] == {"mode": "affected", "reason": None}
    assert result["affected_tasks"] == []


def test_evidence_swap_loses_support_and_exposes_invalidated_paths():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    left, right = rows(after, "series")
    left["membership"]["refs"], right["membership"]["refs"] = (
        right["membership"]["refs"], left["membership"]["refs"]
    )

    result = diagnose(json.dumps(after), context=context, previous=json.dumps(before))
    support = result["delta"]["support"]

    assert support["after"] == 12
    assert support["added"] == []
    assert {row["relation"] for row in support["lost"]} == {"Ser07", "Ser08"}
    assert {row["field"] for row in support["lost"]} == {"membership", "order"}
    assert {row["path"] for row in result["changes"]["evidence"]["references"]} == {
        "/relations/Ser07/membership", "/relations/Ser08/membership"
    }
    assert {"/relations/Ser07/membership", "/relations/Ser08/membership"} <= {
        path for row in result["changes"]["relations"]["changed"] for path in
        [f"/relations/{row['id']}/{field}" for field in row["fields"]]
    }


def test_all_unresolved_is_reported_as_loss_and_unresolved_not_support():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    for series in rows(after, "series"):
        members = series["membership"]["value"]
        refs = list(series["membership"]["refs"])
        order_refs = list(series["order"]["refs"])
        series["membership"].update(value=None, status="unresolved", basis="成员待核验")
        series["order"].update(value=None, status="unresolved", basis="方向待核验")
        series["edges"] = []
        after["gaps"].extend([
            {"target": series["id"], "field": "membership", "refs": refs,
             "candidates": members, "attempts": ["复查成员"], "reason": "成员待核验"},
            {"target": series["id"], "field": "order", "refs": order_refs,
             "candidates": members, "attempts": ["复查方向"], "reason": "方向待核验"},
        ])

    result = diagnose(json.dumps(after), context=context, previous=json.dumps(before))
    support = result["delta"]["support"]

    assert support["after"] == 12
    assert support["added"] == []
    assert len(support["unresolved"]) == 4
    assert {row["relation"] for row in support["unresolved"]} == {"Ser07", "Ser08"}
    assert result["changes"]["unresolved"]["degraded"]


def test_subject_rebind_uses_full_station_without_inflating_support():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    corrupt(after, "owners")

    result = diagnose(json.dumps(after), context=context, scope="Ser07",
                      previous=json.dumps(before))
    support = result["delta"]["support"]

    assert result["station_fallback"]["mode"] == "station"
    assert result["delta"]["unavailable"]
    assert "absent" not in result["delta"]
    assert support["after"] <= support["before"]
    assert support["added"] == []
    assert {row["subject"] for row in support["lost"]} == {"S07", "S08"}
    assert result["changes"]["subject_rebinding"]


def test_shared_label_fallback_still_returns_real_full_station_support_delta():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    corrupt(after, "access")
    after["objects"].append({
        "id": "S07-copy", "kind": "string", "refs": ["E-R07"],
        "original_code": "INV3-07",
    })
    after["relations"].append({
        "id": "Ser07-copy", "kind": "series", "subject": "S07-copy",
        "membership": deepcopy(next(row for row in after["relations"] if row["id"] == "Ser07")["membership"]),
        "order": deepcopy(next(row for row in after["relations"] if row["id"] == "Ser07")["order"]),
        "edges": [],
    })

    result = diagnose(json.dumps(after), context=context, scope="Ser07",
                      previous=json.dumps(before))

    assert result["station_fallback"]["mode"] == "station"
    assert result["delta"]["unavailable"]
    assert result["delta"]["support"]["after"] == 4
    assert set(_keys(result["delta"]["support"]["added"])) == set()


def test_unchanged_shared_label_still_reports_station_fallback():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    before["objects"].append({
        "id": "S07-copy", "kind": "string", "refs": ["E-R07"],
        "original_code": "INV3-07",
    })

    result = diagnose(json.dumps(before), context=context, scope="Ser07",
                      previous=json.dumps(before))

    assert result["diagnostics"]["mode"] == "full"
    assert result["diagnostics"]["fallback_reason"] == "shared_string_label"
    assert result["station_fallback"] == {
        "mode": "station", "reason": "shared_string_label"
    }
    assert result["delta"]["support"]["after"] == 16
    assert result["delta"]["support"]["added"] == []
    assert result["delta"]["support"]["lost"] == []


def test_removing_competing_document_string_cannot_create_supported_fields():
    context, before = _repeat(False)
    after = deepcopy(before)
    next(row for row in after["objects"] if row["id"] == "S07")["refs"].remove("repeat")

    result = diagnose(json.dumps(after), context=context, previous=json.dumps(before))
    support = result["delta"]["support"]

    assert support["after"] <= support["before"]
    assert not any(row["subject"] == "S07" for row in support["added"])
    assert result["delta"]["competition"]["validation"]["removed"]


def test_validate_accepts_previous_for_direct_python_comparison():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    corrupt(after, "edges")

    report = validate(json.dumps(after), context=context, previous=json.dumps(before))

    assert report.comparison["delta"]["support"]["after"] == 15
    assert report.comparison["delta"]["support"]["added"] == []
    assert report.comparison["changes"]["paths"]["changed"]
    assert report.comparison["affected_paths"]


def test_validate_previous_reports_lost_support_when_current_blocks_early():
    context = DrawingInventory.from_bytes(PDF)
    before = candidate()
    after = deepcopy(before)
    rows(after, "series")[0]["membership"]["refs"].append("missing-evidence")

    report = validate(json.dumps(after), context=context, previous=json.dumps(before))

    assert "UNKNOWN_EVIDENCE" in report.blocking
    support = report.comparison["delta"]["support"]
    assert support["before"] == 16
    assert support["after"] == 0
    assert support["added"] == []
    assert len(support["lost"]) == 16


def test_local_gap_requirements_match_worker_without_inventing_evidence():
    from pv_topology.engineering.facts import gap_requirements

    doc = candidate()
    series = rows(doc, "series")[0]
    members = series["membership"]["value"]
    for field in ("membership", "order"):
        series[field].update(status="unresolved", value=None)
    series["edges"] = []
    link = rows(doc, "string_connections")[0]
    link["terminal"].update(status="unresolved", value=None)
    parent = rows(doc, "terminal_mppts")[0]
    parent["target"].update(status="unresolved", value=None)
    gap = dict(target=series["id"], field="order", refs=series["order"]["refs"],
               candidates=[], attempts=["检查原图"], reason="极性不明")
    doc["gaps"] = [dict(gap, target=series["subject"], field="membership"), gap, deepcopy(gap)]
    original = deepcopy(doc)
    local = gap_requirements(doc)
    report = validate(json.dumps(doc), context=DrawingInventory.from_bytes(PDF))
    assert doc == original
    expected = {(series["id"], "membership"), (link["id"], "terminal"), (parent["id"], "target"),
                *((m, "membership") for m in members)}
    assert {(i["target"], i["field"]) for i in local["missing"]} == expected
    assert local["required_count"] == len(expected) + 1
    assert [i["path"] for i in local["extra"]] == ["/gaps/0", "/gaps/2"]
    for key, code in (("missing", "MISSING_GAP"), ("extra", "INVALID_GAP")):
        assert sorted((i["target"], i["field"]) for i in local[key]) == sorted(
            tuple(i["targets"]) for i in report.issues if i["code"] == code)
    for item in local["missing"]:
        assert item["refs"] and not {"reason", "attempts", "candidates"} & item.keys()
        issue, = [i for i in report.issues if i["code"] == "MISSING_GAP"
                  and i["targets"] == [item["target"], item["field"]]]
        assert issue["fields"] == [item["path"]]
        assert sorted(set(item["refs"])) == issue["refs"]


def test_gap_requirements_skip_absent_optional_order_but_include_unresolved_order():
    from pv_topology.engineering.facts import gap_requirements

    doc = candidate()
    left, right = rows(doc, "string_connections")
    del left["connection_order"]
    right["connection_order"].update(status="unresolved", value=None)
    plan = gap_requirements(doc)
    assert plan["extra"] == []
    missing, = plan["missing"]
    assert (missing["target"], missing["field"]) == (right["id"], "connection_order")
