from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from contextlib import contextmanager
import hashlib
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")

from langchain_core.exceptions import ModelInvalidRequestError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from pv_agent import runtime
from pv_agent.budget import TaskBudget
from pv_agent.settings import AgentSettings


class _ViewInput(BaseModel):
    unit_id: str


class _FakeGateway:
    def __init__(self, root: Path, task: str = "task-a") -> None:
        self.root = Path(root)
        self.task = task
        self.units = {"P1", "P2"}
        self.booklet = {
            "inventory": {"source_ids": ["main"]},
            "units": [{"unit_id": "P1", "signals": {}}, {"unit_id": "P2", "signals": {}}],
        }
        self.lead_tools: list[Any] = []
        self.view_calls: list[str] = []
        self.images: list[tuple[bytes, str, str]] = []
        self.return_images = False
        self.review_sessions: list[str] = []

    def available(self, role: str, scope: Any = None) -> list[Any]:
        if role == "lead":
            return list(self.lead_tools)
        if role not in {"analyst", "reviewer"}:
            return []

        async def view_unit(unit_id: str) -> str | list[dict[str, Any]]:
            self.view_calls.append(unit_id)
            index = len(self.view_calls)
            if not self.return_images:
                return f"VIEW_RESULT_{index}_{unit_id}"
            raw = b"\x89PNG\r\n\x1a\n" + f"REUSE_IMAGE_{index}_{unit_id}".encode("ascii")
            encoded = base64.b64encode(raw).decode("ascii")
            self.images.append((raw, encoded, hashlib.sha256(raw).hexdigest()))
            return [
                {"type": "text", "text": f"VIEW_CAPTION_{index}_{unit_id}"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}},
            ]

        return [
            StructuredTool.from_function(
                coroutine=view_unit,
                name="view_unit",
                description="Inspect one authorized unit original view",
                args_schema=_ViewInput,
            )
        ]

    @contextmanager
    def review_session(self):
        token = f"review-session-{len(self.review_sessions) + 1}"
        self.review_sessions.append(token)
        yield token


class ScriptedChatModel(BaseChatModel):
    responder: Callable[[list[BaseMessage]], Any]
    calls: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pv-subagent-reuse-scripted"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> ScriptedChatModel:
        return self

    @staticmethod
    def _result(response: Any) -> ChatResult:
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            response = AIMessage(content=response)
        return ChatResult(generations=[ChatGeneration(message=response)])

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise AssertionError("tests use async invocation")

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        snapshot = [message.model_copy(deep=True) for message in messages]
        self.calls.append(snapshot)
        response = self.responder(snapshot)
        if inspect.isawaitable(response):
            response = await response
        return self._result(response)


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    kwargs.setdefault("model_retries", 0)
    kwargs.setdefault("tool_retries", 0)
    kwargs.setdefault("task_timeout_seconds", 30.0)
    return AgentSettings(_env_file=None, **kwargs)


def _task_call(description: str, scope: list[str], subagent_type: str = "general-purpose") -> dict[str, Any]:
    return {"description": description, "subagent_type": subagent_type, "unit_ids": scope}


def _task_tool(
    gateway: _FakeGateway,
    settings: AgentSettings,
    model: BaseChatModel,
    root: Path,
    budget: Any = None,
    audit: runtime.AgentAudit | None = None,
) -> Any:
    return runtime._delegation_tool(
        gateway,
        settings,
        model,
        runtime._backend(root, settings),
        {},
        [],
        budget=budget,
        audit=audit,
    )


def _review_tool(
    gateway: _FakeGateway,
    settings: AgentSettings,
    model: BaseChatModel,
    root: Path,
    budget: Any = None,
    audit: runtime.AgentAudit | None = None,
) -> Any:
    return runtime._independent_review_tool(
        gateway,
        settings,
        model,
        runtime._backend(root, settings),
        {},
        [],
        budget=budget,
        audit=audit,
    )


def _delegation_events(root: Path) -> list[dict[str, Any]]:
    path = root / "actions.jsonl"
    if not path.is_file():
        return []
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [
        event for event in events
        if event.get("role") == "runtime" and event.get("tool") == "delegation_started"
    ]


def _assert_delegation(
    event: dict[str, Any],
    role: str,
    unit_count: int,
    *,
    graph_reused: bool,
    history_inherited: bool,
) -> None:
    assert set(event) == {
        "role", "tool", "agent_kind", "agent_role",
        "unit_count", "graph_reused", "history_inherited",
    }
    assert event["agent_kind"] == "subagent"
    assert event["agent_role"] == role
    assert event["unit_count"] == unit_count
    assert event["graph_reused"] is graph_reused
    assert event["history_inherited"] is history_inherited


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


def _visible(messages: list[BaseMessage]) -> str:
    parts: list[str] = []
    for message in messages:
        parts.append(_content_text(message.content))
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            parts.append(json.dumps(tool_calls, ensure_ascii=False, default=str))
    return "\n".join(parts)


def _last_human(messages: list[BaseMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return _content_text(message.content)
    raise AssertionError("model call has no human message")


def _system_text(messages: list[BaseMessage]) -> str:
    for message in messages:
        if isinstance(message, SystemMessage):
            return _content_text(message.content)
    return ""


@pytest.fixture
def built_roles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    roles: list[str] = []
    original_build = runtime.build_scoped_subagent_agent

    def counting_build(role: Any, *args: Any, **kwargs: Any) -> Any:
        roles.append(str(role))
        return original_build(role, *args, **kwargs)

    monkeypatch.setattr(runtime, "build_scoped_subagent_agent", counting_build)
    return roles


def test_same_role_scope_reuses_compiled_subagent_history_and_revision(
    tmp_path: Path,
    built_roles: list[str],
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)
    budget = TaskBudget(tmp_path, settings, gateway.booklet)
    audit = runtime.AgentAudit(tmp_path)

    def respond(messages: list[BaseMessage]) -> Any:
        human = _last_human(messages)
        if "FIRST_TASK" in human:
            if isinstance(messages[-1], ToolMessage):
                return "FIRST_OBS"
            return _tool_call("view_unit", {"unit_id": "P1"}, "view-first")
        if "SECOND_TASK" in human:
            (tmp_path / "workspace_revision.json").write_text(json.dumps({"revision": 4}), encoding="utf-8")
            return "SECOND_OBS"
        if "THIRD_TASK" in human:
            return "THIRD_OBS"
        raise AssertionError("unexpected task")

    model = ScriptedChatModel(responder=respond)
    tool = _task_tool(gateway, settings, model, tmp_path, budget, audit)

    async def exercise() -> None:
        assert json.loads(await tool.ainvoke(_task_call("FIRST_TASK", ["P2", "P1"])))["observations"] == "FIRST_OBS"
        assert json.loads(await tool.ainvoke(_task_call("SECOND_TASK", ["P1", "P2"])))["observations"] == "SECOND_OBS"
        assert json.loads(await tool.ainvoke(_task_call("THIRD_TASK", ["P1", "P2"])))["observations"] == "THIRD_OBS"

    asyncio.run(exercise())
    assert built_roles == ["general-purpose"]
    assert len(model.calls) == 4
    assert gateway.view_calls == ["P1"]

    second_visible = _visible(model.calls[2])
    for marker in ("FIRST_TASK", "VIEW_RESULT_1_P1", "FIRST_OBS", "SECOND_TASK"):
        assert marker in second_visible
    assert "revision 0" in _last_human(model.calls[2])

    third_visible = _visible(model.calls[3])
    assert "SECOND_OBS" in third_visible
    third_prompt = _last_human(model.calls[3])
    assert "revision 0" in third_prompt
    assert "revision 4" in third_prompt
    assert budget.snapshot()["used"]["model_calls"] == 4
    events = _delegation_events(tmp_path)
    assert len(events) == 3
    _assert_delegation(events[0], "general-purpose", 2, graph_reused=False, history_inherited=False)
    for event in events[1:]:
        _assert_delegation(event, "general-purpose", 2, graph_reused=True, history_inherited=True)
    raw_actions = (tmp_path / "actions.jsonl").read_text(encoding="utf-8")
    for sensitive in ("FIRST_TASK", "SECOND_TASK", "THIRD_TASK", "FIRST_OBS", "SECOND_OBS", "P1", "P2"):
        assert sensitive not in raw_actions


def test_role_scope_task_review_and_runtime_instances_are_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path, task="task-a")
    budget = TaskBudget(tmp_path, settings, gateway.booklet)
    audit = runtime.AgentAudit(tmp_path)
    subagent_builds: list[str] = []
    reviewer_builds: list[str] = []
    original_subagent = runtime.build_scoped_subagent_agent
    original_reviewer = runtime.build_reviewer_agent

    def counting_subagent(role: Any, *args: Any, **kwargs: Any) -> Any:
        built = original_subagent(role, *args, **kwargs)
        assert built.checkpointer is None
        subagent_builds.append(str(role))
        return built

    def counting_reviewer(*args: Any, **kwargs: Any) -> Any:
        built = original_reviewer(*args, **kwargs)
        assert built.checkpointer is None
        reviewer_builds.append("reviewer")
        return built

    monkeypatch.setattr(runtime, "build_scoped_subagent_agent", counting_subagent)
    monkeypatch.setattr(runtime, "build_reviewer_agent", counting_reviewer)
    review_count = 0

    def respond(messages: list[BaseMessage]) -> str:
        nonlocal review_count
        system = _system_text(messages)
        human = _last_human(messages)
        if "独立复核" in system:
            review_count += 1
            return f"REVIEW_OBS_{review_count}"
        if "专项分析" in system:
            return "ANALYST_OBS"
        if "只读调查" in system:
            for marker, observation in (
                ("FIRST_ORDINARY", "ORDINARY_OBS"),
                ("OTHER_SCOPE", "OTHER_SCOPE_OBS"),
                ("OTHER_TASK", "OTHER_TASK_OBS"),
                ("RESUME_TASK", "RESUME_OBS"),
                ("NEW_RUNTIME", "NEW_RUNTIME_OBS"),
            ):
                if marker in human:
                    return observation
        raise AssertionError("unexpected agent call")

    model = ScriptedChatModel(responder=respond)
    task_tool = _task_tool(gateway, settings, model, tmp_path, budget, audit)
    review_tool = _review_tool(gateway, settings, model, tmp_path, budget, audit)

    async def exercise() -> None:
        assert json.loads(await task_tool.ainvoke(_task_call("FIRST_ORDINARY", ["P1"])))["observations"] == "ORDINARY_OBS"
        other_scope = _visible(model.calls[-1])
        assert "ORDINARY_OBS" not in other_scope

        assert json.loads(await task_tool.ainvoke(_task_call("OTHER_SCOPE", ["P2"])))["observations"] == "OTHER_SCOPE_OBS"
        assert "ORDINARY_OBS" not in _visible(model.calls[-1])

        assert json.loads(await task_tool.ainvoke(_task_call("ANALYST_SCOPE", ["P1"], "analyst")))["observations"] == "ANALYST_OBS"
        analyst_visible = _visible(model.calls[-1])
        assert "ORDINARY_OBS" not in analyst_visible
        assert "OTHER_SCOPE_OBS" not in analyst_visible

        gateway.task = "task-b"
        assert json.loads(await task_tool.ainvoke(_task_call("OTHER_TASK", ["P1"])))["observations"] == "OTHER_TASK_OBS"
        assert "ORDINARY_OBS" not in _visible(model.calls[-1])

        gateway.task = "task-a"
        assert json.loads(await task_tool.ainvoke(_task_call("RESUME_TASK", ["P1"])))["observations"] == "RESUME_OBS"
        resumed_visible = _visible(model.calls[-1])
        assert "ORDINARY_OBS" in resumed_visible
        assert "RESUME_TASK" in resumed_visible
        assert "OTHER_TASK_OBS" not in resumed_visible
        assert "OTHER_SCOPE_OBS" not in resumed_visible
        assert "ANALYST_OBS" not in resumed_visible

        assert json.loads(await review_tool.ainvoke({"unit_ids": ["P1"]}))["observations"] == "REVIEW_OBS_1"
        review_one = model.calls[-1]
        assert "ORDINARY_OBS" not in _visible(review_one)
        assert "ANALYST_OBS" not in _visible(review_one)
        assert sum(isinstance(message, HumanMessage) for message in review_one) == 1

        assert json.loads(await review_tool.ainvoke({"unit_ids": ["P1"]}))["observations"] == "REVIEW_OBS_2"
        review_two = model.calls[-1]
        assert "REVIEW_OBS_1" not in _visible(review_two)
        assert "ORDINARY_OBS" not in _visible(review_two)
        assert sum(isinstance(message, HumanMessage) for message in review_two) == 1
        assert len(set(gateway.review_sessions)) == 2

        fresh_tool = _task_tool(gateway, settings, model, tmp_path, budget, audit)
        assert json.loads(await fresh_tool.ainvoke(_task_call("NEW_RUNTIME", ["P1"])))["observations"] == "NEW_RUNTIME_OBS"
        assert "ORDINARY_OBS" not in _visible(model.calls[-1])
        assert "RESUME_OBS" not in _visible(model.calls[-1])

    asyncio.run(exercise())
    assert len(subagent_builds) == 5
    assert len(reviewer_builds) == 2
    assert budget.snapshot()["used"]["model_calls"] == 8
    events = _delegation_events(tmp_path)
    assert len(events) == 8
    _assert_delegation(events[0], "general-purpose", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[1], "general-purpose", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[2], "analyst", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[3], "general-purpose", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[4], "general-purpose", 1, graph_reused=True, history_inherited=True)
    for event in events[5:7]:
        _assert_delegation(event, "reviewer", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[7], "general-purpose", 1, graph_reused=False, history_inherited=False)


def test_reused_history_strips_images_and_allows_refetch_without_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)
    gateway.return_images = True
    created: list[Path] = []
    original_temporary_directory = runtime.TemporaryDirectory

    def tracking_temporary_directory(*args: Any, **kwargs: Any) -> Any:
        directory = original_temporary_directory(*args, **kwargs)
        created.append(Path(directory.name))
        return directory

    monkeypatch.setattr(runtime, "TemporaryDirectory", tracking_temporary_directory)

    def respond(messages: list[BaseMessage]) -> Any:
        human = _last_human(messages)
        if "FIRST_IMAGE" in human:
            if isinstance(messages[-1], ToolMessage):
                return "FIRST_IMAGE_OBS"
            return _tool_call("view_unit", {"unit_id": "P1"}, "image-one")
        if "SECOND_IMAGE" in human:
            if isinstance(messages[-1], ToolMessage):
                return "SECOND_IMAGE_OBS"
            return _tool_call("view_unit", {"unit_id": "P1"}, "image-two")
        raise AssertionError("unexpected image task")

    model = ScriptedChatModel(responder=respond)
    tool = _task_tool(gateway, settings, model, tmp_path)

    async def exercise() -> None:
        await tool.ainvoke(_task_call("FIRST_IMAGE", ["P1"]))
        await tool.ainvoke(_task_call("SECOND_IMAGE", ["P1"]))

    asyncio.run(exercise())
    _raw_one, encoded_one, digest_one = gateway.images[0]
    _raw_two, encoded_two, _digest_two = gateway.images[1]
    assert len(model.calls) == 4
    assert encoded_one in _visible(model.calls[1])

    reused_visible = _visible(model.calls[2])
    assert "FIRST_IMAGE_OBS" in reused_visible
    assert "VIEW_CAPTION_1_P1" in reused_visible
    assert encoded_one not in reused_visible
    assert digest_one not in reused_visible
    assert encoded_two not in reused_visible
    assert "deepagents_blob" not in reused_visible
    assert "/blobs/" not in reused_visible

    refetched_visible = _visible(model.calls[3])
    assert "VIEW_CAPTION_2_P1" in refetched_visible
    assert encoded_two in refetched_visible
    assert encoded_one not in refetched_visible
    assert created == []
    assert not (tmp_path / "blobs").exists()


def test_same_scope_concurrency_serializes_and_different_scopes_run_in_parallel(
    tmp_path: Path,
    built_roles: list[str],
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)
    audit = runtime.AgentAudit(tmp_path)

    async def exercise() -> tuple[int, bool, bool, int]:
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        serial_active = 0
        serial_max = 0
        second_saw_first = False

        async def serial_respond(messages: list[BaseMessage]) -> str:
            nonlocal serial_active, serial_max, second_saw_first
            human = _last_human(messages)
            serial_active += 1
            serial_max = max(serial_max, serial_active)
            try:
                if "SERIAL_ONE" in human:
                    first_entered.set()
                    await asyncio.wait_for(release_first.wait(), timeout=2.0)
                    return "SERIAL_OBS_ONE"
                if "SERIAL_TWO" in human:
                    second_saw_first = "SERIAL_OBS_ONE" in _visible(messages)
                    return "SERIAL_OBS_TWO"
                raise AssertionError("unexpected serial task")
            finally:
                serial_active -= 1

        serial_model = ScriptedChatModel(responder=serial_respond)
        serial_tool = _task_tool(gateway, settings, serial_model, tmp_path, audit=audit)
        first = asyncio.create_task(serial_tool.ainvoke(_task_call("SERIAL_ONE", ["P1"])))
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)
        second = asyncio.create_task(serial_tool.ainvoke(_task_call("SERIAL_TWO", ["P1"])))
        await asyncio.sleep(0.05)
        assert serial_max == 1
        assert len(serial_model.calls) == 1
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=5.0)

        both_entered = asyncio.Event()
        entered: set[str] = set()
        parallel_active = 0
        parallel_max = 0
        parallel_isolated = True

        async def parallel_respond(messages: list[BaseMessage]) -> str:
            nonlocal parallel_active, parallel_max, parallel_isolated
            human = _last_human(messages)
            label = "ONE" if "PARALLEL_ONE" in human else "TWO"
            parallel_active += 1
            parallel_max = max(parallel_max, parallel_active)
            entered.add(label)
            if len(entered) == 2:
                both_entered.set()
            try:
                await asyncio.wait_for(both_entered.wait(), timeout=2.0)
                visible = _visible(messages)
                other = "PARALLEL_TWO" if label == "ONE" else "PARALLEL_ONE"
                parallel_isolated = parallel_isolated and other not in visible
                return f"PARALLEL_OBS_{label}"
            finally:
                parallel_active -= 1

        parallel_model = ScriptedChatModel(responder=parallel_respond)
        parallel_tool = _task_tool(gateway, settings, parallel_model, tmp_path, audit=audit)
        await asyncio.wait_for(
            asyncio.gather(
                parallel_tool.ainvoke(_task_call("PARALLEL_ONE", ["P1"])),
                parallel_tool.ainvoke(_task_call("PARALLEL_TWO", ["P2"])),
            ),
            timeout=5.0,
        )
        return serial_max, second_saw_first, parallel_isolated, parallel_max

    serial_max, second_saw_first, parallel_isolated, parallel_max = asyncio.run(exercise())
    assert serial_max == 1
    assert second_saw_first is True
    assert parallel_isolated is True
    assert parallel_max == 2
    assert len(built_roles) == 3
    events = _delegation_events(tmp_path)
    assert len(events) == 4
    _assert_delegation(events[0], "general-purpose", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[1], "general-purpose", 1, graph_reused=True, history_inherited=True)
    for event in events[2:]:
        _assert_delegation(event, "general-purpose", 1, graph_reused=False, history_inherited=False)


def test_failed_delegations_do_not_pollute_reused_history(
    tmp_path: Path,
    built_roles: list[str],
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)
    audit = runtime.AgentAudit(tmp_path)

    def respond(messages: list[BaseMessage]) -> str:
        human = _last_human(messages)
        if "GOOD_TASK" in human:
            return "GOOD_OBS"
        if "EMPTY_TASK" in human:
            return ""
        if "REJECT_TASK" in human:
            raise ModelInvalidRequestError("SYNTHETIC_MODEL_REJECTION")
        if "CRASH_TASK" in human:
            raise RuntimeError("SYNTHETIC_INTERNAL_FAILURE")
        if "NEXT_TASK" in human:
            return "NEXT_OBS"
        if "BOOT_FAIL" in human:
            raise ModelInvalidRequestError("SYNTHETIC_BOOT_REJECTION")
        if "BOOT_NEXT" in human:
            return "BOOT_NEXT_OBS"
        raise AssertionError("unexpected failure task")

    model = ScriptedChatModel(responder=respond)
    tool = _task_tool(gateway, settings, model, tmp_path, audit=audit)

    async def exercise() -> tuple[str, str, str, str, str]:
        good = await tool.ainvoke(_task_call("GOOD_TASK", ["P1"]))
        with pytest.raises(ValueError, match="no observations"):
            await tool.ainvoke(_task_call("EMPTY_TASK", ["P1"]))
        rejected = await tool.ainvoke(_task_call("REJECT_TASK", ["P1"]))
        with pytest.raises(RuntimeError, match="SYNTHETIC_INTERNAL_FAILURE"):
            await tool.ainvoke(_task_call("CRASH_TASK", ["P1"]))
        following = await tool.ainvoke(_task_call("NEXT_TASK", ["P1"]))
        boot_failed = await tool.ainvoke(_task_call("BOOT_FAIL", ["P2"], "analyst"))
        boot_following = await tool.ainvoke(_task_call("BOOT_NEXT", ["P2"], "analyst"))
        return good, rejected, following, boot_failed, boot_following

    good, rejected, following, boot_failed, boot_following = asyncio.run(exercise())
    assert json.loads(good)["observations"] == "GOOD_OBS"
    rejected_observation = json.loads(rejected)["observations"]
    assert "model_invalid_request" in rejected_observation
    assert "SYNTHETIC_MODEL_REJECTION" not in rejected_observation
    assert json.loads(following)["observations"] == "NEXT_OBS"
    assert "model_invalid_request" in json.loads(boot_failed)["observations"]
    assert "SYNTHETIC_BOOT_REJECTION" not in boot_failed
    assert json.loads(boot_following)["observations"] == "BOOT_NEXT_OBS"
    assert built_roles == ["general-purpose", "analyst"]
    assert len(model.calls) == 7
    boot_visible = _visible(model.calls[-1])
    assert "BOOT_NEXT" in boot_visible
    for marker in ("GOOD_OBS", "BOOT_FAIL", "SYNTHETIC_", "Model call failed", "model_invalid_request"):
        assert marker not in boot_visible
    events = _delegation_events(tmp_path)
    assert len(events) == 7
    _assert_delegation(events[0], "general-purpose", 1, graph_reused=False, history_inherited=False)
    for event in events[1:5]:
        _assert_delegation(event, "general-purpose", 1, graph_reused=True, history_inherited=True)
    _assert_delegation(events[5], "analyst", 1, graph_reused=False, history_inherited=False)
    _assert_delegation(events[6], "analyst", 1, graph_reused=True, history_inherited=False)
    next_visible = _visible(model.calls[4])
    assert "NEXT_TASK" in next_visible
    assert "GOOD_OBS" in next_visible
    for marker in (
        "EMPTY_TASK",
        "REJECT_TASK",
        "CRASH_TASK",
        "SYNTHETIC_",
        "Model call failed",
        "model_invalid_request",
    ):
        assert marker not in next_visible


def test_reused_subagent_uses_sdk_reduced_messages_for_current_observation(
    tmp_path: Path,
    built_roles: list[str],
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)

    def respond(messages: list[BaseMessage]) -> AIMessage:
        human = _last_human(messages)
        if "FIRST_TASK" in human:
            return AIMessage(content="OLD_ONE", id="shared-ai")
        if "SECOND_TASK" in human:
            return AIMessage(content="OLD_TWO", id="other-ai")
        if "THIRD_TASK" in human:
            return AIMessage(content="REPLACED_NEW", id="shared-ai")
        if "EMPTY_TASK" in human:
            return AIMessage(content="", id="shared-ai")
        if "FINAL_TASK" in human:
            return AIMessage(content="FINAL_OBS", id="fresh-ai")
        raise AssertionError("unexpected reduction task")

    model = ScriptedChatModel(responder=respond)
    tool = _task_tool(gateway, settings, model, tmp_path)

    async def exercise() -> tuple[str, str, str]:
        first = await tool.ainvoke(_task_call("FIRST_TASK", ["P1"]))
        await tool.ainvoke(_task_call("SECOND_TASK", ["P1"]))
        replaced = await tool.ainvoke(_task_call("THIRD_TASK", ["P1"]))
        with pytest.raises(ValueError, match="no observations"):
            await tool.ainvoke(_task_call("EMPTY_TASK", ["P1"]))
        final = await tool.ainvoke(_task_call("FINAL_TASK", ["P1"]))
        return first, replaced, final

    first, replaced, final = asyncio.run(exercise())
    assert json.loads(first)["observations"] == "OLD_ONE"
    assert json.loads(replaced)["observations"] == "REPLACED_NEW"
    assert json.loads(final)["observations"] == "FINAL_OBS"
    assert built_roles == ["general-purpose"]
    assert len(model.calls) == 5
    final_visible = _visible(model.calls[-1])
    assert "REPLACED_NEW" in final_visible
    assert "OLD_TWO" in final_visible
    assert "OLD_ONE" not in final_visible
    assert "EMPTY_TASK" not in final_visible


def test_reused_subagent_handles_deepagents_summarization(
    tmp_path: Path,
    built_roles: list[str],
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)

    def respond(messages: list[BaseMessage]) -> str:
        if len(messages) == 1 and isinstance(messages[0], HumanMessage):
            return "SUMMARY_TEXT_ONLY"
        human = _last_human(messages)
        if "FIRST_BIG_TASK" in human:
            return "FIRST_OBS_" + "X" * 30000
        if "SECOND_TASK" in human:
            return "SECOND_OBS"
        if "THIRD_TASK" in human:
            return "THIRD_OBS"
        raise AssertionError("unexpected summarized task")

    model = ScriptedChatModel(responder=respond, profile={"max_input_tokens": 8000})
    tool = _task_tool(gateway, settings, model, tmp_path)

    async def exercise() -> list[str]:
        observations = []
        for marker in ("FIRST_BIG_TASK", "SECOND_TASK", "THIRD_TASK"):
            payload = json.loads(await tool.ainvoke(_task_call(marker, ["P1"])))
            observations.append(payload["observations"])
        return observations

    observations = asyncio.run(exercise())
    assert observations[0].startswith("FIRST_OBS_")
    assert observations[1:] == ["SECOND_OBS", "THIRD_OBS"]
    assert built_roles == ["general-purpose"]
    assert any(
        len(call) == 1 and isinstance(call[0], HumanMessage)
        for call in model.calls
    )
    assert any(
        any(message.additional_kwargs.get("lc_source") == "summarization" for message in call)
        for call in model.calls
        if len(call) > 1
    )
    assert not (tmp_path / "blobs").exists()


def test_lead_graph_reuses_subagent_without_seeing_parent_draft(
    tmp_path: Path,
    built_roles: list[str],
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)
    lead_calls = 0
    subagent_calls: list[list[BaseMessage]] = []

    def respond(messages: list[BaseMessage]) -> Any:
        nonlocal lead_calls
        system = _system_text(messages)
        human = _last_human(messages)
        if "整册光伏电气拓扑任务的主智能体" in system:
            lead_calls += 1
            if lead_calls == 1:
                return _tool_call("task", _task_call("PARENT_ONE", ["P1"]), "lead-task-1")
            if lead_calls == 2:
                return _tool_call("task", _task_call("PARENT_TWO", ["P1"]), "lead-task-2")
            return "MAIN_DONE"
        if "只读调查" in system:
            subagent_calls.append(messages)
            if "PARENT_ONE" in human and not isinstance(messages[-1], ToolMessage):
                return _tool_call("read_file", {"file_path": "/draft.txt"}, "read-parent")
            if "PARENT_ONE" in human:
                return "SUB_OBS_ONE"
            if "PARENT_TWO" in human:
                return "SUB_OBS_TWO"
        raise AssertionError("unexpected lead graph call")

    model = ScriptedChatModel(responder=respond)
    agent = runtime.build_booklet_agent(tmp_path, gateway, settings, model=model, skill_files={})

    async def exercise() -> dict[str, Any]:
        return await agent.ainvoke(
            {
                "messages": [HumanMessage(content="PARENT_SECRET")],
                "files": {"/draft.txt": runtime.create_file_data("PARENT_DRAFT_SECRET")},
            },
            config={"recursion_limit": 50},
        )

    result = asyncio.run(exercise())
    assert "MAIN_DONE" in _content_text(result["messages"][-1].content)
    assert built_roles == ["general-purpose"]
    assert len(subagent_calls) == 3

    read_result = next(
        message
        for message in subagent_calls[1]
        if isinstance(message, ToolMessage) and message.tool_call_id == "read-parent"
    )
    assert _content_text(read_result.content)
    assert "PARENT_DRAFT_SECRET" not in _content_text(read_result.content)

    reused_visible = _visible(subagent_calls[2])
    assert "PARENT_ONE" in reused_visible
    assert "SUB_OBS_ONE" in reused_visible
    assert "PARENT_TWO" in reused_visible
    assert "PARENT_SECRET" not in reused_visible
    assert "PARENT_DRAFT_SECRET" not in reused_visible


def test_bounded_session_history_keeps_recent_coherent_messages():
    messages: list[BaseMessage] = [HumanMessage(content="START")]
    for index in range(120):
        messages.append(_tool_call("view_unit", {"unit_id": "P1"}, f"call-{index}"))
        messages.append(ToolMessage(
            content="observation " + "x" * 4096,
            tool_call_id=f"call-{index}",
            name="view_unit",
        ))
    bounded, truncated = runtime._bounded_session_history(tuple(messages))
    assert truncated is True
    assert bounded
    assert not isinstance(bounded[0], ToolMessage)
    assert bounded[-1] is messages[-1]
    assert len(bounded) <= runtime._DELEGATION_HISTORY_MAX_MESSAGES
    assert sum(runtime._history_message_size(message) for message in bounded) <= (
        runtime._DELEGATION_HISTORY_MAX_BYTES + runtime._history_message_size(bounded[-1])
    )


def test_delegation_reuses_generated_state_files_between_same_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    gateway = _FakeGateway(tmp_path)
    captured: list[dict[str, Any]] = []
    generated_path = "/workspace/generated.txt"

    class FakeSessionAgent:
        async def ainvoke(self, state, config=None):
            captured.append({
                "messages": list(state["messages"]),
                "files": dict(state["files"]),
            })
            files = dict(state["files"])
            files[generated_path] = runtime.create_file_data("GENERATED_STATE")
            return {
                "messages": [*state["messages"], AIMessage(content=f"OBS_{len(captured)}")],
                "files": files,
            }

    monkeypatch.setattr(runtime, "build_scoped_subagent_agent", lambda *args, **kwargs: FakeSessionAgent())
    skill_files = {"/skills/test/SKILL.md": runtime.create_file_data("SKILL_TEXT")}
    tool = runtime._delegation_tool(
        gateway,
        settings,
        ScriptedChatModel(responder=lambda messages: "unused"),
        runtime._backend(tmp_path, settings),
        skill_files,
        [],
    )

    async def exercise() -> None:
        first = json.loads(await tool.ainvoke(_task_call("FIRST", ["P1"])))
        second = json.loads(await tool.ainvoke(_task_call("SECOND", ["P1"])))
        assert first["observations"] == "OBS_1"
        assert second["observations"] == "OBS_2"

    asyncio.run(exercise())
    assert generated_path not in captured[0]["files"]
    assert captured[1]["files"][generated_path]["content"] == "GENERATED_STATE"
    assert captured[1]["files"]["/skills/test/SKILL.md"] == skill_files["/skills/test/SKILL.md"]
