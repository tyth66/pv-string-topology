"""P5-1 dependency grouping, original locators and duplicate-evidence fingerprints."""

import asyncio
from copy import deepcopy
import json
from unittest.mock import AsyncMock, Mock

from pv_agent.fact_feedback import check_event, highlights
from pv_topology.engineering import facts as engineering_facts
from pv_topology.engineering.fact_problems import (
    MAX_FEEDBACK_BYTES,
    failure_fingerprint,
    problem_feedback,
    problem_report,
)
from pv_topology.workflow.fact_validation import DrawingInventory, diagnose
from test_engineering_verification import PDF, candidate, corrupt


def _report(mode: str | None = None):
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    if mode is not None:
        corrupt(doc, mode)
    raw = json.dumps(doc, ensure_ascii=False).encode()
    return doc, raw, diagnose(raw, context=context)


def test_problem_report_recovers_every_issue_and_builds_actionable_access_group():
    doc, _, report = _report("access")

    result = problem_report(report, doc=doc, file="drafts/access.json", limit=2)
    grouped = [issue_id for group in result["groups"] for issue_id in group["issue_ids"]]
    original = [issue["issue_id"] for issue in report["issues"]]

    assert len(grouped) == len(set(grouped)) == len(original)
    assert set(grouped) == set(original)
    assert result["summary"]["issues"] == len(original)

    access = next(group for group in result["groups"]
                  if any(issue["code"] == "ACCESS_VALUE_CONFLICT" for issue in group["representative_issues"]))
    assert access["dependency"]["kind"] == "access_source"
    assert set(access["issue_ids"]) == set(original)
    assert access["source_summary"]["codes"] == {"ACCESS_VALUE_CONFLICT": len(original)}
    assert {"S07", "S08"} <= {action.get("scope") for action in access["actions"]}
    assert {action["file"] for action in access["actions"]} == {"drafts/access.json"}
    assert access["distinguishing_views"]
    assert access["distinguishing_views"][0]["unit_id"] == "U2"
    assert any("inverter" in row["fields"] for row in access["supported"])
    assert access["contrary_explanations"]


def test_grouping_does_not_merge_same_name_on_different_pages():
    doc = {
        "survey": [{"unit_id": "P1"}, {"unit_id": "P2"}],
        "evidence": [
            {"id": "E1", "unit_id": "P1", "bbox": [0, 0, 100, 100]},
            {"id": "E2", "unit_id": "P2", "bbox": [0, 0, 100, 100]},
        ],
        "objects": [
            {"id": "S1", "kind": "string", "original_code": "N13-1", "refs": ["E1"]},
            {"id": "S2", "kind": "string", "original_code": "N13-1", "refs": ["E2"]},
        ],
        "relations": [
            {"id": "R1", "kind": "series", "subject": "S1"},
            {"id": "R2", "kind": "series", "subject": "S2"},
        ],
    }
    report = {
        "issues": [
            {"issue_id": "same-label-p1", "code": "SERIES_OWNER_CONFLICT", "severity": "blocking",
             "targets": ["N13-1"], "fields": ["/relations/R1/membership"],
             "locations": [{"unit_id": "P1", "bbox": [0, 0, 10, 10]}]},
            {"issue_id": "same-label-p2", "code": "SERIES_OWNER_CONFLICT", "severity": "blocking",
             "targets": ["N13-1"], "fields": ["/relations/R2/membership"],
             "locations": [{"unit_id": "P2", "bbox": [0, 0, 10, 10]}]},
        ],
        "verification": {},
        "checked": ["contract", "original_relations"],
    }

    result = problem_report(report, doc=doc, file="facts.json")
    assert len(result["groups"]) == 2
    assert {tuple(group["issue_ids"]) for group in result["groups"]} == {
        ("same-label-p1",), ("same-label-p2",),
    }
    assert {group["actions"][0]["scope"] for group in result["groups"]} == {"S1", "S2"}


def test_diagnostics_accepts_an_issue_list_and_binds_file_and_doc():
    doc = {
        "survey": [{"unit_id": "P1"}, {"unit_id": "P2"}],
        "evidence": [
            {"id": "E1", "unit_id": "P1", "bbox": [0, 0, 100, 100]},
            {"id": "E2", "unit_id": "P2", "bbox": [0, 0, 100, 100]},
        ],
        "objects": [
            {"id": "S1", "kind": "string", "original_code": "N13-1", "refs": ["E1"]},
            {"id": "S2", "kind": "string", "original_code": "N13-1", "refs": ["E2"]},
        ],
        "relations": [
            {"id": "R1", "kind": "series", "subject": "S1"},
            {"id": "R2", "kind": "series", "subject": "S2"},
        ],
    }
    issues = [
        {"issue_id": "same-label-p1", "code": "SERIES_OWNER_CONFLICT", "severity": "blocking",
         "targets": ["N13-1"], "fields": ["/relations/R1/membership"]},
        {"issue_id": "same-label-p2", "code": "SERIES_OWNER_CONFLICT", "severity": "blocking",
         "targets": ["N13-1"], "fields": ["/relations/R2/membership"]},
    ]

    result = engineering_facts.diagnostics(
        issues, doc=json.dumps(doc).encode(), file="drafts/index.json", limit=2,
    )
    problems = result["problem_report"]

    assert result["issues"] == issues
    assert problems["file"] == "drafts/index.json"
    assert len(problems["groups"]) == 2
    assert {group["actions"][0]["file"] for group in problems["groups"]} == {"drafts/index.json"}
    assert {group["actions"][0]["scope"] for group in problems["groups"]} == {"S1", "S2"}


def test_source_conflict_is_direct_and_dependent_access_fields_are_collateral():
    doc, _, report = _report("access")
    value_issue = deepcopy(report["issues"][0])
    source_issue = {
        "issue_id": "source-access-table",
        "code": "ACCESS_SOURCE_CONFLICT",
        "severity": "blocking",
        "targets": ["U2", "INV3-07"],
        "refs": ["E-T1"],
        "locations": [{"unit_id": "U2", "bbox": [0, 0, 280, 145]}],
        "next_views": [{"action": "view", "unit_id": "U2", "bbox": [0, 0, 280, 145], "scale": 1}],
    }
    combined = deepcopy(report)
    combined["issues"] = [source_issue, value_issue]

    result = problem_report(combined, doc=doc)
    assert len(result["groups"]) == 1
    group = result["groups"][0]
    assert [issue["issue_id"] for issue in group["direct_blockers"]] == ["source-access-table"]
    assert [issue["issue_id"] for issue in group["possible_collateral"]] == [value_issue["issue_id"]]
    assert group["pending"]["not_checked"]


def test_fingerprint_changes_for_new_competing_evidence_with_same_issue_id():
    _, raw, report = _report("members")
    changed = deepcopy(report)
    changed["issues"][0]["competitors"] = [{
        "unit_id": "U1", "seqnos": [41], "bbox": [10.0, 20.0, 80.0, 90.0],
    }]

    assert changed["issues"][0]["issue_id"] == report["issues"][0]["issue_id"]
    assert failure_fingerprint(changed) != failure_fingerprint(report)
    assert failure_fingerprint(deepcopy(report)) == failure_fingerprint(report)
    assert check_event("validate", changed, raw)["failure_fingerprint"] != check_event("validate", report, raw)["failure_fingerprint"]


def test_highlights_keeps_bounded_groups_full_issue_counts_and_file_path():
    doc, _, report = _report("access")
    feedback = problem_feedback(report, doc=doc, file="drafts/access.json", groups=2, examples=2)
    result = deepcopy(report)
    result["feedback"] = {"problems": feedback}

    compact = highlights(result)
    assert compact["issue_counts"] == {"ACCESS_VALUE_CONFLICT": len(report["issues"])}
    assert compact["problems"]["file"] == "drafts/access.json"
    assert compact["problems"]["fingerprint"] == failure_fingerprint(report)
    assert len(compact["problems"]["groups"]) <= 2
    first = compact["problems"]["groups"][0]
    assert first["actions"][0]["file"] == "drafts/access.json"
    assert first["distinguishing_views"]


def test_compact_direction_feedback_retains_mixed_or_blocking_problems():
    issues = [dict(code="UNRESOLVED", severity="unresolved", targets=[key, "order"], reason="端点极性未知")
              for key in ("s1", "s2")]
    paths = {key: dict(modules=["m1", "m2"]) for key in ("s1", "s2")}
    states = {key: dict(membership="supported", order="unresolved") for key in paths}
    report = dict(issues=issues, verification=states, diagnostics=dict(undirected_paths=paths),
                  feedback=dict(problems=dict(file="facts.json")))
    compact = highlights(report)
    assert compact["undirected_paths"] == dict(strings=2, links=2, direction_gaps=2)
    assert compact["verification_counts"] == dict(membership={"supported": 2}, order={"unresolved": 2})
    assert "problems" not in compact and compact["examples"]["UNRESOLVED"]["reason"] == "端点极性未知"
    for other in (dict(targets=[]), dict(targets=["s2", "membership"]), dict(targets=["s3", "order"]),
                  dict(reason="走线冲突"), dict(severity="blocking")):
        report["issues"] = [issues[0], dict(issues[1], **other)]
        assert highlights(report)["problems"]["file"] == "facts.json"


def test_prepared_wiring_summary_only_compacts_complete_verified_owners_without_access():
    gaps = dict(order=1, mppt=1, terminal=1)
    issues = [dict(code="UNRESOLVED", severity="unresolved", targets=["s", key]) for key in gaps]
    prepared = dict(access_diagram={"absent": 1}, gaps_by_field=gaps, summary=dict(strings=1))
    states = dict(membership="supported", inverter="supported")
    report = dict(issues=issues, verification=dict(s=states), feedback=dict(problems={"file": "details"}))
    compact = highlights(report, prepared=prepared)
    assert compact["scope_note"] and "problems" not in compact
    assert highlights(report)["problems"] == {"file": "details"}
    assert "scope_note" not in highlights(report, prepared=dict(prepared, access_diagram={"present": 1}))
    states["inverter"] = "not_checked"
    assert highlights(report, prepared=prepared)["problems"] == {"file": "details"}


def test_page_coverage_groups_issue_families_by_shared_unit_without_doc():
    issues = []
    for unit, count in (("U1", 2), ("U2", 1)):
        issues.append({
            "issue_id": f"page-{unit}", "code": "INCOMPLETE_PAGE_VIEW", "severity": "blocking",
            "targets": [unit], "locations": [{"unit_id": unit, "bbox": [0, 0, 100, 100]}],
        })
        for index in range(count):
            issues.append({
                "issue_id": f"evidence-{unit}-{index}", "code": "EVIDENCE_NOT_VIEWED",
                "severity": "blocking", "targets": [f"EV-{unit}-{index}"],
                "locations": [{"unit_id": unit, "bbox": [0, 0, 100, 100]}],
            })

    result = problem_report({"issues": issues, "verification": {}}, doc=None)
    coverage = [group for group in result["groups"]
                if group["dependency"]["kind"] == "page_coverage"]

    assert len(coverage) == 2
    assert {group["dependency"]["units"][0]: set(group["issue_ids"]) for group in coverage} == {
        "U1": {"page-U1", "evidence-U1-0", "evidence-U1-1"},
        "U2": {"page-U2", "evidence-U2-0"},
    }


def test_explicit_engine_target_groups_proof_failures_without_doc():
    report = {
        "issues": [
            {"issue_id": "fields", "code": "ENGINE_PROOF_FIELDS", "severity": "blocking",
             "targets": ["engine"], "fields": ["/relations/R1/membership"]},
            {"issue_id": "mismatch", "code": "ENGINE_PROOF_MISMATCH", "severity": "blocking",
             "targets": ["engine"], "fields": ["/relations/R2/order"]},
            {"issue_id": "target", "code": "ENGINE_PROOF_TARGET", "severity": "blocking",
             "targets": ["engine"], "fields": ["/relations/R3/inverter"]},
            {"issue_id": "unrelated", "code": "COMPUTED_WITHOUT_PROOF", "severity": "blocking",
             "targets": [], "fields": ["/relations/R4/membership"]},
        ],
        "verification": {},
    }

    result = problem_report(report, doc=None)
    engine, = [group for group in result["groups"] if group["dependency"].get("identity") == ["engine"]]

    assert set(engine["issue_ids"]) == {"fields", "mismatch", "target"}
    assert len(result["groups"]) == 2


def test_feedback_stays_bounded_for_multiple_large_groups_and_keeps_locators():
    issues = []
    for unit in ("U1", "U2"):
        issues.append({
            "issue_id": f"page-{unit}", "code": "INCOMPLETE_PAGE_VIEW", "severity": "blocking",
            "targets": [unit], "locations": [{"unit_id": unit, "bbox": [0, 0, 1000, 800]}],
            "next_views": [{"action": "view", "unit_id": unit, "bbox": [0, 0, 1000, 800]}],
        })
        for index in range(100):
            issues.append({
                "issue_id": f"{unit}-evidence-{index:03d}", "code": "EVIDENCE_NOT_VIEWED",
                "severity": "blocking", "targets": [f"EV-{unit}-{index:03d}"],
                "locations": [{"unit_id": unit, "bbox": [10, 20, 30, 40]}],
            })

    feedback = problem_feedback(
        {"issues": issues, "verification": {}}, doc=None, file="drafts/page.json",
        groups=2, examples=2,
    )
    encoded = json.dumps(feedback, ensure_ascii=False).encode()

    assert len(feedback["groups"]) == 2
    assert len(encoded) <= 6000
    assert feedback["file"] == "drafts/page.json"
    assert all(group["distinguishing_views"] for group in feedback["groups"])
    assert all(group["actions"][0]["file"] == "drafts/page.json" for group in feedback["groups"])


def test_feedback_budget_counts_the_default_json_serialization_sent_to_pi():
    field = "/" + "x" * 435
    issues = []
    for unit in ("U1", "U2"):
        issues.append({
            "issue_id": f"page-{unit}", "code": "INCOMPLETE_PAGE_VIEW", "severity": "blocking",
            "targets": [unit], "fields": [field + "a", field + "b"],
            "locations": [{"unit_id": unit, "bbox": [0, 0, 100, 100]}],
        })

    feedback = problem_feedback({"issues": issues, "verification": {}}, groups=2, examples=2)

    assert len(json.dumps(feedback, ensure_ascii=False).encode()) <= MAX_FEEDBACK_BYTES
    assert all(len(group["distinguishing_views"]) == 1 for group in feedback["groups"])


def test_booklet_attaches_problem_feedback_without_replacing_existing_diagnostics(tmp_path, monkeypatch):
    from pv_agent.budget import TaskBudget
    from pv_agent.pi_booklet import BookletTools
    from test_agent_budget import _booklet, _settings
    from pv_topology.engineering import fact_problems

    path = tmp_path / "book.pdf"
    path.write_bytes(PDF)
    doc = candidate()
    corrupt(doc, "access")
    raw = json.dumps(doc).encode()
    gateway = Mock()
    gateway.available.return_value = []
    gateway.settings = _settings(max_model_calls=120, max_tool_calls=400)
    gateway._bound_task.return_value = "task"
    budget = TaskBudget(tmp_path, gateway.settings, _booklet(2, 0, {}))
    tools = BookletTools(gateway, budget, [], path, tmp_path, Mock())
    sandbox = AsyncMock()
    sandbox.read.return_value = raw
    sandbox.export.return_value = "issues.json"

    diagnostic_calls = []
    actual_diagnostics = engineering_facts.diagnostics

    def recording_diagnostics(report, **kwargs):
        diagnostic_calls.append((report, kwargs))
        return actual_diagnostics(report, **kwargs)

    monkeypatch.setattr(engineering_facts, "diagnostics", recording_diagnostics)
    report_calls = []
    actual_problem_report = fact_problems.problem_report

    def recording_problem_report(*report_args, **report_kwargs):
        report_calls.append(report_kwargs)
        return actual_problem_report(*report_args, **report_kwargs)

    monkeypatch.setattr(fact_problems, "problem_report", recording_problem_report)

    response = asyncio.run(tools.invoke(
        "drawing_facts", {"action": "validate", "file": "drafts/access.json"}, sandbox,
    ))
    payload = json.loads(response["content"][0]["text"])
    feedback = payload.get("feedback") if isinstance(payload.get("feedback"), dict) else {}
    problems = payload.get("problems") or feedback.get("problems")

    assert problems["file"] == "drafts/access.json"
    assert problems["groups"]
    assert len(diagnostic_calls) == 1
    assert diagnostic_calls[0][1] == {"doc": raw, "file": "drafts/access.json", "limit": 2}
    assert len(report_calls) == 1
    assert report_calls[0]["file"] == "drafts/access.json"
    assert isinstance(report_calls[0]["doc"], dict)
    if "issues" in payload:
        assert payload["feedback"]["summary"]["blocking"] == len(
            [issue for issue in payload["issues"] if issue["severity"] == "blocking"]
        )


def test_exported_report_keeps_source_chain_visible_without_adding_a_blocker():
    from pv_agent.fact_feedback import highlights

    location = dict(unit_id="U3", bbox=[3, 7, 18, 29], seqnos=list(range(900)))
    reason = "submitted_evidence_does_not_locate_proof"
    ownership = {f"C{i}": dict(state="insufficient", reason=reason, evidence=dict(locations=[location]))
                 for i in range(100)}
    ownership["other"] = dict(state="supported", reason="typed_symbol_and_contiguous_labels")
    result = highlights(dict(diagnostics=dict(ownership=ownership)))
    assert result == {"ownership": dict(counts={reason: 100}, examples={
        reason: dict(scope="C0", locations=[dict(unit_id="U3", bbox=[3, 7, 18, 29])])})}
