"""Replay content-free investigation traces, real source checks and fenced call ownership."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip("opensandbox")
from pv_agent.fact_feedback import check_event, highlights, investigation
from pv_agent.pi_sandbox import sandbox_references
from pv_topology.engineering import compose
from pv_topology.workflow.fact_validation import DrawingInventory, diagnose
from test_engineering_verification import PDF, candidate, corrupt


def test_source_changes_are_comparable_by_scope_and_not_treated_as_grants():
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    bad = deepcopy(doc)
    corrupt(bad, "members")
    invalid = {"instruction": "private terminal output"}
    events = [dict(role="runtime", tool="tool_result", operation="bash", seconds=.1) for _ in range(4)]
    for draft, scope in ((invalid, None), (bad, None), (doc, None), (bad, None), (bad, None),
                         (doc, "S07"), (doc, None)):
        raw = json.dumps(draft).encode()
        report = diagnose(raw, context=context, scope=scope)
        event = check_event("validate", report, raw)
        events.append(dict(role="runtime", tool="fact_check", **event))
    trace = investigation(events)
    assert "private terminal" not in json.dumps(trace)
    assert trace["tool_work_seconds"] == .4 and trace["checkpoint_seconds"] is None
    invalid, first, correct, reverted, repeated, scoped, restored = trace["checks"]
    assert invalid["blocking"]["INVALID_FACTS"] and first["blocking"]["SERIES_OWNER_CONFLICT"] == 2
    assert len(correct["first"]["improved"]) == 16 and len(correct["previous"]["improved"]) == 4
    assert reverted["previous"]["lost"] == correct["previous"]["improved"]
    assert repeated["previous"]["improved"] == [] and scoped["first"] is None
    assert restored["digest"] == correct["digest"]
    assert restored["previous"]["improved"] == correct["previous"]["improved"]


@pytest.mark.parametrize("mode", ["owners", "members", "edges", "missing", "access", "ignore", "omitted"])
def test_large_issue_summaries_keep_examples_and_original_views(mode):
    doc = candidate()
    corrupt(doc, mode)
    report = diagnose(json.dumps(doc), context=DrawingInventory.from_bytes(PDF))
    summary = highlights(report)
    assert 1 <= len(summary["examples"]) <= 3
    assert sum(summary["issue_counts"].values()) == len(report["issues"])
    assert any(example.get("next_views") for example in summary["examples"].values())


def test_attempt_takeover_keeps_call_policy_and_debits_without_checkpoint(tmp_path):
    pytest.importorskip("sqlalchemy")
    from pv_service.database import Repository
    from pv_service.worker import _BatchedCallBudget, AttemptLost
    from test_service_api import _settings

    repo = Repository(_settings(tmp_path, max_model_calls=19, recovery_max_attempts=1))
    repo.create("owner", "project", "task", {"main.pdf": "a"*64}, None)
    job = repo.claim("task", "a")
    assert job["call_policy"]["max_model_calls"] == 19
    ledger = _BatchedCallBudget(repo, "task", "a")
    before = {"lead": {"model_calls": 0, "tool_calls": 0}, "subagent": {"model_calls": 0, "tool_calls": 0}}
    calls = ledger.reserve(before, role="lead", counter="model_calls")
    second = repo.claim("task", "b")
    assert second["call_policy"] == job["call_policy"]
    current = _BatchedCallBudget(repo, "task", "b")
    assert current.reserve(before) == calls and calls["lead"]["model_calls"] == 1
    with pytest.raises(AttemptLost):
        ledger.reserve(calls, role="subagent", counter="tool_calls")
    assert current.reserve(before)["subagent"]["tool_calls"] == 0
    repo.close()


def test_selected_page_composition_leaves_replay_to_worker(tmp_path, monkeypatch):
    context = DrawingInventory.from_bytes(PDF)
    manifest = json.loads(sandbox_references(context)["inventory"][1])
    monkeypatch.chdir(tmp_path)
    Path("drawing.pdf").write_bytes(PDF)
    for unit in manifest["units"]:
        unit["path"] = str(tmp_path / "drawing.pdf")
    from pv_topology.engineering import workspace

    Path("inventory.json").write_text(json.dumps(manifest))
    page = workspace.page("U1", inventory="inventory.json")
    detail = page.investigate([40, 50, 380, 160], scale=2)
    assert len(detail["routes"]) == 1 and detail["contours"]
    assert detail["comparison"].meta["can_cite"] is False
    draft = compose.from_pages(wiring_pages={"U1": "追踪两端极性及阵列折返"},
                               access_pages={"U2": "核对物理端子与空位"}, program="analysis.py",
                               inventory="inventory.json")
    report = diagnose(json.dumps(draft.to_dict()), context=context)
    assert report["requirements"]["confirmed"] == 16
    assert [i["code"] for i in report["issues"]] == ["REPLAY_REQUIRED"]
    assert "review_id" not in report and "replay_id" not in report


@pytest.mark.skipif(not os.getenv("PV_TEST_PI_SANDBOX_DOMAIN"), reason="Requires isolated sandbox")
def test_from_blank_program_and_clean_replay(tmp_path):
    from pv_agent.fact_replay import replay_facts
    from pv_agent.pi_sandbox import drawing_sandbox
    from pv_agent.pi_workspace import Workspace
    from pv_agent.settings import AgentSettings

    settings = AgentSettings(_env_file=None, sandbox_domain=os.environ["PV_TEST_PI_SANDBOX_DOMAIN"])
    context = DrawingInventory.from_bytes(PDF)
    script = """from pv_topology.engineering import compose
draft = compose.from_pages(wiring_pages={"U1":"核对两端极性及折返点"}, access_pages={"U2":"核对端子、空位"}, program="analysis.py")
draft.save("facts.json")
"""

    def create(record):
        return drawing_sandbox(settings, PDF, "/inputs/drawing.pdf", record, references=sandbox_references(context))

    async def run():
        async with Workspace(create, [], 60) as space:
            await space.operation(dict(op="write", path="analysis.py", content=script))
            result = await space.operation(dict(op="bash", command="python analysis.py"))
            assert result["exitCode"] == 0, result["output"]
            return await replay_facts(settings, space, context, await space.read("facts.json"),
                                      task_id="task", output=tmp_path, budget=Mock())

    checked = asyncio.run(run())
    assert checked.get("replay_id") and checked["requirements"]["confirmed"] == 16, checked["issues"]


def test_real_worker_feedback_advances_only_for_new_originals_and_supported_facts(tmp_path):
    from unittest.mock import AsyncMock
    from pv_agent.budget import TaskBudget
    from pv_agent.pi_booklet import BookletTools
    from test_agent_budget import _settings, _booklet

    gateway = Mock()
    gateway.available.return_value = []
    gateway.settings = _settings(max_model_calls=120, max_tool_calls=400)
    gateway._bound_task.return_value = "task"
    drawing = tmp_path / "main.pdf"
    drawing.write_bytes(PDF)
    budget = TaskBudget(tmp_path, gateway.settings, _booklet(2, 0, {}))
    audit = Mock()
    tools = BookletTools(gateway, budget, [], drawing, tmp_path, audit)
    sandbox = AsyncMock()
    sandbox.export.return_value = "issues.json"

    async def run(action, doc=None, **kwargs):
        sandbox.read.return_value = json.dumps(doc).encode()
        response = await tools.invoke("drawing_facts", dict(action=action, **kwargs), sandbox)
        assert "error" not in response
        return budget.snapshot()["progress_events"]

    async def investigate():
        assert await run("validate", {"invalid": "raw"}) == 0
        for _ in range(100):
            assert await run("view", unit_id="U1", bbox=[0, 0, 300, 190], scale=1) == 1
        bad = candidate()
        corrupt(bad, "members")
        before = await run("validate", bad)
        best = await run("validate", candidate())
        assert best > before > 1
        for draft in (bad, candidate(), bad, bad):
            assert await run("validate", draft) == best
        assert budget.snapshot()["limits"]["model_calls"] > budget.snapshot()["initial_limits"]["model_calls"]
        gateway.submit_facts = AsyncMock(return_value={"accepted": "station-version-1"})
        review = diagnose(sandbox.read.return_value, context=tools._inventory)
        review.update(review_id="review", replay_id="replay", padding="x"*17000)
        tools._source_review = AsyncMock(return_value=review)
        response = await tools.invoke("drawing_facts", {"action": "review"}, sandbox)
        result = json.loads(response["content"][0]["text"])
        assert result["file"] == "issues.json"
        assert result["submission"] == dict(action="submit", review_id="review", replay_id="replay")
        await run(**result["submission"], doc=candidate())
        assert budget.snapshot()["closing"]["accepted"] is True
        assert budget.snapshot()["closing"]["steps"] == []

    asyncio.run(investigate())
    assert any(call.args[1] == "fact_check" for call in audit.record.call_args_list)


def test_concurrent_grants_recover_once_and_respect_ceiling_and_deadline(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from pv_agent.budget import TaskBudget
    from test_agent_budget import _settings, _booklet

    now = [1000.]
    settings = _settings(max_model_calls=36, max_tool_calls=110, job_started_at=1000., task_timeout_seconds=60.)

    def open_budget():
        return TaskBudget(tmp_path, settings, _booklet(2, 0, {}), clock=lambda: now[0])

    budget = open_budget()
    initial = budget.snapshot()
    request = dict(model_calls=500, tool_calls=500, progress="已定位接线区", remaining="辨别两条回线", purpose="对照接线表")
    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = list(pool.map(lambda _: budget.request_resources(**request), range(12)))
    assert sum(d["reason"] == "exploration" for d in decisions) == 1
    assert len({d["sequence"] for d in decisions}) == 1
    resumed = open_budget()
    assert resumed.snapshot()["limits"] == budget.snapshot()["limits"]
    assert resumed.request_resources(**request)["reason"] == "no_new_progress"
    raw = json.dumps(candidate()).encode()
    report = diagnose(raw, context=DrawingInventory.from_bytes(PDF))
    resumed.after_tool_call("lead", "drawing_facts", dict(report, action="validate", raw=raw))
    resumed.request_resources(**request)
    assert resumed.snapshot()["limits"] == initial["hard_limits"]
    now[0] += 60
    assert open_budget().request_resources(**request)["reason"] == "deadline"


def test_lost_checkpoint_replays_one_grant_without_refunding_spent_calls(tmp_path):
    from pv_agent.budget import CALL_LEDGER, TaskBudget, TaskBudgetExceeded
    from pv_service.database import Repository
    from pv_service.worker import _BatchedCallBudget
    from test_agent_budget import _settings, _booklet
    from test_service_api import _settings as service_settings

    repo = Repository(service_settings(tmp_path, max_model_calls=36, max_tool_calls=108))
    repo.create("owner", "project", "task", {"main.pdf": "a"*64}, None)
    root = tmp_path / "station"
    root.mkdir()
    args = dict(model_calls=12, tool_calls=20, progress="定位完成", remaining="交叉路径", purpose="回查")
    config = _settings(max_model_calls=36, max_tool_calls=108)

    def takeover(attempt, settings=config):
        repo.claim("task", attempt)
        ledger = _BatchedCallBudget(repo, "task", attempt)
        token = CALL_LEDGER.set(ledger.reserve)
        try:
            return TaskBudget(root, settings, _booklet(2, 0, {})), ledger
        finally:
            CALL_LEDGER.reset(token)

    try:
        first, _ = takeover("a")
        earlier = first.path.read_bytes()
        grant = first.request_resources(**args)
        approved = first.snapshot()["limits"]
        for _ in range(approved["model_calls"]):
            first.begin_model_call("lead")
        first.path.write_bytes(earlier)
        second, ledger = takeover("b")
        assert second.request_resources(**args)["sequence"] == grant["sequence"]
        assert second.snapshot()["limits"] == approved
        assert second.snapshot()["remaining_calls"]["model_calls"] == 0
        with pytest.raises(TaskBudgetExceeded):
            second.begin_model_call("lead")
        recovered = config.model_copy(update={"recovery_round": 1})
        recovered._recovery_start_calls = ledger.spent()
        round_boundary = second.path.read_bytes()
        third, _ = takeover("c", recovered)
        assert third.request_resources(**args)["reason"] == "no_new_progress"
        for _ in range(third.snapshot()["remaining_calls"]["model_calls"]):
            third.begin_model_call("lead")
        first.path.write_bytes(round_boundary)
        fourth, _ = takeover("d", recovered)
        state = fourth.snapshot()
        assert state["limits"] == third.snapshot()["limits"]
        assert state["remaining_calls"]["model_calls"] == 0
        with pytest.raises(TaskBudgetExceeded):
            fourth.begin_model_call("lead")
    finally:
        repo.close()
