from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult, LLMResult
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from pv_agent import runtime
from pv_agent import delivery as delivery_module
from pv_agent.delivery import DeliveryReceipt, inspect_delivery
from pv_agent.settings import AgentSettings


class ScriptedModel(BaseChatModel):
    responses: list[Any] = Field(default_factory=list)
    calls: list[list[BaseMessage]] = Field(default_factory=list)
    index: int = 0
    block_at: set[int] = Field(default_factory=set)
    block_seconds: float = 5.0
    cancelled: int = 0

    @property
    def _llm_type(self) -> str:
        return "pv-continuation-scripted"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> ScriptedModel:
        return self

    def _next(self, messages: list[BaseMessage]) -> ChatResult:
        call_index = self.index
        self.index += 1
        self.calls.append(list(messages))
        if call_index >= len(self.responses):
            raise AssertionError("unexpected extra model call")
        response = self.responses[call_index]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            return _result(AIMessage(content=response))
        return response

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._next(messages)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.index in self.block_at:
            try:
                await asyncio.sleep(self.block_seconds)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return self._next(messages)


class _UnitInput(BaseModel):
    unit_id: str


class _AsyncClient:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: Any) -> bool:
        return False


class FakeGateway:
    def __init__(self, root: Any, delivery_mode: str = "accept", task_id: str = "a" * 32) -> None:
        self.root = Path(root)
        self.task = task_id
        self.units = {"P1"}
        self.booklet = {
            "inventory": {"source_ids": ["main"]},
            "units": [{"unit_id": "P1", "signals": {}}],
        }
        self.delivery: DeliveryReceipt | None = None
        self.gaps: list[dict[str, Any]] = []
        self.lead_tools: list[Any] = []
        self.delivery_mode = delivery_mode

    async def bind(self, source: str, references: dict[str, str]) -> dict[str, Any]:
        return self.booklet

    def available(self, role: str, scope: Any = None) -> list[Any]:
        return list(self.lead_tools) if role == "lead" else []

    async def request_delivery(self, decision: str) -> dict[str, Any]:
        if self.delivery_mode == "reject":
            self.gaps = [{"type": "validation_error", "detail": "missing evidence"}]
            return {"count": 1, "problems": self.gaps}
        self.delivery = _delivery("mock-version-1")
        self.gaps = []
        return {"accepted": self.delivery.version}


def _delivery(version: str) -> DeliveryReceipt:
    return DeliveryReceipt(
        version=version,
        status="completed",
        input_hashes={},
        inputs_digest="a" * 64,
        result={},
        decision="validated",
        provenance={},
    )


def _result(
    message: AIMessage,
    *,
    finish_reason: str | None = "stop",
    output_tokens: int | None = None,
) -> ChatResult:
    if output_tokens is not None:
        message = message.model_copy(
            update={
                "usage_metadata": {
                    "input_tokens": 1,
                    "output_tokens": output_tokens,
                    "total_tokens": output_tokens + 1,
                }
            }
        )
    generation_info = {"finish_reason": finish_reason} if finish_reason is not None else None
    llm_output = None
    if output_tokens is not None:
        llm_output = {
            "token_usage": {
                "prompt_tokens": 1,
                "completion_tokens": output_tokens,
                "total_tokens": output_tokens + 1,
            }
        }
    return ChatResult(
        generations=[ChatGeneration(message=message, generation_info=generation_info)],
        llm_output=llm_output,
    )


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    kwargs.setdefault("task_timeout_seconds", 30.0)
    return AgentSettings(_env_file=None, **kwargs)


def _actions(root: Path) -> list[dict[str, Any]]:
    path = root / "actions.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _assert_main_continuations(root: Path) -> None:
    events = [
        item for item in _actions(root)
        if item.get("tool") in {"continuation_requested", "continuation_stopped"}
    ]
    assert events
    for item in events:
        assert item.get("agent_kind") == "main"
        assert item.get("agent_role") == "lead"


def _text(messages: list[BaseMessage]) -> str:
    return "\n".join(str(getattr(message, "content", message)) for message in messages)


def _drawing_tool(root: Path, *, write: bool) -> StructuredTool:
    async def advance(unit_id: str) -> str:
        revision = 0
        if write:
            path = root / "workspace_revision.json"
            if path.is_file():
                revision = int(json.loads(path.read_text(encoding="utf-8")).get("revision", 0))
            revision += 1
            path.write_text(json.dumps({"revision": revision}), encoding="utf-8")
        return json.dumps({"unit_id": unit_id, "revision": revision})

    return StructuredTool.from_function(
        coroutine=advance,
        name="drawing_step" if write else "inspect_only",
        description="advance a synthetic drawing step",
        args_schema=_UnitInput,
    )


def _install_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lead_tools: list[Any] | None = None,
    delivery_mode: str = "accept",
    task_id: str = "a" * 32,
) -> list[FakeGateway]:
    gateways: list[FakeGateway] = []

    def gateway_factory(root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> FakeGateway:
        gateway = FakeGateway(root, delivery_mode, task_id)
        gateway.lead_tools = list(lead_tools or [])
        gateways.append(gateway)
        return gateway

    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", gateway_factory)
    return gateways


def _run(
    root: Path,
    model: ScriptedModel,
    settings: AgentSettings,
    *,
    thread_id: str = "thread-continuation",
    source: str = "book.pdf",
    expected: int | None = None,
    checkpointer: Any | None = None,
) -> Any:
    path = root / source
    if not path.exists():
        path.write_bytes(b"source")
    return asyncio.run(
        runtime.run_booklet(
            root,
            source,
            {},
            settings,
            expected,
            thread_id,
            checkpointer,
            lambda status, data: None,
            model=model,
        )
    )


def test_model_audit_records_sanitized_finish_reason_and_tool_calls(tmp_path: Path) -> None:
    audit = runtime.AgentAudit(tmp_path)
    callback = runtime._ModelAuditCallback(audit, "test-model", otel_enabled=False)
    callback._start("run-1", {"pv_agent_kind": "main", "pv_agent_role": "lead"})
    callback._finish(
        "run-1",
        response=LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                {"name": "view_unit", "args": {"unit_id": "P1"}, "id": "call-1", "type": "tool_call"},
                                {"name": "query_primitives", "args": {}, "id": "call-2", "type": "tool_call"},
                            ],
                        ),
                        generation_info={"finish_reason": "length"},
                    )
                ]
            ],
            llm_output={"token_usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}},
        ),
    )
    event = next(item for item in _actions(tmp_path) if item.get("tool") == "model_call")
    assert event["agent_kind"] == "main"
    assert event["agent_role"] == "lead"
    assert event["finish_reason"] == "length"
    assert event["tool_calls"] == 2
    assert event["output_tokens"] == 7
    assert callback.last_main_call == {"finish_reason": "length", "tool_calls": 2, "output_tokens": 7}
    audit = runtime.AgentAudit(tmp_path).summary()
    assert audit["model_requests"] == 1
    assert audit["input_tokens"] == 5 and audit["output_tokens"] == 7 and audit["total_tokens"] == 12
    assert audit["token_usage_complete"] is True

    raw_reason = "provider-specific-unlisted-reason"
    callback._start("run-2", {"pv_agent_kind": "main", "pv_agent_role": "lead"})
    callback._finish(
        "run-2",
        response=LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(content=""),
                        generation_info={"finish_reason": raw_reason},
                    )
                ]
            ]
        ),
    )
    actions_text = (tmp_path / "actions.jsonl").read_text(encoding="utf-8")
    events = [item for item in _actions(tmp_path) if item.get("tool") == "model_call"]
    assert events[-1]["finish_reason"] == "other"
    assert raw_reason not in actions_text


@pytest.mark.parametrize(
    ("finish_reason", "output_tokens", "max_tokens"),
    [("length", 10, 64), (None, 32, 32)],
    ids=["explicit-length", "missing-reason-at-output-limit"],
)
def test_truncated_reply_continues_and_delivers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    finish_reason: str | None,
    output_tokens: int,
    max_tokens: int,
) -> None:
    root = tmp_path / f"truncated-{finish_reason}-{max_tokens}"
    root.mkdir()
    _install_runtime(monkeypatch)
    model = ScriptedModel(
        responses=[
            _result(AIMessage(content="LONG_OUTPUT"), finish_reason=finish_reason, output_tokens=output_tokens),
            _result(_tool_call("request_delivery", {"decision": "ready"}, "delivery-1"), finish_reason="tool_calls"),
        ]
    )

    review = _run(root, model, _settings(vlm_max_tokens=max_tokens))

    assert review.delivery is not None
    assert review.problems == []
    assert model.index == 2
    continuation_input = _text(model.calls[1])
    assert "LONG_OUTPUT" in continuation_input
    assert "长度上限" in continuation_input
    assert "直接调用工具" in continuation_input
    requested = [item for item in _actions(root) if item.get("tool") == "continuation_requested"]
    assert len(requested) == 1
    assert requested[0]["reason"] == "length"
    assert requested[0]["output_tokens"] == output_tokens
    _assert_main_continuations(root)


def test_continuation_without_checkpointer_preserves_context_and_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    model = ScriptedModel(
        responses=[
            _result(AIMessage(content="TRUNCATED_HISTORY_MARKER"), finish_reason="length"),
            _result(
                _tool_call("read_file", {"file_path": "/skills/pv-booklet/SKILL.md"}, "read-skill"),
                finish_reason="tool_calls",
            ),
            _result(AIMessage(content="SKILL_VISIBLE")),
        ]
    )

    review = _run(tmp_path, model, _settings())

    assert review.delivery is None
    assert model.index == 3
    assert "TRUNCATED_HISTORY_MARKER" in _text(model.calls[1])
    assert "长度上限" in _text(model.calls[1])
    tool_messages = [message for message in model.calls[2] if isinstance(message, ToolMessage)]
    assert tool_messages
    assert "name: pv-booklet" in _text(tool_messages)


def test_stage_stop_after_tool_progress_continues_structurally(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    drawing = _drawing_tool(tmp_path, write=True)
    _install_runtime(monkeypatch, lead_tools=[drawing])
    model = ScriptedModel(
        responses=[
            _result(_tool_call("drawing_step", {"unit_id": "P1"}, "step-1"), finish_reason="tool_calls"),
            _result(AIMessage(content="PHASE_ONE_COMPLETE")),
            _result(_tool_call("request_delivery", {"decision": "done"}, "delivery-1"), finish_reason="tool_calls"),
        ]
    )

    review = _run(tmp_path, model, _settings())

    assert review.delivery is not None
    assert model.index == 3
    feedback = model.calls[2][-1]
    assert isinstance(feedback, HumanMessage)
    assert "尚未申请交付" in feedback.content
    assert "直接调用工具" in feedback.content
    requested = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_requested"]
    assert len(requested) == 1
    assert requested[0]["reason"] == "stage"
    _assert_main_continuations(tmp_path)


def test_stage_continuation_stops_without_new_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch, lead_tools=[_drawing_tool(tmp_path, write=True)])
    model = ScriptedModel(
        responses=[
            _result(_tool_call("drawing_step", {"unit_id": "P1"}, "step-1"), finish_reason="tool_calls"),
            _result(AIMessage(content="PHASE_ONE_COMPLETE")),
            _result(AIMessage(content="STILL_WAITING")),
        ]
    )

    review = _run(tmp_path, model, _settings())

    assert review.delivery is None
    assert review.problems[0]["reason"] == "delivery_not_requested"
    assert model.index == 3
    requested = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_requested"]
    assert len(requested) == 1


def test_repeated_truncation_without_progress_supplements_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch, lead_tools=[_drawing_tool(tmp_path, write=False)])
    model = ScriptedModel(
        responses=[
            _result(AIMessage(content="TRUNCATED_ONCE"), finish_reason="length"),
            _result(_tool_call("inspect_only", {"unit_id": "P1"}, "inspect-1"), finish_reason="tool_calls"),
            _result(AIMessage(content="TRUNCATED_TWICE"), finish_reason="length"),
            _result(AIMessage(content="SHOULD_NOT_RUN")),
        ]
    )

    review = _run(tmp_path, model, _settings())

    assert review.delivery is None
    assert review.problems[0]["reason"] == "delivery_not_requested"
    assert model.index == 3
    requested = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_requested"]
    stopped = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_stopped"]
    assert len(requested) == 1
    assert stopped[-1]["reason"] == "no_progress"
    _assert_main_continuations(tmp_path)


def test_validation_gaps_converge_without_forced_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch, delivery_mode="reject")
    model = ScriptedModel(
        responses=[
            _result(
                _tool_call("request_delivery", {"decision": "candidate"}, "delivery-1"), finish_reason="tool_calls"
            ),
            _result(AIMessage(content="TRUNCATED_DIAGNOSIS"), finish_reason="length"),
            _result(AIMessage(content="CANNOT_FIX")),
            _result(AIMessage(content="SHOULD_NOT_RUN")),
        ]
    )

    review = _run(tmp_path, model, _settings())

    assert review.delivery is None
    assert review.problems[0]["type"] == "validation_error"
    assert model.index == 3
    feedback = model.calls[2][-1]
    assert isinstance(feedback, HumanMessage)
    assert "缺口" in feedback.content
    assert "修复" in feedback.content
    requested = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_requested"]
    assert len(requested) == 1


def test_stage_continuation_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch, lead_tools=[_drawing_tool(tmp_path, write=True)])
    responses: list[Any] = []
    for index in range(4):
        responses.append(
            _result(
                _tool_call("drawing_step", {"unit_id": "P1"}, f"step-{index}"),
                finish_reason="tool_calls",
            )
        )
        responses.append(_result(AIMessage(content=f"PHASE_{index}")))
    model = ScriptedModel(responses=responses)

    review = _run(tmp_path, model, _settings())

    assert review.delivery is None
    assert model.index == 8
    requested = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_requested"]
    stopped = [item for item in _actions(tmp_path) if item.get("tool") == "continuation_stopped"]
    assert len(requested) == 3
    assert stopped[-1]["reason"] == "limit"
    _assert_main_continuations(tmp_path)


def test_no_work_stop_and_accepted_delivery_semantics_are_preserved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    stopped_root = tmp_path / "stopped"
    stopped_root.mkdir()
    stopped_model = ScriptedModel(responses=[_result(AIMessage(content="STOPPED"))])

    stopped = _run(stopped_root, stopped_model, _settings(), thread_id="thread-stopped")

    assert stopped.delivery is None
    assert stopped.problems[0]["reason"] == "delivery_not_requested"
    assert stopped_model.index == 1
    assert not any(item.get("tool") == "continuation_requested" for item in _actions(stopped_root))

    accepted_root = tmp_path / "accepted"
    accepted_root.mkdir()
    delivery_helpers = pytest.importorskip("test_agent_delivery")
    store, task, _, _ = delivery_helpers._complete_pdf(accepted_root)
    accepted_settings = _settings()
    receipt = {"tool": "extract", "candidate": None}
    (accepted_root / "selection.json").write_text(json.dumps(receipt), encoding="utf-8")
    reviewed = inspect_delivery(
        store,
        task,
        1,
        "selected the reviewed station",
        {**receipt, "model": accepted_settings.vlm_model, "rules": delivery_module.DELIVERY_RULES_VERSION},
    )
    assert reviewed.delivery is not None
    (accepted_root / "accepted.json").write_text(reviewed.delivery.model_dump_json(), encoding="utf-8")
    _install_runtime(monkeypatch, task_id=task)
    accepted_model = ScriptedModel(responses=[])

    accepted = _run(
        accepted_root,
        accepted_model,
        accepted_settings,
        thread_id="thread-accepted",
        source="array.pdf",
        expected=1,
    )

    assert accepted.delivery is not None
    assert accepted.delivery == reviewed.delivery
    assert accepted.problems == []
    assert accepted_model.index == 0


def test_continuation_respects_shared_budget_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    budget_root = tmp_path / "budget"
    budget_root.mkdir()
    _install_runtime(monkeypatch, lead_tools=[_drawing_tool(budget_root, write=True)])
    budget_model = ScriptedModel(
        responses=[
            _result(_tool_call("drawing_step", {"unit_id": "P1"}, "step-1"), finish_reason="tool_calls"),
            _result(AIMessage(content="PHASE_ONE_COMPLETE")),
            _result(AIMessage(content="SHOULD_NOT_RUN")),
        ]
    )

    budget_review = _run(
        budget_root,
        budget_model,
        _settings(max_model_calls=2),
        thread_id="thread-budget-continuation",
    )

    assert budget_review.delivery is None
    assert budget_review.problems[0]["type"] == "budget_exceeded"
    assert budget_review.problems[0]["reason"] == "model_call_limit"
    assert budget_model.index == 2

    timeout_root = tmp_path / "timeout"
    timeout_root.mkdir()
    _install_runtime(monkeypatch)
    timeout_model = ScriptedModel(
        responses=[
            _result(AIMessage(content="TRUNCATED"), finish_reason="length"),
            _result(AIMessage(content="NEVER_FINISHES")),
        ],
        block_at={1},
        block_seconds=5.0,
    )

    timeout_review = _run(
        timeout_root,
        timeout_model,
        _settings(task_timeout_seconds=1.0, job_started_at=time.time()),
        thread_id="thread-timeout-continuation",
    )

    assert timeout_review.delivery is None
    assert timeout_review.problems[0]["type"] == "task_timeout"
    assert timeout_model.index == 1
    assert timeout_model.cancelled == 1


def test_model_error_without_usage_is_not_reported_as_zero_cost(tmp_path: Path) -> None:
    audit = runtime.AgentAudit(tmp_path)
    audit.record("runtime", "model_error", failure_type="model_timeout", seconds=15.0)

    summary = audit.summary()

    assert summary["model_requests"] == 1
    assert summary["model_call_events"] == 0
    assert summary["model_errors"] == 1
    assert summary["token_usage_complete"] is False
    assert summary["input_tokens"] is None
    assert summary["output_tokens"] is None
    assert summary["total_tokens"] is None
    assert summary["token_usage_unavailable_reason"] == "model_error_without_usage"


def test_audit_separates_this_run_from_retries_and_program_views(tmp_path: Path) -> None:
    audit = runtime.AgentAudit(tmp_path)
    audit.record("runtime", "run_start")
    audit.record("runtime", "model_error")
    audit.record("lead", "view_unit", args={"unit_id": "P9"})
    runtime._record_run_end(audit, status="incomplete")
    audit.record("runtime", "run_start")
    audit.record("runtime", "extract", args={})
    audit.record("runtime", "review_evidence", args={"groups": ["a"]})
    audit.record("runtime", "request_delivery", problems=0)
    runtime._record_run_end(audit, status="delivered")
    first, second = [e["audit"] for e in _actions(tmp_path) if e["tool"] == "run_end"]
    assert first["view_calls"] == 1 and first["model_requests"] == 1 and first["total_tokens"] is None
    assert second["view_calls"] == second["tool_calls"] == second["model_requests"] == second["total_tokens"] == 0
    assert second["automatic_view_calls"] == 1
    assert second["automatic_tool_calls"] == 3


def test_audit_includes_failed_and_delivery_tools_but_only_returned_views(tmp_path: Path) -> None:
    audit = runtime.AgentAudit(tmp_path)
    audit.record("lead", "view_unit", error="ValueError")
    audit.record("reviewer", "view_unit", args={"unit_id": "P1"})
    audit.record("lead", "request_delivery", problems=0)
    audit.record("runtime", "model_call", input_tokens=15, output_tokens=2, total_tokens=17)
    audit.record("runtime", "model_error")
    summary = audit.summary()
    assert summary["tool_calls"] == 3
    assert summary["view_calls"] == summary["unique_view_calls"] == 1
    assert summary["model_requests"] == 2 and summary["total_tokens"] is None
