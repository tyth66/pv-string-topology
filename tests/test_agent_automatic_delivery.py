"""Exercise the public runner with real survey, extraction, replay and receipt persistence."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest


pytest.importorskip("opensandbox")

import pi_script
from pv_agent.settings import AgentSettings
from test_access_calibration import _table_section
from test_agent_runtime import RecordingModel


def booklet(path, *, count=4):
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=300)
        for y, num in [(40, 11), (100, 12)]:
            for x in (32, 60, 88, 116):
                page.draw_rect((x, y, x + 20, y + 10), color=(.4, .4, .4), width=.4)
            page.draw_line((25, y + 5), (145, y + 5), color=(0, .5, 0), width=.65)
            page.insert_text((34, y), f"INV1-{num}(4)", fontsize=8)
        _table_section(doc.new_page(width=280, height=200), 15, "INV1", [
            dict(mppt=f"MPPT{i}", terminal=str(i), string=str(10 + i), count=count) for i in (1, 2)
        ])
        doc.save(path)


def run(root, *, expected=None, model=None):
    settings = AgentSettings(_env_file=None, vlm_api_key=None, otel_enabled=False, model_retries=0)
    return asyncio.run(pi_script.booklet(root, "book.pdf", {}, settings, expected, "book",
                                           lambda *_: None, model=model))


def test_ordinary_booklet_requires_model_confirmation(tmp_path, monkeypatch):
    booklet(tmp_path / "book.pdf")
    model = RecordingModel(responses=[pi_script.run_engine(), "需要先完成模型确认。", "保留疑点。"])
    first = run(tmp_path, model=model)
    assert first.delivery is None
    assert first.problems[0]["type"] == "incomplete"
    events = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    actions = [event["tool"] for event in events]
    assert actions.count("extract") == 1
    assert "request_delivery" not in actions
    assert {"drawing_facts", "delegate_investigation", "run_engine"} <= set(model.calls[0]["tool_names"])
    assert "confirm_booklet" not in model.calls[0]["tool_names"]
    assert "extract" in model.calls[1]["tool_names"]
    assert "confirm_booklet" not in model.calls[1]["tool_names"]
    assert json.loads((tmp_path / "task_budget.json").read_text())["used"]["model_calls"] == 3


@pytest.mark.parametrize("count,expected", [(5, None), (4, 3)])
def test_requested_engine_reports_conflict_to_agent(tmp_path, count, expected):
    booklet(tmp_path / "book.pdf", count=count)
    model = RecordingModel(responses=[pi_script.run_engine(), "证据不足。", "保留疑点。"])
    result = run(tmp_path, model=model, expected=expected)
    assert result.delivery is None and not (tmp_path / "accepted.json").exists()
    assert model.calls
    prompt = str(model.calls[0]["messages"])
    assert "程序已完成提取" not in prompt
    report = json.loads(model.calls[1]["messages"][2].content)
    assert report["strings"] == 2 and not report["investigation"]["pending"]
    if count == 5:
        assert "focus" in report["review"] and "groups_ready" not in report["review"]
        assert "review_evidence" in report["instructions"]
    assert (tmp_path / "selection.json").exists()


@pytest.mark.parametrize("change", ["none", "members", "terminal", "issue", "overview", "error"])
def test_automatic_dispute_review_preserves_members_connections_and_issues(change):
    from pv_agent.gateway import Gateway

    before = dict(modules=["m1", "m2"], strings=[["m1"], ["m2"]], devices=["D"],
                  connection_observations=[{"terminal": None}], relations={"series": ["A", "B"]})
    after = deepcopy(before)
    after["unresolved"] = [dict(issue_id=i, status="unresolved") for i in ("a", "b")]
    if change == "members":
        after["strings"].reverse()
    elif change == "terminal":
        after["connection_observations"][0]["terminal"] = "1"
    elif change == "issue":
        after["unresolved"][0]["issue_id"] = "z"
    result = dict(open_issues=2, reverse_check={"strings": 2}, topology_summary={"module_count": 2})
    reviewed = dict(result, status="completed_with_unresolved", open_issues=0, unresolved_issues=2)
    steps = [dict(overview_tiles=int(change == "overview"), next_page=2,
                  tiles=[dict(issue_ids=["a", "b"], source_ref={"page": 2})]),
             dict(overview_tiles=0, next_page=None, tiles=[dict(issue_ids=["a"], source_ref={"page": 1}),
                                                         dict(issue_ids=["b"], source_ref={"page": 3})]),
             {"error": "replay failed"} if change == "error" else reviewed]
    gateway = SimpleNamespace(
        client=SimpleNamespace(run=AsyncMock(side_effect=[({"a": "reason A", "b": "reason B"}, ["g"], before), after])),
        _access_review=None, task="task", units=set(), store=SimpleNamespace(read_artifact=None),
        invoke=AsyncMock(side_effect=steps), request_delivery=AsyncMock(), gaps=[])
    selected = asyncio.run(Gateway._review_access_disputes(gateway, result))
    assert selected == (result if change in {"overview", "error"} else reviewed)
    if change == "none":
        gateway.request_delivery.assert_not_awaited()
        corrections = gateway.invoke.await_args.args[2]["config"]["corrections"]
        assert [[r["page"] for r in item["checked_refs"]] for item in corrections] == [[2, 1], [2, 3]]
        assert all(item["type"] == "unresolved" for item in corrections)
    else:
        gateway.request_delivery.assert_not_awaited()
        if change == "overview":
            gateway.invoke.assert_awaited_once()
        else:
            assert gateway.gaps


@pytest.mark.parametrize("heading", [False, True])
def test_partial_draft_survives_model_timeout_and_reuses_measurements(tmp_path, heading):
    import httpx
    from pv_agent.gateway import Gateway, client_for
    from test_agent_gateway import _draw_wiring_page
    from test_unified_survey import _survey_book, WIRING

    _survey_book(tmp_path / "book.pdf", mixed=heading)
    if not heading:
        with pymupdf.open(tmp_path / "book.pdf") as doc:
            _draw_wiring_page(doc.new_page(width=140, height=90), "Q2-01(2)")
            doc.saveIncr()
    pending = "P2" if heading else "P3"
    model = RecordingModel(responses=[pi_script.run_engine(), httpx.ReadTimeout("model timeout")])
    review = run(tmp_path, model=model)
    assert not review.delivery and review.problems[0]["type"] == "model_timeout"
    assert not (tmp_path / "accepted.json").exists()
    events = [json.loads(line)["tool"] for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert events.index("extract") < events.index("model_error")
    task = next((tmp_path / "runs").iterdir())
    result = json.loads((task / "result/result.json").read_text())
    assert result["status"] == "needs_classification" and result["pending_units"] == [pending]
    coverage = result["coverage"]
    assert result["quality_metrics"]["scope"] == {
        "units_total": coverage["total"], "units_classified": coverage["classified"],
    }
    assert "pending_units" in result["quality_metrics"]["relation_compile"]["blocked_by"]
    assert result["topology_summary"]["string_count"] == 2
    assert set(result["region_results"]) == {"P2-R1"}
    ledger = json.loads((task / "units.json").read_text())
    assert pending not in ledger["decisions"] and not ledger.get("views")
    assert not (task / "initial_scope.json").exists() and not (task / "first_trial.json").exists()
    prompt = str(model.calls[0]["messages"])
    assert "局部工作稿" not in prompt and "全册已自动分类" not in prompt
    assert pending in json.loads(model.calls[1]["messages"][2].content)["investigation"]["pending"]
    assert "Q1-40" not in prompt and "membership_supported" not in prompt

    retry = RecordingModel(responses=[httpx.ReadTimeout("model timeout")])
    assert not run(tmp_path, model=retry).delivery
    assert "局部工作稿" in str(retry.calls[0]["messages"])
    assert sum(json.loads(line)["tool"] == "extract"
               for line in (tmp_path / "actions.jsonl").read_text().splitlines()) == 1

    async def finish():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind("book.pdf", {})
            for name, args in [("extract", {}), ("read_artifact", {"role": "topology"}),
                               ("read_artifact", {"role": "first_trial"})]:
                assert "error" in await gateway.invoke("lead", name, args, gateway.units)
            blocked = await gateway.request_delivery("partial")
            assert blocked["problems"][0]["type"] == "scope"
            assert blocked["problems"][0]["pending"] == [pending]
            view = {"unit_id": pending}
            if heading:
                view["bbox"] = ledger["questions"][pending]["bbox"]
            await gateway.invoke("lead", "view_unit", view, gateway.units)
            response = await gateway.invoke("lead", "classify_units", {"units": {pending: WIRING}}, gateway.units)
            assert not json.loads(response)["pending"] and client.scope.exists()
            assert not gateway.receipt.exists()
            final = json.loads(await gateway.invoke("lead", "extract", {}, gateway.units))
            assert not final["pending_units"]
            assert final["region_results"]["P2-R1"]["reused"]
            assert final["topology_summary"]["string_count"] == (2 if heading else 3)

    asyncio.run(finish())


def test_only_uncertain_wiring_skips_empty_automatic_draft(tmp_path):
    from test_agent_gateway import _wiring_pdf

    _wiring_pdf(tmp_path / "book.pdf")
    model = RecordingModel(responses=["保留疑点。"])
    assert not run(tmp_path, model=model).delivery
    assert "P1" in str(model.calls[0]["messages"])
    assert not list((tmp_path / "runs").glob("*/result/result.json"))
    assert not (tmp_path / "selection.json").exists()
