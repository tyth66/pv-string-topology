from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")
pytest.importorskip("pymupdf")
pytest.importorskip("ezdxf")

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from pv_agent import coverage, gateway as gateway_module, runtime
from pv_agent.delivery import Delivery, inspect_delivery
from pv_agent.gateway import WorkspacePersistenceError
from pv_agent.settings import AgentSettings
from pv_topology import tools
from pv_topology.extract.region_extraction import fingerprint
from test_agent_continuation import FakeGateway, ScriptedModel
from test_agent_continuation import (
    _AsyncClient,
    _actions,
    _drawing_tool,
    _install_runtime,
    _result,
    _run,
    _settings,
    _text,
    _tool_call,
)
from test_agent_delivery import _bulk_booklet, _complete_pdf


def _write_selection(root: Path, store: tools.TaskStore, task: str) -> dict[str, Any]:
    receipt: dict[str, Any] = {"tool": "extract", "candidate": None}
    digest = coverage.selection_digest(store, task)
    if digest is not None:
        receipt["string_count_digest"] = digest
    (root / "selection.json").write_text(json.dumps(receipt), encoding="utf-8")
    return receipt


def _write_accepted(root: Path, delivery: Delivery) -> None:
    (root / "accepted.json").write_text(delivery.model_dump_json(), encoding="utf-8")


def _current_delivery(
    root: Path,
    store: tools.TaskStore,
    task: str,
    expected: int | None,
    settings: AgentSettings,
    receipt: dict[str, Any],
    decision: str = "selected the reviewed station",
) -> Delivery:
    review = inspect_delivery(
        store,
        task,
        expected,
        decision,
        {**receipt, "model": settings.vlm_model, "rules": runtime.DELIVERY_RULES_VERSION},
    )
    assert review.problems == []
    assert review.delivery is not None
    _write_accepted(root, review.delivery)
    return review.delivery


def _write_legacy_accepted(
    root: Path,
    store: tools.TaskStore,
    task: str,
    settings: AgentSettings,
    receipt: dict[str, Any],
    decision: str = "approved under legacy delivery rules",
) -> Delivery:
    plan = tools.prepare_plan(store, task)
    saved = {
        role: store.read_artifact(task, role)
        for role in ("result", "topology", "issues", "manifest", "labels", "corrections")
    }
    provenance = {**receipt, "model": settings.vlm_model, "rules": 1}
    data = dict(
        saved,
        status=saved["result"]["status"],
        decision=decision,
        provenance=provenance,
        input_hashes={name: info["sha256"] for name, info in plan.task["sources"].items()},
        scope=plan.ledger,
        settings=plan.config,
    )
    delivery = Delivery(version=fingerprint(data), **data)
    _write_accepted(root, delivery)
    return delivery


def _completed_two_string_station(root: Path) -> tuple[tools.TaskStore, str, dict[str, Any]]:
    store, task, config, model_view = _bulk_booklet(root, 2)
    topology = tools.read_artifact(store, task, "topology")
    corrections = []
    for index, entry in enumerate(topology["strings"], start=1):
        corrections.append({
            "type": "electrical",
            "region_id": entry["region_id"],
            "route_id": entry["route_id"],
            "inverter_id": "INV-A",
            "mppt": "MPPT1",
            "terminal": f"PV{index}",
            "basis": "read the visible synthetic terminal labels",
            "source_ref": model_view["source_ref"],
        })
    result = tools.extract(store, task, {**config, "corrections": corrections})
    assert result["status"] == "completed"
    coverage.record_count(
        store,
        task,
        count=1,
        unit_id="L1",
        source_ref=model_view["source_ref"],
        basis="The synthetic drawing shows one continuous string path.",
        external_expected=None,
    )
    return store, task, model_view


def test_same_rule_accepted_is_rebuilt_to_the_same_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    receipt = _write_selection(tmp_path, store, task)
    original = _current_delivery(tmp_path, store, task, 1, settings, receipt)
    calls: list[int] = []
    real_inspect = runtime.inspect_delivery

    def observe(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real_inspect(*args, **kwargs)

    monkeypatch.setattr(runtime, "inspect_delivery", observe)

    restored, issues = runtime._accepted_delivery(tmp_path, task, 1, settings)

    assert issues == []
    assert calls == [1]
    assert restored == original


def test_tampered_same_version_accepted_is_not_returned(tmp_path: Path) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    receipt = _write_selection(tmp_path, store, task)
    original = _current_delivery(tmp_path, store, task, 1, settings, receipt)
    accepted = json.loads((tmp_path / "accepted.json").read_text(encoding="utf-8"))
    accepted["topology"]["summary"]["string_count"] = 99
    (tmp_path / "accepted.json").write_text(json.dumps(accepted), encoding="utf-8")

    restored, issues = runtime._accepted_delivery(tmp_path, task, 1, settings)

    assert issues == []
    assert restored == original
    assert restored is not None and restored.topology["summary"]["string_count"] == 1


def test_recovery_binding_rejects_task_selection_and_source_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    receipt = _write_selection(tmp_path, store, task)
    original = _current_delivery(tmp_path, store, task, 1, settings, receipt)
    real_inspect = runtime.inspect_delivery
    monkeypatch.setattr(runtime, "inspect_delivery", lambda *args, **kwargs: pytest.fail("inspect should not run"))

    (tmp_path / "selection.json").write_text(
        json.dumps({**receipt, "candidate": "b" * 32}), encoding="utf-8"
    )
    restored, issues = runtime._accepted_delivery(tmp_path, task, 1, settings)
    assert restored is None
    assert any(item["type"] == "stale_selection" for item in issues)

    _write_selection(tmp_path, store, task)
    accepted = json.loads((tmp_path / "accepted.json").read_text(encoding="utf-8"))
    accepted["result"]["task_id"] = "b" * 32
    (tmp_path / "accepted.json").write_text(json.dumps(accepted), encoding="utf-8")
    restored, issues = runtime._accepted_delivery(tmp_path, task, 1, settings)
    assert restored is None
    assert any(item["type"] == "stale_accepted" for item in issues)

    _write_accepted(tmp_path, original)
    monkeypatch.setattr(runtime, "inspect_delivery", real_inspect)
    (tmp_path / "array.pdf").write_bytes(b"changed source")
    restored, issues = runtime._accepted_delivery(tmp_path, task, 1, settings)
    assert restored is None
    assert any(item["type"] == "source_changed" for item in issues)


def test_valid_legacy_acceptance_is_rebuilt_with_current_rules(tmp_path: Path) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    receipt = _write_selection(tmp_path, store, task)
    legacy = _write_legacy_accepted(tmp_path, store, task, settings, receipt)

    restored, issues = runtime._accepted_delivery(tmp_path, task, 1, settings)

    assert issues == []
    assert restored is not None
    assert restored.version != legacy.version
    assert restored.provenance["rules"] == runtime.DELIVERY_RULES_VERSION
    assert restored.provenance["effective_expected"] == 1


def test_legacy_acceptance_failure_reaches_model_without_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _ = _completed_two_string_station(tmp_path)
    settings = _settings()
    receipt = _write_selection(tmp_path, store, task)
    _write_legacy_accepted(tmp_path, store, task, settings, receipt)
    calls: list[int] = []
    real_accepted = runtime._accepted_delivery

    def observe(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real_accepted(*args, **kwargs)

    monkeypatch.setattr(runtime, "_accepted_delivery", observe)
    _install_runtime(monkeypatch, task_id=task)
    model = ScriptedModel(responses=[_result(AIMessage(content="STOPPED"))])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="thread-legacy-failure",
        source="bulk.dxf",
    )

    assert review.delivery is None
    assert calls == [1]
    assert model.index == 1
    feedback = _text(model.calls[0])
    assert "string_coverage" in feedback
    assert "request_delivery" in feedback
    assert any(item.get("type") == "string_coverage" for item in review.problems)


def test_pending_resume_new_selection_does_not_fallback_old_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    receipt = _write_selection(tmp_path, store, task)
    _current_delivery(tmp_path, store, task, 1, settings, receipt)
    (tmp_path / "workspace_revision.json").write_text(json.dumps({"revision": 1}), encoding="utf-8")

    class PendingAgent:
        async def aget_state(self, config: Any) -> SimpleNamespace:
            return SimpleNamespace(
                values={"messages": [HumanMessage(content="resume")], "workspace_revision": 1},
                next=("resume",),
            )

        async def ainvoke(self, value: Any, config: Any) -> dict[str, Any]:
            (tmp_path / "selection.json").write_text(
                json.dumps({"tool": "extract", "candidate": "c" * 32}),
                encoding="utf-8",
            )
            return {"messages": [AIMessage(content="SELECTED_NEW_CANDIDATE")]}

    _install_runtime(monkeypatch, task_id=task)
    monkeypatch.setattr(runtime, "build_booklet_agent", lambda *args, **kwargs: PendingAgent())
    model = ScriptedModel(responses=[])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="thread-pending-selection",
        source="array.pdf",
        expected=1,
        checkpointer=object(),
    )

    assert review.delivery is None
    assert model.index == 0
    assert review.problems == [{
        "type": "incomplete",
        "reason": "delivery_not_requested",
        "detail": "SELECTED_NEW_CANDIDATE",
    }]


class _PersistingGateway(FakeGateway):
    def __init__(self, root: Path, task: str, settings: AgentSettings, expected: int | None) -> None:
        super().__init__(root, task_id=task)
        self.settings = settings
        self.expected = expected
        self.store = tools.TaskStore(root)

    async def request_delivery(self, decision: str) -> dict[str, Any]:
        receipt = json.loads((self.root / "selection.json").read_text(encoding="utf-8"))
        review = await asyncio.to_thread(
            runtime.inspect_delivery,
            self.store,
            self.task,
            self.expected,
            decision,
            {
                **receipt,
                "model": self.settings.vlm_model,
                "rules": runtime.DELIVERY_RULES_VERSION,
            },
        )
        self.gaps = review.problems
        if review.delivery is None:
            return {"count": len(self.gaps), "problems": self.gaps[:20]}
        (self.root / "accepted.json").write_text(
            review.delivery.model_dump_json(), encoding="utf-8"
        )
        revision_path = self.root / "workspace_revision.json"
        revision = 0
        if revision_path.is_file():
            revision = int(json.loads(revision_path.read_text(encoding="utf-8"))["revision"])
        revision_path.write_text(json.dumps({"revision": revision + 1}), encoding="utf-8")
        self.delivery = review.delivery
        return {"accepted": review.delivery.version}


class _CorrectingGateway(FakeGateway):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.attempts = 0

    async def request_delivery(self, decision: str) -> dict[str, Any]:
        self.attempts += 1
        if self.attempts == 1:
            self.gaps = [{"type": "validation_error", "detail": "visible MPPT label mismatch"}]
            return {"count": 1, "problems": self.gaps}
        return await super().request_delivery(decision)


class _FailingGateway(FakeGateway):
    async def request_delivery(self, decision: str) -> dict[str, Any]:
        raise WorkspacePersistenceError("simulated accepted save failure")


class _CountingAgent:
    def __init__(self, agent: Any, calls: list[Any]) -> None:
        self.agent = agent
        self.calls = calls

    async def aget_state(self, config: Any) -> Any:
        return await self.agent.aget_state(config)

    async def ainvoke(self, value: Any, config: Any, **kwargs: Any) -> Any:
        self.calls.append(value)
        return await self.agent.ainvoke(value, config, **kwargs)


def _install_gateway(monkeypatch: pytest.MonkeyPatch, gateway: FakeGateway) -> None:
    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", lambda *args, **kwargs: gateway)


def _count_agent_invokes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    real_build = runtime.build_booklet_agent
    calls: list[Any] = []
    monkeypatch.setattr(
        runtime,
        "build_booklet_agent",
        lambda *args, **kwargs: _CountingAgent(real_build(*args, **kwargs), calls),
    )
    return calls


def _interrupt_after_accepted(
    root: Path,
    task: str,
    settings: AgentSettings,
) -> tuple[InMemorySaver, Any, dict[str, Any]]:
    store = tools.TaskStore(root)
    receipt = _write_selection(root, store, task)
    gateway = _PersistingGateway(root, task, settings, 1)
    saver = InMemorySaver()
    model = ScriptedModel(responses=[_result(
        _tool_call("request_delivery", {"decision": "selected checked station"}, "delivery-1"),
        finish_reason="tool_calls",
    )])
    agent = runtime.build_booklet_agent(root, gateway, settings, saver, model=model)
    config = {
        "configurable": {"thread_id": "thread-pending-accepted"},
        "recursion_limit": 60,
    }

    async def interrupt() -> Any:
        async for update in agent.astream({"messages": []}, config, stream_mode="updates"):
            if "tools" in update:
                break
        return await agent.aget_state(config)

    snapshot = asyncio.run(interrupt())
    assert snapshot.next == ("_WorkspaceRevisionMiddleware.before_model",)
    assert snapshot.values["workspace_revision"] == 0
    assert json.loads((root / "workspace_revision.json").read_text(encoding="utf-8"))["revision"] == 1
    assert isinstance(snapshot.values["messages"][-1], ToolMessage)
    return saver, snapshot, receipt


def test_final_model_and_tool_call_budget_can_deliver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    model = ScriptedModel(responses=[_result(
        _tool_call("request_delivery", {"decision": "final budget"}, "delivery-1"),
        finish_reason="tool_calls",
    )])

    review = _run(tmp_path, model, _settings(max_model_calls=1, max_tool_calls=1))

    assert review.delivery is not None
    assert review.problems == []
    assert model.index == 1
    budget = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
    assert budget["used"] == {"model_calls": 1, "tool_calls": 1}
    actions = _actions(tmp_path)
    assert not any(event.get("tool") == "budget_exceeded" for event in actions)
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "delivered"
        for event in actions
    )


def test_rejected_delivery_continues_model_for_correction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateway = _CorrectingGateway(tmp_path)
    gateway.lead_tools = [_drawing_tool(tmp_path, write=True)]
    _install_gateway(monkeypatch, gateway)
    model = ScriptedModel(responses=[
        _result(
            AIMessage(content="", tool_calls=[
                {
                    "name": "request_delivery",
                    "args": {"decision": "first attempt"},
                    "id": "delivery-1",
                    "type": "tool_call",
                },
                {
                    "name": "drawing_step",
                    "args": {"unit_id": "P1"},
                    "id": "step-1",
                    "type": "tool_call",
                },
            ]),
            finish_reason="tool_calls",
        ),
        _result(
            _tool_call("request_delivery", {"decision": "corrected"}, "delivery-2"),
            finish_reason="tool_calls",
        ),
    ])

    review = _run(tmp_path, model, _settings())

    assert review.delivery is not None
    assert review.problems == []
    assert gateway.attempts == 2
    assert model.index == 2
    assert "visible MPPT label mismatch" in _text(model.calls[1])
    assert {
        item.name for item in model.calls[1] if isinstance(item, ToolMessage)
    } == {"drawing_step", "request_delivery"}


def test_parallel_tools_with_accepted_delivery_preserve_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateways = _install_runtime(
        monkeypatch, lead_tools=[_drawing_tool(tmp_path, write=True)]
    )
    parallel = AIMessage(content="", tool_calls=[
        {"name": "drawing_step", "args": {"unit_id": "P1"}, "id": "step-1", "type": "tool_call"},
        {
            "name": "request_delivery",
            "args": {"decision": "ready"},
            "id": "delivery-1",
            "type": "tool_call",
        },
    ])
    model = ScriptedModel(responses=[_result(parallel, finish_reason="tool_calls")])
    settings = _settings()
    saver = InMemorySaver()

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="parallel-delivery",
        checkpointer=saver,
    )

    assert review.delivery is not None
    assert review.problems == []
    assert model.index == 1
    checker = runtime.build_booklet_agent(tmp_path, gateways[0], settings, saver, model=model)
    state = asyncio.run(checker.aget_state({"configurable": {"thread_id": "parallel-delivery"}}))
    assert state.next == ()
    assert state.values["workspace_revision"] == 1
    tool_messages = [item for item in state.values["messages"] if isinstance(item, ToolMessage)]
    assert {item.name for item in tool_messages} == {"drawing_step", "request_delivery"}
    assert {item.tool_call_id for item in tool_messages} == {"step-1", "delivery-1"}


def test_interrupted_accepted_delivery_resumes_without_model_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    saver, _, _ = _interrupt_after_accepted(tmp_path, task, settings)
    accepted = json.loads((tmp_path / "accepted.json").read_text(encoding="utf-8"))
    resume_gateway = _PersistingGateway(tmp_path, task, settings, 1)
    _install_gateway(monkeypatch, resume_gateway)
    invokes = _count_agent_invokes(monkeypatch)
    model = ScriptedModel(responses=[])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="thread-pending-accepted",
        source="array.pdf",
        expected=1,
        checkpointer=saver,
    )

    assert review.delivery is not None
    assert review.problems == []
    assert review.delivery.version == accepted["version"]
    assert model.index == 0
    assert invokes == [None]
    checker = runtime.build_booklet_agent(tmp_path, resume_gateway, settings, saver, model=model)
    state = asyncio.run(checker.aget_state({"configurable": {"thread_id": "thread-pending-accepted"}}))
    assert state.next == ()
    assert state.values["workspace_revision"] == 1
    tool_messages = [item for item in state.values["messages"] if isinstance(item, ToolMessage)]
    assert len(tool_messages) == 1
    assert tool_messages[0].name == "request_delivery"
    assert json.loads(tool_messages[0].content) == {"accepted": accepted["version"]}


def test_pending_accepted_delivery_respects_changed_selection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    saver, _, receipt = _interrupt_after_accepted(tmp_path, task, settings)
    (tmp_path / "selection.json").write_text(
        json.dumps({**receipt, "candidate": "b" * 32}), encoding="utf-8"
    )
    resume_gateway = _PersistingGateway(tmp_path, task, settings, 1)
    _install_gateway(monkeypatch, resume_gateway)
    model = ScriptedModel(responses=[
        _result(AIMessage(content="NO_DELIVERY")),
        _result(AIMessage(content="STILL_NO_DELIVERY")),
    ])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="thread-pending-accepted",
        source="array.pdf",
        expected=1,
        checkpointer=saver,
    )

    assert review.delivery is None
    assert model.index == 2
    assert any(item.get("type") == "stale_selection" for item in review.problems)
    assert "stale_selection" in _text(model.calls[1])


def test_pending_recovery_delivery_skips_second_invoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateways = _install_runtime(monkeypatch)
    settings = _settings()
    saver = InMemorySaver()
    first_gateway = runtime.Gateway(tmp_path, _AsyncClient(), settings, None, lambda *args: None)
    first_model = ScriptedModel(responses=[_result(
        _tool_call("request_delivery", {"decision": "ready"}, "delivery-1"),
        finish_reason="tool_calls",
    )])
    agent = runtime.build_booklet_agent(tmp_path, first_gateway, settings, saver, model=first_model)
    config = {
        "configurable": {"thread_id": "thread-recovery-delivery"},
        "recursion_limit": 60,
    }

    async def stop_before_tools() -> Any:
        async for update in agent.astream({"messages": []}, config, stream_mode="updates"):
            if "model" in update:
                break
        return await agent.aget_state(config)

    snapshot = asyncio.run(stop_before_tools())
    assert snapshot.next == ("tools",)
    assert first_gateway.delivery is None
    (tmp_path / "workspace_revision.json").write_text(
        json.dumps({"revision": 5}), encoding="utf-8"
    )
    invokes = _count_agent_invokes(monkeypatch)
    model = ScriptedModel(responses=[])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="thread-recovery-delivery",
        source="book.pdf",
        checkpointer=saver,
    )

    assert review.delivery is not None
    assert review.problems == []
    assert model.index == 0
    assert invokes == [None]
    assert len(gateways) == 2
    assert gateways[1].delivery == review.delivery


def test_gateway_persistence_failure_does_not_publish_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, task, _, _ = _complete_pdf(tmp_path)
    settings = _settings()
    _write_selection(tmp_path, store, task)
    gateway = gateway_module.Gateway(tmp_path, object(), settings, 1, lambda status, data: None)
    gateway.task = task
    real_write = gateway_module.write_json_atomic

    def fail_accepted(path: Path, data: Any) -> None:
        if Path(path).name == "accepted.json":
            raise OSError("accepted disk full")
        real_write(path, data)

    monkeypatch.setattr(gateway_module, "write_json_atomic", fail_accepted)

    async def failed_acceptance() -> None:
        with pytest.raises(WorkspacePersistenceError):
            await gateway.request_delivery("selected checked station")

    asyncio.run(failed_acceptance())
    assert gateway.delivery is None
    assert not (tmp_path / "accepted.json").exists()

    def fail_revision(path: Path, data: Any) -> None:
        if Path(path).name == "workspace_revision.json":
            raise OSError("revision disk full")
        real_write(path, data)

    monkeypatch.setattr(gateway_module, "write_json_atomic", fail_revision)

    async def failed_commit() -> None:
        with pytest.raises(WorkspacePersistenceError):
            await gateway.request_delivery("selected checked station")

    asyncio.run(failed_commit())
    assert gateway.delivery is None
    assert gateway.revision == 0
    assert (tmp_path / "accepted.json").exists()

    monkeypatch.setattr(gateway_module, "write_json_atomic", real_write)

    async def retry() -> dict[str, Any]:
        return await gateway.request_delivery("selected checked station")

    accepted = asyncio.run(retry())
    assert gateway.delivery is not None
    assert accepted == {"accepted": gateway.delivery.version}
    assert gateway.revision == 1
    persisted = json.loads((tmp_path / "accepted.json").read_text(encoding="utf-8"))
    assert persisted["version"] == gateway.delivery.version


def test_run_booklet_propagates_workspace_persistence_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_gateway(monkeypatch, _FailingGateway(tmp_path))
    model = ScriptedModel(responses=[
        _result(
            _tool_call("request_delivery", {"decision": "ready"}, "delivery-1"),
            finish_reason="tool_calls",
        ),
        _result(AIMessage(content="SHOULD_NOT_RUN")),
    ])

    with pytest.raises(WorkspacePersistenceError):
        _run(tmp_path, model, _settings())

    assert model.index == 1


def test_recursion_limit_at_delivery_finishes_without_extra_model_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateways = _install_runtime(
        monkeypatch, lead_tools=[_drawing_tool(tmp_path, write=True)]
    )
    settings = _settings(recursion_limit=10)
    saver = InMemorySaver()
    model = ScriptedModel(responses=[
        _result(
            _tool_call("drawing_step", {"unit_id": "P1"}, "step-1"),
            finish_reason="tool_calls",
        ),
        _result(
            _tool_call("request_delivery", {"decision": "ready"}, "delivery-1"),
            finish_reason="tool_calls",
        ),
    ])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="recursion-delivery",
        checkpointer=saver,
    )

    assert review.delivery is not None
    assert review.problems == []
    assert model.index == 2
    checker = runtime.build_booklet_agent(tmp_path, gateways[0], settings, saver, model=model)
    state = asyncio.run(checker.aget_state({"configurable": {"thread_id": "recursion-delivery"}}))
    assert state.next == ()


def test_recursion_limit_before_delivery_returns_problem(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch, lead_tools=[_drawing_tool(tmp_path, write=True)])
    settings = _settings(recursion_limit=10)
    model = ScriptedModel(responses=[
        _result(
            _tool_call("drawing_step", {"unit_id": "P1"}, "step-1"),
            finish_reason="tool_calls",
        ),
        _result(
            _tool_call("drawing_step", {"unit_id": "P1"}, "step-2"),
            finish_reason="tool_calls",
        ),
    ])

    review = _run(
        tmp_path,
        model,
        settings,
        thread_id="recursion-failure",
        checkpointer=InMemorySaver(),
    )

    assert review.delivery is None
    assert review.problems == [{
        "type": "budget_exceeded",
        "reason": "recursion_limit",
        "limit": 10,
    }]
    assert model.index == 2
