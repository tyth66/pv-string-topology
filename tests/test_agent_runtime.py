from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")
pymupdf = pytest.importorskip("pymupdf")
SecretStr = pytest.importorskip("pydantic").SecretStr

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

import pi_script
from pv_agent import runtime
from pv_agent.settings import AgentSettings


class RecordingModel(BaseChatModel):
    responses: list[Any]
    calls: list[dict[str, Any]] = Field(default_factory=list)
    index: int = 0
    bound_names: list[str] = Field(default_factory=list)
    bound_tools: list[Any] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pv-runtime-recording"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> RecordingModel:
        self.bound_tools = list(tools)
        self.bound_names = [getattr(tool, "name", str(tool)) for tool in tools]
        return self

    def _generate(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.calls.append({
            "tool_names": list(self.bound_names),
            "tools": list(self.bound_tools),
            "messages": list(messages),
        })
        response = self.responses[self.index]
        self.index += 1
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            response = AIMessage(content=response)
        return ChatResult(generations=[ChatGeneration(message=response)])


class RecordingSpan:
    def __init__(self, name: str) -> None:
        self.name = name
        self.attributes: dict[str, Any] = {}
        self.status: Any = None
        self.ended = False
        self.violations: list[str] = []

    def set_attribute(self, key: str, value: Any) -> None:
        if self.ended:
            self.violations.append(f"set_attribute after end: {key}")
        self.attributes[key] = value

    def set_status(self, status: Any) -> None:
        if self.ended:
            self.violations.append("set_status after end")
        self.status = status

    def record_exception(self, error: BaseException) -> None:
        if self.ended:
            self.violations.append("record_exception after end")

    def end(self) -> None:
        self.ended = True


class RecordingTracer:
    def __init__(self) -> None:
        self.spans: list[RecordingSpan] = []

    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: Any):
        span = RecordingSpan(name)
        self.spans.append(span)
        try:
            yield span
        finally:
            span.end()

    def start_span(self, name: str) -> RecordingSpan:
        span = RecordingSpan(name)
        self.spans.append(span)
        return span


class _AsyncClient:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: Any) -> bool:
        return False


class FakeRuntimeGateway:
    def __init__(self, root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> None:
        self.root = Path(root)
        self.settings, self.expected = settings, expected
        self.receipt = self.root / "selection.json"
        self.task = "a" * 32
        from pv_topology.workflow.fact_inventory import DrawingInventory
        self.drawing_inventory = DrawingInventory.from_bytes((self.root / "book.pdf").read_bytes())
        self.units = {"P1"}
        self.booklet: dict[str, Any] = {"units": [
            dict(unit_id=unit, engine_unit_id=alias)
            for unit, alias in self.drawing_inventory.engine_unit_ids().items()
        ]}
        self.delivery = None
        self.gaps: list[dict[str, Any]] = []
        self.progress = progress
        self.write_tool = None
        self.lead_tools: list[Any] = []

    def enable_model_confirmation(self):
        self.require_model_confirmation = True

    async def bind(self, source: str, references: dict[str, str], *, inventory_only: bool) -> dict[str, Any]:
        return self.booklet

    def _bound_task(self):
        return self.task

    def available(self, role: str, scope: Any = None) -> list[Any]:
        if role == "lead":
            tools = list(self.lead_tools)
            if self.write_tool is not None:
                tools.append(self.write_tool)
            return tools
        return []


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    return AgentSettings(_env_file=None, **kwargs)


def test_run_booklet_writes_status_before_otel_span_ends(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from test_minimal_pipeline import wiring_pdf
    wiring_pdf(tmp_path / "book.pdf")
    tracer = RecordingTracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", FakeRuntimeGateway)
    model = RecordingModel(responses=["尚未交付"])

    review = asyncio.run(pi_script.booklet(
        tmp_path,
        "book.pdf",
        {},
        _settings(otel_enabled=True),
        None,
        "thread-otel-normal",
        lambda status, data: None,
        model=model,
    ))

    assert review.delivery is None
    span = next(item for item in tracer.spans if item.name == "pv.agent.run")
    assert span.ended is True
    assert span.attributes["pv.status"] == "incomplete"
    assert span.violations == []


def test_run_booklet_cancellation_marks_span_before_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from test_minimal_pipeline import wiring_pdf
    wiring_pdf(tmp_path / "book.pdf")
    tracer = RecordingTracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", FakeRuntimeGateway)

    def cancelled(status: str, data: dict[str, Any]) -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pi_script.booklet(
            tmp_path,
            "book.pdf",
            {},
            _settings(otel_enabled=True),
            None,
            "thread-otel-cancel",
            cancelled,
            model=RecordingModel(responses=["unused"]),
        ))

    span = next(item for item in tracer.spans if item.name == "pv.agent.run")
    assert span.ended is True
    assert span.attributes["pv.status"] == "error"
    assert span.attributes["pv.error"] == "CancelledError"
    assert span.violations == []
