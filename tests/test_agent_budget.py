from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, ValidationError

from pv_agent import runtime
from pv_agent.budget import TaskBudget, TaskBudgetExceeded, format_budget_note
from pv_agent.delivery import DeliveryReceipt
from pv_agent.settings import AgentSettings


class ScriptedChatModel(BaseChatModel):
    responses: list[Any]
    calls: list[dict[str, Any]] = Field(default_factory=list)
    index: int = 0
    bound_names: list[str] = Field(default_factory=list)
    block_at: set[int] = Field(default_factory=set)
    block_seconds: float = 10.0
    started_event: Any = None
    cancelled: int = 0

    @property
    def _llm_type(self) -> str:
        return "pv-budget-scripted"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> ScriptedChatModel:
        self.bound_names = [getattr(tool, "name", str(tool)) for tool in tools]
        return self

    def _record_call(self, messages: list[BaseMessage]) -> int:
        call_index = self.index
        self.index += 1
        self.calls.append({"messages": list(messages), "tool_names": list(self.bound_names)})
        return call_index

    def _response(self, call_index: int) -> Any:
        response = self.responses[call_index]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            return AIMessage(content=response)
        return response

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        call_index = self._record_call(messages)
        return ChatResult(generations=[ChatGeneration(message=self._response(call_index))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        call_index = self._record_call(messages)
        if call_index in self.block_at:
            if self.started_event is not None:
                self.started_event.set()
            try:
                await asyncio.sleep(self.block_seconds)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return ChatResult(generations=[ChatGeneration(message=self._response(call_index))])


class _AsyncClient:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: Any) -> bool:
        return False


class FakeGateway:
    def __init__(self, root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> None:
        self.root = Path(root)
        self.task = "a" * 32
        self.units = {"P1"}
        self.booklet = {
            "inventory": {"source_ids": ["main"]},
            "units": [{"unit_id": "P1", "signals": {}}],
        }
        self.delivery = None
        self.gaps: list[dict[str, Any]] = []
        self.lead_tools: list[Any] = []

    async def bind(self, source: str, references: dict[str, str]) -> dict[str, Any]:
        return self.booklet

    def available(self, role: str, scope: Any = None) -> list[Any]:
        if role == "lead":
            return list(self.lead_tools)
        return []


class _RecordCountInput(BaseModel):
    count: int
    unit_id: str
    source_ref: dict[str, Any]
    basis: str
    difference_basis: str | None = None


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    return AgentSettings(_env_file=None, **kwargs)


def _booklet(units: int, references: int, signals: dict[str, int]) -> dict[str, Any]:
    return {
        "inventory": {"source_ids": ["main", *(f"ref{index}" for index in range(references))]},
        "units": [
            {"unit_id": f"P{index}", "signals": dict(signals)}
            for index in range(1, units + 1)
        ],
    }


def _write_revision(root: Path, revision: int, effective: int | None = None) -> None:
    payload = {"revision": revision}
    if effective is not None and effective != revision:
        payload["effective_revision"] = effective
    (root / "workspace_revision.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )


def _wiring_pdf(path: Path, labels: tuple[str, ...] = ("Q1-01(2)",)) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    with pymupdf.open() as document:
        for label in labels:
            page = document.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), label, fontsize=8)
        document.save(path)


def _tool_message(name: str, payload: dict[str, Any], *, call_id: str, error: bool = False) -> ToolMessage:
    return ToolMessage(
        content=json.dumps(payload, ensure_ascii=False),
        tool_call_id=call_id,
        name=name,
        status="error" if error else "success",
    )


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _messages_text(messages: list[Any]) -> str:
    parts: list[str] = []
    for message in messages:
        content = getattr(message, "content", message)
        parts.append(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str))
    return "\n".join(parts)


def _actions(root: Path) -> list[dict[str, Any]]:
    path = root / "actions.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _stale_delivery() -> DeliveryReceipt:
    return DeliveryReceipt(
        version="stale-version",
        status="completed",
        input_hashes={},
        inputs_digest="a" * 64,
        result={},
        decision="stale conclusion",
        provenance={},
    )


def _install_fake_runtime(
    monkeypatch: pytest.MonkeyPatch,
    gateways: list[FakeGateway],
    lead_tools: list[Any] | None = None,
) -> None:
    def gateway_factory(root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> FakeGateway:
        gateway = FakeGateway(root, client, settings, expected, progress)
        gateway.lead_tools = list(lead_tools or [])
        gateways.append(gateway)
        return gateway

    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", gateway_factory)


def test_agent_settings_exposes_budget_deadline_and_experience_fields(tmp_path: Path) -> None:
    defaults = _settings()
    assert defaults.task_timeout_seconds == 3600.0
    assert defaults.job_started_at is None
    assert defaults.experience_dir is None

    configured = _settings(
        task_timeout_seconds=12.5,
        job_started_at=1700000000.0,
        experience_dir=tmp_path,
    )
    assert configured.task_timeout_seconds == 12.5
    assert configured.job_started_at == 1700000000.0
    assert configured.experience_dir == tmp_path

    with pytest.raises(ValidationError):
        _settings(task_timeout_seconds=-1)
    with pytest.raises(ValidationError):
        _settings(job_started_at=-1)


def test_task_budget_complexity_progress_adjustment_and_no_progress_feedback(tmp_path: Path) -> None:
    clock = [1000.0]
    settings = _settings(
        max_model_calls=120,
        max_tool_calls=400,
        task_timeout_seconds=100.0,
        job_started_at=1000.0,
    )
    simple_root = tmp_path / "simple"
    complex_root = tmp_path / "complex"
    simple_root.mkdir()
    complex_root.mkdir()
    simple = _booklet(1, 0, {})
    complex_booklet = _booklet(8, 2, {
        "label_count": 20,
        "access_headings": 5,
        "mppt_tokens": 4,
        "word_count": 600,
        "raster_fraction": 0.5,
    })

    simple_budget = TaskBudget(simple_root, settings, simple, clock=lambda: clock[0])
    complex_budget = TaskBudget(complex_root, settings, complex_booklet, clock=lambda: clock[0])
    assert simple_budget.snapshot()["limits"] == {"model_calls": 24, "tool_calls": 72}
    assert complex_budget.snapshot()["limits"]["model_calls"] > 24
    assert complex_budget.snapshot()["complexity"]["units"] == 8
    assert complex_budget.snapshot()["complexity"]["references"] == 2

    for revision in range(1, 4):
        clock[0] += 1.0
        _write_revision(simple_root, revision)
        events = simple_budget.after_tool_call("lead", "view_unit", None)
        if revision == 3:
            assert any(event["event"] == "budget_adjusted" for event in events)

    adjusted = simple_budget.snapshot()
    assert adjusted["limits"] == {"model_calls": 30, "tool_calls": 90}
    assert adjusted["budget_adjustments"] == 1
    assert adjusted["progress_events"] == 3
    assert adjusted["no_progress_turns"] == 0

    simple_budget.begin_model_call("lead")
    simple_budget.begin_model_call("lead")
    simple_budget.begin_model_call("lead")
    stalled = simple_budget.snapshot()
    assert stalled["no_progress_turns"] == 2
    note = format_budget_note(stalled)
    assert "连续无进展回合 2" in note
    assert "硬截止余" in note
    assert "尚未记录预期组串数" in note

    clock[0] += 1.0
    _write_revision(simple_root, 4)
    simple_budget.begin_model_call("lead")
    assert simple_budget.snapshot()["no_progress_turns"] == 0


def test_task_budget_parses_only_record_string_count_results(tmp_path: Path, monkeypatch) -> None:
    import pv_agent.budget as budget_module

    budget = TaskBudget(tmp_path, _settings(task_timeout_seconds=100.0), _booklet(1, 0, {}))
    seen = []
    original = budget_module._tool_payload

    def counting(result):
        seen.append(result)
        return original(result)

    monkeypatch.setattr(budget_module, "_tool_payload", counting)
    budget.after_tool_call("lead", "query_primitives", ToolMessage(
        content=json.dumps({"records": [{"text": "x" * 2000}]}),
        tool_call_id="query-tool",
        name="query_primitives",
    ))
    assert seen == []

    budget.after_tool_call("lead", "record_string_count", ToolMessage(
        content=json.dumps({"count": 12, "revision": 1, "changed": False}),
        tool_call_id="count-tool",
        name="record_string_count",
    ))
    assert len(seen) == 1
    assert budget.snapshot()["expected_string_count"] == 12


def test_budget_note_is_appended_to_tail_without_changing_system_prompt():
    from langchain_core.messages import HumanMessage, SystemMessage

    class Request:
        def __init__(self, messages):
            self.messages = messages

        def override(self, *, messages):
            return Request(messages)

    request = Request([SystemMessage(content="STABLE_SYSTEM"), HumanMessage(content="TASK")])
    updated = runtime._with_budget_note(request, "【任务预算与进展】NOTE")
    assert updated.messages[0].content == "STABLE_SYSTEM"
    assert updated.messages[-1].content == "TASK\n\n【任务预算与进展】NOTE"
    assert len(updated.messages) == 2

    tool_tail = Request([
        SystemMessage(content="STABLE_SYSTEM"),
        ToolMessage(content="{} ", tool_call_id="tool-1"),
    ])
    appended = runtime._with_budget_note(tool_tail, "NOTE")
    assert appended.messages[0].content == "STABLE_SYSTEM"
    assert appended.messages[1].content == "{} "
    assert len(appended.messages) == 3
    assert appended.messages[-1].content == "NOTE"


def test_budget_middleware_offloads_reservation_from_event_loop(tmp_path: Path, monkeypatch) -> None:
    budget = TaskBudget(tmp_path, _settings(model_retries=0, task_timeout_seconds=30.0))
    seen: list[int] = []
    original = budget.begin_model_call

    def slow_begin(role):
        seen.append(threading.get_ident())
        time.sleep(0.12)
        return original(role)

    monkeypatch.setattr(budget, "begin_model_call", slow_begin)
    middleware = runtime._TaskBudgetMiddleware(budget, agent_kind="main", agent_role="lead")

    async def handler(request):
        return "ok"

    async def exercise() -> None:
        task = asyncio.create_task(middleware.awrap_model_call(object(), handler))
        ticks = 0
        while not task.done():
            ticks += 1
            await asyncio.sleep(0.01)
        assert await task == "ok"
        assert seen and seen[0] != threading.get_ident()
        assert ticks >= 5

    asyncio.run(exercise())


def test_task_budget_monitors_record_string_count_revisions(tmp_path: Path) -> None:
    clock = [2000.0]
    settings = _settings(task_timeout_seconds=100.0, job_started_at=2000.0)
    budget = TaskBudget(tmp_path, settings, _booklet(1, 0, {}), clock=lambda: clock[0])

    _write_revision(tmp_path, 1)
    first_events = budget.after_tool_call(
        "lead",
        "record_string_count",
        _tool_message(
            "record_string_count",
            {"count": 10, "revision": 1, "changed": False},
            call_id="count-1",
        ),
    )
    assert any(event["event"] == "expected_string_count_revision" for event in first_events)
    state = budget.snapshot()
    assert state["expected_string_count"] == 10
    assert state["string_count_revision"] == 1
    assert state["string_count_changes"] == 0

    _write_revision(tmp_path, 2)
    second_events = budget.after_tool_call(
        "lead",
        "record_string_count",
        _tool_message(
            "record_string_count",
            {"count": 11, "revision": 2, "changed": True},
            call_id="count-2",
        ),
    )
    assert any(event["event"] == "expected_string_count_revision" and event["changed"] for event in second_events)
    state = budget.snapshot()
    assert state["expected_string_count"] == 11
    assert state["string_count_revision"] == 2
    assert state["string_count_changes"] == 1

    budget.after_tool_call(
        "lead",
        "record_string_count",
        _tool_message("record_string_count", {"error": "invalid source_ref"}, call_id="count-3"),
    )
    assert budget.snapshot()["expected_string_count"] == 11
    assert budget.snapshot()["string_count_revision"] == 2


def test_task_budget_shared_limits_persist_and_allow_parallel_reservations(tmp_path: Path) -> None:
    clock = [1000.0]
    settings = _settings(
        max_model_calls=2,
        max_tool_calls=2,
        task_timeout_seconds=100.0,
        job_started_at=1000.0,
    )
    budget = TaskBudget(tmp_path, settings, _booklet(1, 0, {}), clock=lambda: clock[0])

    budget.begin_model_call("lead")
    budget.reserve_tool_call("general-purpose")
    budget.begin_model_call("reviewer")
    snapshot = budget.snapshot()
    assert snapshot["used"] == {"model_calls": 2, "tool_calls": 1}
    assert snapshot["role_calls"] == {
        "lead": {"model_calls": 1, "tool_calls": 0},
        "subagent": {"model_calls": 1, "tool_calls": 1},
    }
    with pytest.raises(TaskBudgetExceeded) as exceeded:
        budget.begin_model_call("lead")
    assert exceeded.value.reason == "model_call_limit"
    assert exceeded.value.problem()["type"] == "budget_exceeded"

    resumed = TaskBudget(tmp_path, settings, _booklet(1, 0, {}), clock=lambda: clock[0])
    assert resumed.snapshot()["used"] == {"model_calls": 2, "tool_calls": 1}
    with pytest.raises(TaskBudgetExceeded) as resumed_exceeded:
        resumed.begin_model_call("subagent")
    assert resumed_exceeded.value.reason == "model_call_limit"
    resumed.reserve_tool_call("lead")
    with pytest.raises(TaskBudgetExceeded) as tool_exceeded:
        resumed.reserve_tool_call("analyst")
    assert tool_exceeded.value.reason == "tool_call_limit"

    earlier = settings.model_copy(update={"job_started_at": 900.0})
    earlier_budget = TaskBudget(tmp_path, earlier, _booklet(1, 0, {}), clock=lambda: clock[0])
    assert earlier_budget.snapshot()["started_at"] == 900.0

    async def parallel_reservations() -> None:
        parallel_root = tmp_path / "parallel"
        parallel_root.mkdir()
        parallel = TaskBudget(parallel_root, settings, _booklet(1, 0, {}), clock=lambda: clock[0])

        async def reserve() -> None:
            await asyncio.sleep(0)
            parallel.reserve_tool_call("general-purpose")

        results = await asyncio.gather(reserve(), reserve(), reserve(), return_exceptions=True)
        assert sum(isinstance(item, TaskBudgetExceeded) for item in results) == 1
        assert parallel.snapshot()["used"]["tool_calls"] == 2

    asyncio.run(parallel_reservations())


def test_task_budget_deadline_classification_and_cancellation(tmp_path: Path) -> None:
    async def exercise() -> None:
        timeout_root = tmp_path / "timeout"
        inner_root = tmp_path / "inner"
        cancel_root = tmp_path / "cancel"
        for root in (timeout_root, inner_root, cancel_root):
            root.mkdir()

        timeout_budget = TaskBudget(
            timeout_root,
            _settings(task_timeout_seconds=0.05, job_started_at=time.time()),
            _booklet(1, 0, {}),
        )
        with pytest.raises(TaskBudgetExceeded) as exceeded:
            await timeout_budget.run_until_deadline(lambda: asyncio.sleep(1.0))
        problem = exceeded.value.problem()
        assert problem["type"] == "task_timeout"
        assert problem["reason"] == "deadline_exceeded"
        assert problem["timeout_seconds"] == 0.05
        assert problem["started_at"]
        assert problem["deadline_at"]

        inner_budget = TaskBudget(
            inner_root,
            _settings(task_timeout_seconds=5.0, job_started_at=time.time()),
            _booklet(1, 0, {}),
        )

        async def inner_timeout() -> None:
            await asyncio.sleep(0)
            raise TimeoutError("inner model timeout")

        with pytest.raises(TimeoutError, match="inner model timeout"):
            await inner_budget.run_until_deadline(inner_timeout)

        cancel_budget = TaskBudget(
            cancel_root,
            _settings(task_timeout_seconds=30.0, job_started_at=time.time()),
            _booklet(1, 0, {}),
        )
        pending = asyncio.create_task(cancel_budget.run_until_deadline(lambda: asyncio.sleep(10.0)))
        await asyncio.sleep(0.02)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    asyncio.run(exercise())


def test_load_skill_files_adds_verified_experience_with_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pv_agent.experience as experience

    seen: list[Path | None] = []

    def fake_experience(directory: Path | None) -> dict[str, str]:
        seen.append(directory)
        return {
            "/skills/verified-method/SKILL.md": "verified generic method body",
            "/skills/../escape/SKILL.md": "escape",
            "/tmp/outside/SKILL.md": "outside",
            "/skills/pv-booklet/SKILL.md": "collision body",
            "/skills/too-large/SKILL.md": "x" * 5000,
        }

    monkeypatch.setattr(experience, "load_verified_experience", fake_experience)
    settings = _settings(experience_dir=tmp_path, skill_max_bytes=4096, skill_max_count=32)
    files, warnings = runtime.load_skill_files(settings)
    assert seen == [tmp_path]
    assert "/skills/verified-method/SKILL.md" in files
    assert "verified generic method body" in json.dumps(files["/skills/verified-method/SKILL.md"], ensure_ascii=False)
    assert "/skills/../escape/SKILL.md" not in files
    assert "/tmp/outside/SKILL.md" not in files
    assert "collision body" not in json.dumps(files["/skills/pv-booklet/SKILL.md"], ensure_ascii=False)
    assert "/skills/too-large/SKILL.md" not in files
    assert any("safe absolute /skills/ path" in warning for warning in warnings)
    assert any("already exists in bundled skills" in warning for warning in warnings)
    assert any("exceeds 4096 bytes" in warning for warning in warnings)

    small_files, warnings = runtime.load_skill_files(settings.model_copy(update={"skill_max_bytes": 16}))
    assert "/skills/pv-booklet/SKILL.md" not in small_files
    assert any("already exists in bundled skills" in warning for warning in warnings)

    limited = _settings(experience_dir=tmp_path, skill_max_count=1)
    limited_files, limited_warnings = runtime.load_skill_files(limited)
    assert "/skills/verified-method/SKILL.md" not in limited_files
    assert any("skill count limit 1 reached" in warning for warning in limited_warnings)


def test_run_booklet_real_entry_executes_budget_context_and_audits_roles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    gateways: list[FakeGateway] = []
    _install_fake_runtime(monkeypatch, gateways)
    model = ScriptedChatModel(responses=[
        _tool_call(
            "task",
            {
                "description": "inspect the assigned original view",
                "subagent_type": "general-purpose",
                "unit_ids": ["P1"],
            },
            "task-1",
        ),
        "SUBAGENT_OBSERVED",
        "MAIN_DONE",
    ])
    settings = _settings(task_timeout_seconds=60.0, max_model_calls=20, max_tool_calls=50)

    review = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        settings,
        None,
        "thread-budget-main-sub",
        None,
        lambda status, data: None,
        model=model,
    ))

    assert review.delivery is None
    assert {item["type"] for item in review.problems} == {"incomplete"}
    assert len(gateways) == 1
    state = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
    assert state["used"] == {"model_calls": 3, "tool_calls": 1}
    assert state["role_calls"] == {
        "lead": {"model_calls": 2, "tool_calls": 1},
        "subagent": {"model_calls": 1, "tool_calls": 0},
    }

    assert len(model.calls) == 3
    assert "【任务预算与进展】" in _messages_text(model.calls[0]["messages"])
    assert "硬截止余" in _messages_text(model.calls[0]["messages"])
    assert "【任务预算与进展】" not in _messages_text(model.calls[1]["messages"])
    assert "【任务预算与进展】" in _messages_text(model.calls[2]["messages"])

    model_actions = [item for item in _actions(tmp_path) if item.get("tool") == "model_call"]
    assert [(item.get("agent_kind"), item.get("agent_role")) for item in model_actions] == [
        ("main", "lead"),
        ("subagent", "general-purpose"),
        ("main", "lead"),
    ]


def test_run_booklet_real_entry_monitors_record_string_count_revisions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    previous: list[int | None] = [None]
    revision = [0]

    async def record_string_count(
        count: int,
        unit_id: str,
        source_ref: dict[str, Any],
        basis: str,
        difference_basis: str | None = None,
    ) -> str:
        revision[0] += 1
        changed = previous[0] is not None and previous[0] != count
        previous[0] = count
        _write_revision(tmp_path, revision[0])
        return json.dumps({
            "count": count,
            "revision": revision[0],
            "changed": changed,
        })

    record_tool = StructuredTool.from_function(
        coroutine=record_string_count,
        name="record_string_count",
        description="record the expected whole-booklet string count",
        args_schema=_RecordCountInput,
    )
    gateways: list[FakeGateway] = []
    _install_fake_runtime(monkeypatch, gateways, lead_tools=[record_tool])
    source_ref = {
        "source_id": "main",
        "unit_id": "P1",
        "page": 1,
        "layout": "page",
        "coordinate_frame": "page",
        "bbox": [0.0, 0.0, 10.0, 10.0],
    }
    model = ScriptedChatModel(responses=[
        _tool_call(
            "record_string_count",
            {"count": 10, "unit_id": "P1", "source_ref": source_ref, "basis": "drawing overview"},
            "count-1",
        ),
        _tool_call(
            "record_string_count",
            {
                "count": 11,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "actual wiring paths",
                "difference_basis": "table declared 10 but drawing has 11 paths",
            },
            "count-2",
        ),
        "COUNT_RECORDED",
    ])
    settings = _settings(task_timeout_seconds=60.0, max_model_calls=20, max_tool_calls=50)

    review = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        settings,
        10,
        "thread-budget-count",
        None,
        lambda status, data: None,
        model=model,
    ))

    assert review.delivery is None
    state = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
    assert state["expected_string_count"] == 11
    assert state["string_count_revision"] == 2
    assert state["string_count_changes"] == 1
    assert "已记录预期组串数 10（修订 1）" in _messages_text(model.calls[1]["messages"])
    assert "已记录预期组串数 11（修订 2）" in _messages_text(model.calls[2]["messages"])


def test_run_booklet_timeout_interrupts_subtask_and_preserves_budget_for_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    gateways: list[FakeGateway] = []
    _install_fake_runtime(monkeypatch, gateways)

    async def exercise() -> None:
        started = asyncio.Event()
        first_model = ScriptedChatModel(
            responses=[
                _tool_call(
                    "task",
                    {
                        "description": "blocked investigation",
                        "subagent_type": "general-purpose",
                        "unit_ids": ["P1"],
                    },
                    "task-timeout",
                ),
                "NEVER_REACHED",
            ],
            block_at={1},
            block_seconds=10.0,
            started_event=started,
        )
        settings = _settings(
            task_timeout_seconds=1.5,
            job_started_at=time.time(),
            max_model_calls=3,
            max_tool_calls=10,
        )

        first = await runtime.run_booklet(
            tmp_path,
            "book.pdf",
            {},
            settings,
            None,
            "thread-budget-timeout",
            None,
            lambda status, data: None,
            model=first_model,
        )
        assert started.is_set()
        assert first.delivery is None
        assert len(first_model.calls) == 2
        assert first_model.cancelled == 1
        assert first.problems[0]["type"] == "task_timeout"
        assert first.problems[0]["reason"] == "deadline_exceeded"
        assert first.problems[0]["timeout_seconds"] == 1.5
        assert not (tmp_path / "accepted.json").exists()
        state = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
        assert state["used"] == {"model_calls": 2, "tool_calls": 1}
        assert state["role_calls"] == {
            "lead": {"model_calls": 1, "tool_calls": 1},
            "subagent": {"model_calls": 1, "tool_calls": 0},
        }

        recovery_settings = settings.model_copy(update={"task_timeout_seconds": 30.0})
        recovery_model = ScriptedChatModel(responses=["RECOVERED"])
        recovered = await runtime.run_booklet(
            tmp_path,
            "book.pdf",
            {},
            recovery_settings,
            None,
            "thread-budget-timeout",
            None,
            lambda status, data: None,
            model=recovery_model,
        )
        assert recovered.delivery is None
        assert recovered.problems[0]["type"] == "incomplete"
        assert len(recovery_model.calls) == 1
        state = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
        assert state["used"]["model_calls"] == 3

    asyncio.run(exercise())


def test_run_booklet_expired_budget_does_not_reuse_accepted_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    (tmp_path / "accepted.json").write_text(_stale_delivery().model_dump_json(), encoding="utf-8")
    gateways: list[FakeGateway] = []
    _install_fake_runtime(monkeypatch, gateways)
    model = ScriptedChatModel(responses=["SHOULD_NOT_RUN"])
    settings = _settings(task_timeout_seconds=1.0, job_started_at=time.time() - 5.0)

    review = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        settings,
        None,
        "thread-budget-expired",
        None,
        lambda status, data: None,
        model=model,
    ))

    assert review.delivery is None
    assert review.problems[0]["type"] == "task_timeout"
    assert model.calls == []
    assert gateways == []


def test_run_booklet_does_not_swallow_external_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    gateways: list[FakeGateway] = []
    _install_fake_runtime(monkeypatch, gateways)

    async def exercise() -> None:
        started = asyncio.Event()
        model = ScriptedChatModel(
            responses=["NEVER"],
            block_at={0},
            block_seconds=10.0,
            started_event=started,
        )
        task = asyncio.create_task(runtime.run_booklet(
            tmp_path,
            "book.pdf",
            {},
            _settings(task_timeout_seconds=30.0),
            None,
            "thread-budget-cancel",
            None,
            lambda status, data: None,
            model=model,
        ))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert model.cancelled == 1
        assert not (tmp_path / "accepted.json").exists()
        assert all(item.get("type") != "task_timeout" for item in _actions(tmp_path))

    asyncio.run(exercise())


def test_run_booklet_closes_telemetry_client_after_nested_execute(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    gateways: list[FakeGateway] = []
    _install_fake_runtime(monkeypatch, gateways)

    class TelemetryClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def flush(self) -> None:
            self.calls.append("flush")

        def shutdown(self) -> None:
            self.calls.append("shutdown")

    client = TelemetryClient()
    original_telemetry = runtime._telemetry
    monkeypatch.setattr(
        runtime,
        "_telemetry",
        lambda settings, audit: (original_telemetry(settings, audit)[0], client),
    )

    review = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        _settings(task_timeout_seconds=30.0),
        None,
        "thread-telemetry-close",
        None,
        lambda status, data: None,
        model=ScriptedChatModel(responses=["DONE"]),
    ))

    assert review.delivery is None
    assert client.calls == ["flush", "shutdown"]


def test_task_budget_counts_only_effective_revision_advances(tmp_path: Path) -> None:
    clock = [4000.0]
    settings = _settings(
        max_model_calls=120,
        max_tool_calls=400,
        task_timeout_seconds=100.0,
        job_started_at=4000.0,
    )
    root = tmp_path / "task"
    root.mkdir()
    budget = TaskBudget(root, settings, _booklet(1, 0, {}), clock=lambda: clock[0])

    _write_revision(root, 1)
    budget.after_tool_call("lead", "view_unit", None)
    assert budget.snapshot()["progress_events"] == 1

    for revision in (2, 3):
        clock[0] += 1.0
        _write_revision(root, revision, effective=1)
        assert budget.after_tool_call("lead", "view_unit", None) == []
        assert budget.snapshot()["progress_events"] == 1
    assert budget.snapshot()["budget_adjustments"] == 0
    assert budget.snapshot()["limits"] == {"model_calls": 24, "tool_calls": 72}

    _write_revision(root, 4, effective=2)
    budget.after_tool_call("lead", "view_unit", None)
    _write_revision(root, 5, effective=3)
    events = budget.after_tool_call("lead", "view_unit", None)
    assert any(event["event"] == "budget_adjusted" for event in events)
    assert budget.snapshot()["progress_events"] == 3
    assert budget.snapshot()["budget_adjustments"] == 1
    assert budget.snapshot()["limits"] == {"model_calls": 30, "tool_calls": 90}

    resumed = TaskBudget(root, settings, _booklet(1, 0, {}), clock=lambda: clock[0])
    assert resumed.snapshot()["progress_events"] == 3
    _write_revision(root, 6, effective=3)
    assert resumed.after_tool_call("lead", "view_unit", None) == []
    assert resumed.snapshot()["progress_events"] == 3
    _write_revision(root, 7, effective=4)
    resumed.after_tool_call("lead", "view_unit", None)
    assert resumed.snapshot()["progress_events"] == 4
    assert resumed.snapshot()["budget_adjustments"] == 1

    invalid_root = tmp_path / "invalid"
    invalid_root.mkdir()
    _write_revision(invalid_root, 2, effective=3)
    with pytest.raises(ValueError, match="no greater than revision"):
        TaskBudget(invalid_root, settings, _booklet(1, 0, {}), clock=lambda: clock[0])


def test_real_gateway_duplicate_views_and_classifications_do_not_advance_budget(
    tmp_path: Path,
) -> None:
    from pv_agent.gateway import Gateway, client_for

    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    settings = _settings(
        max_model_calls=120,
        max_tool_calls=400,
        task_timeout_seconds=120.0,
    )
    budget = TaskBudget(tmp_path, settings)

    async def exercise() -> None:
        gateway = Gateway(tmp_path, client_for(tmp_path), settings, None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            budget.configure_booklet(gateway.booklet)
            initial = budget.snapshot()

            async def call(role: str, name: str, args: dict[str, Any], scope: Any) -> Any:
                budget.reserve_tool_call(role)
                result = await gateway.invoke(role, name, args, scope)
                budget.after_tool_call(role, name, result)
                return result

            task_dir = tmp_path / "runs" / gateway.task
            for _ in range(3):
                blocks = await call("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
                assert [block["type"] for block in blocks] == ["text", "image_url"]
            units = json.loads((task_dir / "units.json").read_text(encoding="utf-8"))
            assert len(units["views"]) == 1
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 3,
                "effective_revision": 1,
            }
            snapshot = budget.snapshot()
            assert snapshot["progress_events"] == 1
            assert snapshot["budget_adjustments"] == 0
            assert snapshot["limits"] == initial["limits"]
            assert snapshot["used"]["tool_calls"] == 3

            decisions = {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible wiring"},
            }
            first = json.loads(await call(
                "lead", "classify_units", {"units": decisions}, gateway.units
            ))
            assert first["result_invalidated"] is True
            for _ in range(2):
                repeated = json.loads(await call(
                    "lead", "classify_units", {"units": decisions}, gateway.units
                ))
                assert repeated["result_invalidated"] is False
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 6,
                "effective_revision": 2,
            }
            snapshot = budget.snapshot()
            assert snapshot["progress_events"] == 2
            assert snapshot["budget_adjustments"] == 0
            assert snapshot["used"]["tool_calls"] == 6

            async def duplicate_view() -> Any:
                return await call("lead", "view_unit", {"unit_id": "P1"}, gateway.units)

            parallel = await asyncio.gather(*(duplicate_view() for _ in range(3)))
            assert all([block["type"] for block in blocks] == ["text", "image_url"]
                       for blocks in parallel)
            assert budget.snapshot()["progress_events"] == 2
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 9,
                "effective_revision": 2,
            }

            shared = await call("analyst", "view_unit", {"unit_id": "P1"}, {"P1"})
            assert [block["type"] for block in shared] == ["text", "image_url"]
            assert budget.snapshot()["progress_events"] == 2

            new_view = await call("analyst", "view_unit", {"unit_id": "P2"}, {"P2"})
            assert [block["type"] for block in new_view] == ["text", "image_url"]
            snapshot = budget.snapshot()
            assert snapshot["progress_events"] == 3
            assert snapshot["budget_adjustments"] == 1
            assert snapshot["limits"]["model_calls"] > initial["limits"]["model_calls"]
            assert snapshot["limits"]["tool_calls"] > initial["limits"]["tool_calls"]
            assert snapshot["used"]["tool_calls"] == 11
            units = json.loads((task_dir / "units.json").read_text(encoding="utf-8"))
            assert len(units["views"]) == 2
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 11,
                "effective_revision": 3,
            }

    asyncio.run(exercise())


def test_real_gateway_reviewer_evidence_and_restart_keep_effective_progress(
    tmp_path: Path,
) -> None:
    from pv_agent.gateway import Gateway, client_for

    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    settings = _settings(
        max_model_calls=120,
        max_tool_calls=400,
        task_timeout_seconds=120.0,
    )
    budget = TaskBudget(tmp_path, settings)

    async def exercise() -> None:
        gateway = Gateway(tmp_path, client_for(tmp_path), settings, None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            budget.configure_booklet(gateway.booklet)
            task_id = gateway.task
            task_dir = tmp_path / "runs" / task_id

            budget.reserve_tool_call("lead")
            blocks = await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            assert [block["type"] for block in blocks] == ["text", "image_url"]
            budget.after_tool_call("lead", "view_unit", blocks)
            assert budget.snapshot()["progress_events"] == 1

            with gateway.review_session():
                for _ in range(2):
                    budget.reserve_tool_call("reviewer")
                    blocks = await gateway.invoke(
                        "reviewer", "view_unit", {"unit_id": "P1"}, {"P1"}
                    )
                    assert [block["type"] for block in blocks] == ["text", "image_url"]
                    budget.after_tool_call("reviewer", "view_unit", blocks)
                evidence = json.loads((task_dir / "independent_review.json").read_text(encoding="utf-8"))
                assert len(evidence["views"]) == 1
                assert budget.snapshot()["progress_events"] == 2
            assert not gateway._review_view_keys

            with gateway.review_session():
                budget.reserve_tool_call("reviewer")
                blocks = await gateway.invoke(
                    "reviewer", "view_unit", {"unit_id": "P1"}, {"P1"}
                )
                assert [block["type"] for block in blocks] == ["text", "image_url"]
                budget.after_tool_call("reviewer", "view_unit", blocks)
            assert not gateway._review_view_keys
            evidence = json.loads((task_dir / "independent_review.json").read_text(encoding="utf-8"))
            assert len(evidence["views"]) == 2
            assert budget.snapshot()["progress_events"] == 3
            assert budget.snapshot()["budget_adjustments"] == 1
            units = json.loads((task_dir / "units.json").read_text(encoding="utf-8"))
            assert len(units["views"]) == 1
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 4,
                "effective_revision": 3,
            }

        resumed_budget = TaskBudget(tmp_path, settings)
        assert resumed_budget.snapshot()["progress_events"] == 3
        assert resumed_budget.snapshot()["budget_adjustments"] == 1
        resumed = Gateway(tmp_path, client_for(tmp_path), settings, None, lambda status, data: None)
        async with resumed.client:
            await resumed.bind("book.pdf", {})
            assert resumed.task == task_id

            resumed_budget.reserve_tool_call("lead")
            blocks = await resumed.invoke("lead", "view_unit", {"unit_id": "P1"}, resumed.units)
            assert [block["type"] for block in blocks] == ["text", "image_url"]
            resumed_budget.after_tool_call("lead", "view_unit", blocks)
            assert resumed_budget.snapshot()["progress_events"] == 3
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 5,
                "effective_revision": 3,
            }

            resumed_budget.reserve_tool_call("analyst")
            blocks = await resumed.invoke("analyst", "view_unit", {"unit_id": "P2"}, {"P2"})
            assert [block["type"] for block in blocks] == ["text", "image_url"]
            resumed_budget.after_tool_call("analyst", "view_unit", blocks)
            assert resumed_budget.snapshot()["progress_events"] == 4
            assert resumed_budget.snapshot()["budget_adjustments"] == 1
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {
                "revision": 6,
                "effective_revision": 4,
            }
            units = json.loads((task_dir / "units.json").read_text(encoding="utf-8"))
            assert len(units["views"]) == 2
            evidence = json.loads((task_dir / "independent_review.json").read_text(encoding="utf-8"))
            assert len(evidence["views"]) == 2

    asyncio.run(exercise())


def test_call_reservations_survive_snapshot_rollback_and_reject_stale_attempt(tmp_path):
    from types import SimpleNamespace
    from pv_service.database import Repository
    from pv_agent.budget import CALL_LEDGER, TaskBudget
    from pv_agent.settings import AgentSettings

    repo = Repository(SimpleNamespace(database_url="sqlite://"))
    repo.create("user", "project", "job", {}, None)
    settings = AgentSettings(_env_file=None)
    repo.claim("job", "first")
    token = CALL_LEDGER.set(lambda previous, **kwargs: repo.call_budget("job", "first", previous, **kwargs))
    try:
        budget = TaskBudget(tmp_path, settings)
        budget.begin_model_call("lead")
        before = budget.path.read_bytes()
        budget.begin_model_call("lead")
        budget.reserve_tool_call("analyst")
        budget.path.write_bytes(before)
    finally:
        CALL_LEDGER.reset(token)
    repo.claim("job", "retry")
    assert repo.call_budget("job", "first", {}) is None
    token = CALL_LEDGER.set(lambda previous, **kwargs: repo.call_budget("job", "retry", previous, **kwargs))
    try:
        restored = TaskBudget(tmp_path, settings)
        assert restored.snapshot()["used"] == {"model_calls": 2, "tool_calls": 1}
    finally:
        CALL_LEDGER.reset(token)


def test_station_shared_budget_carries_sql_totals_across_twelve_booklets(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from pv_agent.budget import CALL_LEDGER
    from pv_agent.delivery import Review
    from pv_agent.station_runtime import run_station
    from pv_service.database import Repository

    station_root = tmp_path / "station"
    station_root.mkdir()
    booklets = []
    for index in range(12):
        name = f"booklet-{index}.pdf"
        (station_root / name).write_bytes(b"input")
        booklets.append({"booklet_id": f"booklet-{index}", "source": name, "references": []})
    station_job = {
        "schema_version": 1,
        "job_id": "station-budget",
        "project": "site",
        "expected": None,
        "booklets": booklets,
    }
    repository = Repository(SimpleNamespace(database_url="sqlite://"))
    repository.create("user", "project", "station-budget", {}, None)
    repository.claim("station-budget", "attempt-1")
    calls = []

    async def booklet_runtime(
        booklet_root, source, references, settings, expected, thread_id, checkpointer, progress, **kwargs
    ):
        calls.append(booklet_root.name)
        budget = TaskBudget(booklet_root, settings)
        for _ in range(3):
            budget.begin_model_call("lead")
        return Review([{"type": "scripted_booklet_stop", "source": source}])

    settings = _settings(
        max_model_calls=36,
        max_tool_calls=120,
        model_retries=0,
    )
    token = CALL_LEDGER.set(
        lambda previous, **kwargs: repository.call_budget(
            "station-budget", "attempt-1", previous, **kwargs
        )
    )
    try:
        result = asyncio.run(run_station(
            station_root,
            station_job,
            settings,
            None,
            "station-budget",
            None,
            lambda status, data: None,
            booklet_runtime=booklet_runtime,
        ))
    finally:
        CALL_LEDGER.reset(token)

    assert calls == [f"booklet-{index}" for index in range(12)]
    assert [problem["type"] for problem in result.problems] == ["scripted_booklet_stop"] * 12
    assert repository.call_budget("station-budget", "attempt-1", {})["lead"]["model_calls"] == 36
    saved = json.loads((station_root / "booklets" / "booklet-11" / "task_budget.json").read_text(
        encoding="utf-8"
    ))
    assert saved["shared_hard_limits"] is True
    assert saved["limits"] == {"model_calls": 36, "tool_calls": 120}
    assert saved["used"] == {"model_calls": 36, "tool_calls": 0}


def test_station_shared_budget_persisted_retry_keeps_hard_limits_and_sql_counts(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from pv_agent.budget import CALL_LEDGER, station_shared_budget
    from pv_service.database import Repository

    repository = Repository(SimpleNamespace(database_url="sqlite://"))
    repository.create("user", "project", "station-retry", {}, None)
    repository.claim("station-retry", "attempt-1")
    settings = _settings(
        max_model_calls=36,
        max_tool_calls=120,
        model_retries=0,
    )
    token = CALL_LEDGER.set(
        lambda previous, **kwargs: repository.call_budget(
            "station-retry", "attempt-1", previous, **kwargs
        )
    )
    try:
        with station_shared_budget():
            budget = TaskBudget(
                tmp_path,
                settings,
                _booklet(8, 2, {"label_count": 40, "access_headings": 8}),
            )
            assert budget.snapshot()["limits"] == {"model_calls": 36, "tool_calls": 120}
            budget.configure_booklet(_booklet(1, 0, {}))
            assert budget.snapshot()["limits"] == {"model_calls": 36, "tool_calls": 120}
            budget.begin_model_call("lead")
            stale = budget.path.read_bytes()
            budget.begin_model_call("lead")
            budget.reserve_tool_call("analyst")
            budget.path.write_bytes(stale)
    finally:
        CALL_LEDGER.reset(token)

    repository.claim("station-retry", "attempt-2")
    token = CALL_LEDGER.set(
        lambda previous, **kwargs: repository.call_budget(
            "station-retry", "attempt-2", previous, **kwargs
        )
    )
    try:
        with station_shared_budget():
            restored = TaskBudget(tmp_path, settings, _booklet(1, 0, {}))
            snapshot = restored.snapshot()
            assert snapshot["used"] == {"model_calls": 2, "tool_calls": 1}
            assert snapshot["limits"] == {"model_calls": 36, "tool_calls": 120}
            restored.begin_model_call("lead")
            assert restored.snapshot()["used"] == {"model_calls": 3, "tool_calls": 1}
    finally:
        CALL_LEDGER.reset(token)
    saved = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
    assert saved["shared_hard_limits"] is True
    assert saved["limits"] == {"model_calls": 36, "tool_calls": 120}


def test_batched_call_budget_reduces_transactions_and_flushes_pending(tmp_path):
    from types import SimpleNamespace

    from pv_agent.budget import CALL_LEDGER, TaskBudget
    from pv_service import worker
    from pv_service.database import Repository

    repo = Repository(SimpleNamespace(database_url="sqlite://"))
    repo.create("user", "project", "job-batch", {}, None)
    repo.claim("job-batch", "attempt-1")
    batched = worker._BatchedCallBudget(repo, "job-batch", "attempt-1")
    token = CALL_LEDGER.set(batched)
    try:
        budget = TaskBudget(tmp_path, _settings(task_timeout_seconds=30.0, model_retries=0))
        for _ in range(9):
            budget.begin_model_call("lead")
        stored = repo.call_budget("job-batch", "attempt-1", {})
        assert stored["lead"]["model_calls"] == 8
        assert stored["subagent"]["model_calls"] == 0
        batched.flush()
        stored = repo.call_budget("job-batch", "attempt-1", {})
        assert stored["lead"]["model_calls"] == 9
    finally:
        CALL_LEDGER.reset(token)


def test_task_budget_recovery_round_grants_one_bounded_window(tmp_path):
    clock = {"now": 1000.0}
    settings = _settings(
        task_timeout_seconds=1000.0,
        job_started_at=1000.0,
        max_model_calls=30,
        max_tool_calls=90,
        recovery_round=0,
    )
    budget = TaskBudget(tmp_path, settings, _booklet(1, 0, {}), clock=lambda: clock["now"])
    initial = budget.snapshot()
    base = initial["limits"]
    assert initial["limits"] == base
    for _ in range(3):
        budget.begin_model_call("lead")
    budget.reserve_tool_call("lead")
    used = budget.snapshot()["used"]

    clock["now"] = 1100.0
    recovered_settings = settings.model_copy(
        update={"recovery_round": 1, "job_started_at": clock["now"]}
    )
    recovered = TaskBudget(
        tmp_path, recovered_settings, _booklet(1, 0, {}), clock=lambda: clock["now"]
    )
    snapshot = recovered.snapshot()
    assert snapshot["started_at"] == 1100.0
    assert snapshot["used"] == used
    expected = {key: used[key] + base[key] for key in ("model_calls", "tool_calls")}
    assert snapshot["limits"] == expected

    again = TaskBudget(
        tmp_path, recovered_settings, _booklet(1, 0, {}), clock=lambda: clock["now"]
    )
    assert again.snapshot()["limits"] == expected
    for _ in range(2):
        again.begin_model_call("lead")
    used_second = again.snapshot()["used"]

    clock["now"] = 1200.0
    round_two = TaskBudget(
        tmp_path,
        recovered_settings.model_copy(
            update={"recovery_round": 2, "job_started_at": clock["now"]}
        ),
        _booklet(1, 0, {}),
        clock=lambda: clock["now"],
    )
    second = round_two.snapshot()
    assert second["started_at"] == 1200.0
    assert second["limits"] == {
        key: used_second[key] + base[key] for key in ("model_calls", "tool_calls")
    }


def test_recovery_progress_does_not_shrink_available_budget(tmp_path):
    clock = {"now": 1000.0}
    settings = _settings(
        task_timeout_seconds=1000.0,
        job_started_at=1000.0,
        max_model_calls=3,
        max_tool_calls=3,
        recovery_round=0,
    )
    root = tmp_path / "task"
    root.mkdir()
    budget = TaskBudget(root, settings, _booklet(1, 0, {}), clock=lambda: clock["now"])
    for _ in range(3):
        budget.begin_model_call("lead")
    for _ in range(3):
        budget.reserve_tool_call("lead")
    assert budget.snapshot()["limits"] == {"model_calls": 3, "tool_calls": 3}

    clock["now"] = 1100.0
    recovered_settings = settings.model_copy(
        update={"recovery_round": 1, "job_started_at": clock["now"]}
    )
    recovered = TaskBudget(
        root, recovered_settings, _booklet(1, 0, {}), clock=lambda: clock["now"]
    )
    assert recovered.snapshot()["limits"] == {"model_calls": 6, "tool_calls": 6}
    for revision in (1, 2, 3):
        _write_revision(root, revision)
        recovered.after_tool_call("lead", "view_unit", None)
    assert recovered.snapshot()["progress_events"] == 3
    assert recovered.snapshot()["limits"] == {"model_calls": 6, "tool_calls": 6}
    recovered.begin_model_call("lead")
    assert recovered.snapshot()["used"]["model_calls"] == 4


def test_station_recovery_grants_one_shared_budget_across_booklets(tmp_path):
    from types import SimpleNamespace

    from pv_agent.budget import CALL_LEDGER, station_shared_budget
    from pv_service.database import Repository

    repository = Repository(SimpleNamespace(database_url="sqlite://"))
    repository.create("user", "project", "station-recover", {}, None)
    repository.claim("station-recover", "attempt-1")
    station_root = tmp_path / "station"
    station_root.mkdir()
    roots = [station_root / "booklets" / f"booklet-{index}" for index in range(3)]
    for root in roots:
        root.mkdir(parents=True)
    settings = _settings(
        max_model_calls=3,
        max_tool_calls=3,
        task_timeout_seconds=1000.0,
        job_started_at=1000.0,
        model_retries=0,
        recovery_round=0,
    )
    token = CALL_LEDGER.set(
        lambda previous, **kwargs: repository.call_budget(
            "station-recover", "attempt-1", previous, **kwargs
        )
    )
    try:
        with station_shared_budget(station_root):
            budgets = [
                TaskBudget(root, settings, _booklet(1, 0, {}), clock=lambda: 1000.0)
                for root in roots
            ]
            for _ in range(3):
                budgets[0].begin_model_call("lead")
            for _ in range(3):
                budgets[0].reserve_tool_call("lead")
        recovered_settings = settings.model_copy(
            update={"recovery_round": 1, "job_started_at": 1100.0}
        )
        with station_shared_budget(station_root):
            first = TaskBudget(
                roots[0], recovered_settings, _booklet(1, 0, {}), clock=lambda: 1100.0
            )
            assert first.snapshot()["limits"] == {"model_calls": 6, "tool_calls": 6}
            first.begin_model_call("lead")
        with station_shared_budget(station_root):
            second = TaskBudget(
                roots[1], recovered_settings, _booklet(1, 0, {}), clock=lambda: 1100.0
            )
            assert second.snapshot()["limits"] == {"model_calls": 6, "tool_calls": 6}
            second.begin_model_call("lead")
        with station_shared_budget(station_root):
            third = TaskBudget(
                roots[2], recovered_settings, _booklet(1, 0, {}), clock=lambda: 1100.0
            )
            assert third.snapshot()["limits"] == {"model_calls": 6, "tool_calls": 6}
            third.begin_model_call("lead")
            with pytest.raises(TaskBudgetExceeded):
                third.begin_model_call("lead")
    finally:
        CALL_LEDGER.reset(token)
