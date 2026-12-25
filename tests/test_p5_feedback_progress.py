"""P5-5 progress distinguishes verified changes, duplicates and closing capacity."""

from copy import deepcopy
import json

from pv_agent.budget import TaskBudget, format_budget_note
from pv_agent.fact_feedback import check_event, investigation
from pv_agent.fact_progress import advance_fact_progress, empty_fact_progress
from pv_topology.contracts.fact_snapshot import FACT_RULES
from pv_topology.workflow.fact_validation import DrawingInventory, diagnose
from test_agent_budget import _booklet, _settings
from test_engineering_verification import PDF, candidate, corrupt


def _raw(doc: dict) -> bytes:
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _synthetic_doc(members, ref, *, computations=False):
    doc = {
        "schema": "drawing-facts/1",
        "inventory_id": "inventory-test",
        "parent": None,
        "survey": [],
        "evidence": [
            {"id": "S1-ref", "unit_id": "U1", "bbox": [0, 0, 100, 100]},
            {"id": "membership-ref", "unit_id": "U1", "bbox": [0, 0, 80, 80]},
        ],
        "objects": [
            {"id": "S1", "kind": "string", "refs": ["S1-ref"], "original_code": "S-1"},
            {"id": "M1", "kind": "module", "refs": ["membership-ref"],
             "polygon": [[0, 0], [10, 0], [10, 10], [0, 10]]},
            {"id": "M2", "kind": "module", "refs": ["membership-ref"],
             "polygon": [[20, 0], [30, 0], [30, 10], [20, 10]]},
        ],
        "relations": [{
            "id": "R1", "kind": "series", "subject": "S1",
            "membership": {"value": members, "status": "confirmed" if members else "unresolved",
                           "refs": [ref], "basis": "原始走线"},
        }],
        "claims": [],
        "gaps": [],
        "computations": ([{
            "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
            "argv": ["python", "analysis.py"], "outputs": ["computed.json"],
        }] if computations else []),
        "scripts": ["analysis.py"] if computations else [],
    }
    return doc


def _payload(doc, *, verification, issues=(), digest=None, action="validate"):
    raw = _raw(doc)
    return {
        "action": action,
        "raw": raw,
        "facts_digest": digest or ("a" * 64),
        "rules": FACT_RULES,
        "checked": ["contract", "references", "evidence", "electrical", "original_relations"],
        "verification": verification,
        "issues": list(issues),
        "requirements": {"total": 2, "confirmed": 1, "unresolved": 0, "missing": 1, "contradicted": 0},
    }


def test_changed_supported_value_is_real_disambiguation_but_blanking_is_not():
    state = empty_fact_progress()
    first_doc = _synthetic_doc(["M1"], "membership-ref")
    first = advance_fact_progress(state, _payload(
        first_doc, verification={"R1": {"membership": "supported"}}, digest="1" * 64,
    ))
    assert first["events"]

    second_doc = _synthetic_doc(["M2"], "membership-ref")
    second = advance_fact_progress(state, _payload(
        second_doc,
        verification={"R1": {"membership": "supported"}},
        issues=[{"issue_id": "i1", "code": "ACCESS_VALUE_CONFLICT", "severity": "blocking",
                 "targets": ["S1"], "fields": ["/relations/R1/membership"]}],
        digest="2" * 64,
    ))
    experiment = state["last_experiment"]
    assert any(event["kind"] == "fact_evidence" for event in second["events"])
    assert experiment["changed_fields"] == [{"field": "series.membership", "count": 1}]
    assert experiment["eliminated_candidates"] == 1
    assert experiment["meaningful"] is True
    assert experiment["remaining"]["by_code"] == [{"code": "ACCESS_VALUE_CONFLICT", "count": 1}]

    blank_doc = _synthetic_doc(None, "membership-ref")
    advance_fact_progress(state, _payload(
        blank_doc, verification={}, digest="3" * 64,
    ))
    blank = state["last_experiment"]
    assert blank["eliminated_candidates"] == 0
    assert blank["dropped_supported"] == 1
    assert blank["meaningful"] is False


def test_duplicate_failure_is_prompted_but_new_competition_breaks_no_change():
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    corrupt(doc, "access")
    raw = _raw(doc)
    report = diagnose(raw, context=context)
    first_payload = dict(report, action="validate", raw=raw)
    state = empty_fact_progress()

    first = advance_fact_progress(state, first_payload)
    assert first["events"]
    assert state["last_experiment"]["duplicate"] is False

    repeated = advance_fact_progress(state, first_payload)
    assert any(event["event"] == "duplicate_fact_check" for event in repeated["events"])
    assert state["last_experiment"]["duplicate"] is True
    assert state["last_experiment"]["meaningful"] is False

    competing = deepcopy(first_payload)
    competing["issues"][0]["competitors"] = [{
        "unit_id": "U2", "seqnos": [99], "bbox": [1, 2, 3, 4],
    }]
    changed = advance_fact_progress(state, competing)
    assert any(event["event"] == "fact_check_changed" for event in changed["events"])
    assert state["last_experiment"]["duplicate"] is False
    assert state["last_experiment"]["new_competing_evidence"] is True
    assert state["last_experiment"]["meaningful"] is False


def test_budget_note_reports_recent_experiment_duplicate_and_review_submit_capacity(tmp_path):
    clock = [100.0]
    budget = TaskBudget(
        tmp_path,
        _settings(max_model_calls=120, max_tool_calls=400, task_timeout_seconds=120.0, job_started_at=100.0),
        _booklet(2, 0, {}),
        clock=lambda: clock[0],
    )
    doc = _synthetic_doc(["M1"], "membership-ref", computations=True)
    raw = _raw(doc)
    report = {
        "action": "validate", "raw": raw, "facts_digest": "4" * 64, "rules": FACT_RULES,
        "checked": ["contract", "references", "evidence", "electrical", "original_relations"],
        "verification": {"R1": {"membership": "supported"}},
        "issues": [{"issue_id": "i1", "code": "ACCESS_VALUE_CONFLICT", "severity": "blocking",
                    "targets": ["S1"], "fields": ["/relations/R1/membership"]}],
        "requirements": {"total": 2, "confirmed": 1, "unresolved": 0, "missing": 1, "contradicted": 0},
    }
    budget.after_tool_call("lead", "drawing_facts", report)
    budget.after_tool_call("lead", "drawing_facts", report)

    initial = budget.snapshot()
    assert initial["closing_estimate"]["review_submit"]["seconds"] is None
    initial_note = format_budget_note(initial)
    assert "重复" in initial_note and "复核+提交" in initial_note and "未知" in initial_note

    for kind, seconds in (("model_call", 4.0), ("facts_replay", 9.0),
                          ("facts_review", 7.0), ("facts_submit", 5.0)):
        budget.record_timing(kind, seconds)
    measured = budget.snapshot()
    review_submit = measured["closing_estimate"]["review_submit"]
    assert review_submit["steps"] == ["review", "submit"]
    assert review_submit["seconds"] == 20.0
    assert review_submit["fits"] is True and review_submit["calls_fit"] is True
    assert "复核+提交余量足够" in format_budget_note(measured)

    clock[0] = 215.0
    tight = budget.snapshot()["closing_estimate"]["review_submit"]
    assert tight["fits"] is False
    assert "复核+提交余量不足" in format_budget_note(budget.snapshot())


def test_investigation_report_carries_recent_experiment_and_review_submit_summary():
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    corrupt(doc, "access")
    raw = _raw(doc)
    report = diagnose(raw, context=context)
    check = dict(role="runtime", tool="fact_check", **check_event("validate", report, raw))
    events = [
        {"role": "runtime", "tool": "tool_result", "operation": "bash", "seconds": 0.2},
        check,
        {"role": "runtime", "tool": "budget_decision", "reason": "verified_progress", "changes": ["fact_evidence"],
         "budget": {
             "elapsed_seconds": 10.0, "used": {"model_calls": 1, "tool_calls": 2},
             "limits": {"model_calls": 8, "tool_calls": 20},
             "hard_limits": {"model_calls": 20, "tool_calls": 50},
             "progress_events": 1, "role_calls": {}, "remaining_calls": {"model_calls": 7, "tool_calls": 18},
             "initial_limits": {"model_calls": 8, "tool_calls": 20},
             "closing": {"steps": ["repair", "replay", "review", "submit"],
                         "reserve": {"model_calls": 4, "tool_calls": 4}},
             "remaining_seconds": 110.0,
             "closing_estimate": {"steps": ["repair", "replay", "review", "submit"], "seconds": 33.0,
                                  "fits": True, "calls_fit": True,
                                  "review_submit": {"steps": ["review", "submit"], "seconds": 20.0,
                                                     "fits": True, "calls_fit": True}},
             "continuity": {"last_experiment": {
                 "changed_fields": [{"field": "series.membership", "count": 1}],
                 "eliminated_candidates": 1, "meaningful": True, "duplicate": False,
                 "remaining": {"blocking": 2, "unresolved": 0,
                               "by_code": [{"code": "ACCESS_VALUE_CONFLICT", "count": 2}]},
             }},
         }},
    ]

    trace = investigation(events)
    assert trace["latest_experiment"]["changed_fields"] == [{"field": "series.membership", "count": 1}]
    assert trace["latest_experiment"]["eliminated_candidates"] == 1
    assert trace["latest_experiment"]["remaining"]["blocking"] == 2
    assert trace["latest_closing"]["review_submit"]["fits"] is True
