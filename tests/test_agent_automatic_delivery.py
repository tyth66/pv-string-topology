"""Exercise the public runner with real survey, extraction, replay and receipt persistence."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest

pytest.importorskip("deepagents")
from langgraph.checkpoint.memory import InMemorySaver

from pv_agent import runtime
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


def run(root, *, expected=None, model=None, saver=None):
    settings = AgentSettings(_env_file=None, vlm_api_key=None, otel_enabled=False, model_retries=0)
    return asyncio.run(runtime.run_booklet(root, "book.pdf", {}, settings, expected, "book",
                                           saver, lambda *_: None, model=model))


def test_ordinary_booklet_delivers_and_recovers_without_model(tmp_path, monkeypatch):
    booklet(tmp_path / "book.pdf")
    saver = InMemorySaver()
    monkeypatch.setattr(runtime, "build_model", lambda *_: pytest.fail("started a model"))
    monkeypatch.setattr(runtime, "build_booklet_agent", lambda *_a, **_kw: pytest.fail("started an agent"))
    first = run(tmp_path, saver=saver)
    assert not first.problems
    delivery = first.delivery
    assert delivery.status == "completed"
    assert delivery.provenance["model"] is None
    series = delivery.snapshot.topology["relations"]["series"]
    assert len(series) == 2 and all(s["label_binding_status"] == "supported" for s in series)
    assert all(len(s["module_uids"]) == 4 for s in series)
    receipt = json.loads((tmp_path / "accepted.json").read_text())
    assert run(tmp_path, saver=saver).delivery.version == receipt["version"] == delivery.version
    assert json.loads((tmp_path / "task_budget.json").read_text())["used"] == {"model_calls": 0, "tool_calls": 0}
    events = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert {event["role"] for event in events} == {"runtime"}
    actions = [event["tool"] for event in events]
    assert actions.count("extract") == actions.count("request_delivery") == 1
    first_run, recovered = [event["audit"] for event in events if event["tool"] == "run_end"]
    assert first_run["tool_calls"] == recovered["tool_calls"] == 0
    assert first_run["automatic_tool_calls"] == 2 and recovered["automatic_tool_calls"] == 0
    from pv_topology.contracts.integrity import validate_references
    series[0]["label_binding_status"] = "insufficient"
    with pytest.raises(ValueError, match="label bindings"):
        validate_references(delivery.snapshot.bodies())


@pytest.mark.parametrize("count,expected", [(5, None), (4, 3)])
def test_automatic_conflict_hands_existing_result_to_agent(tmp_path, count, expected):
    booklet(tmp_path / "book.pdf", count=count)
    model = RecordingModel(responses=["证据不足，保留疑点。"])
    result = run(tmp_path, model=model, expected=expected)
    assert result.delivery is None and not (tmp_path / "accepted.json").exists()
    assert model.calls
    prompt = str(model.calls[0]["messages"])
    assert "程序已完成提取" in prompt and "直接调用 extract" not in prompt
    if count == 5:
        assert '"focus":' in prompt and '"groups_ready":' not in prompt
        assert "review_evidence" in prompt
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
        assert gateway.request_delivery.await_args.kwargs["automatic"]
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
    model = RecordingModel(responses=[httpx.ReadTimeout("model timeout")])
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
    assert "局部工作稿" in prompt and pending in prompt and "全册已自动分类" not in prompt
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
