from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langchain_litellm")
pytest.importorskip("langgraph")
pytest.importorskip("langgraph.checkpoint.mongodb")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")
pymupdf = pytest.importorskip("pymupdf")
SecretStr = pytest.importorskip("pydantic").SecretStr

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from langchain_litellm import ChatLiteLLM
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.mongodb import MongoDBSaver
from pydantic import BaseModel, Field

from pv_agent import runtime
from pv_agent.delivery import DeliveryReceipt
from pv_agent.gateway import Gateway
from pv_agent.model import build_model, model_parameters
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


class PersistInput(BaseModel):
    pass


class ImageInput(BaseModel):
    pass


class FakeRuntimeGateway:
    def __init__(self, root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> None:
        self.root = Path(root)
        self.task = "a" * 32
        self.units = {"P1"}
        self.booklet: dict[str, Any] = {}
        self.delivery = None
        self.gaps: list[dict[str, Any]] = []
        self.progress = progress
        self.write_tool = None
        self.lead_tools: list[Any] = []

    async def bind(self, source: str, references: dict[str, str]) -> dict[str, Any]:
        return {}

    def available(self, role: str, scope: Any = None) -> list[Any]:
        if role == "lead":
            tools = list(self.lead_tools)
            if self.write_tool is not None:
                tools.append(self.write_tool)
            return tools
        return []


class InMemoryMongoCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    @staticmethod
    def _matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
        for key, expected in query.items():
            value = document.get(key)
            if isinstance(expected, dict) and "$in" in expected:
                if value not in expected["$in"]:
                    return False
            elif isinstance(expected, dict) and "$lt" in expected:
                if not isinstance(value, str) or not value < expected["$lt"]:
                    return False
            elif value != expected:
                return False
        return True

    def list_indexes(self) -> list[dict[str, Any]]:
        return []

    def create_index(self, *args: Any, **kwargs: Any) -> str:
        return "index"

    def find(
        self,
        query: dict[str, Any],
        sort: list[tuple[str, int]] | None = None,
        limit: int | None = None,
    ) -> Any:
        rows = [dict(document) for document in self.docs if self._matches(document, query)]
        for key, direction in reversed(sort or []):
            rows.sort(key=lambda item: item.get(key), reverse=direction < 0)
        if limit:
            rows = rows[:limit]
        return iter(rows)

    def update_one(self, query: dict[str, Any], update: dict[str, Any], upsert: bool = False) -> None:
        payload = update.get("$set", {})
        for document in self.docs:
            if self._matches(document, query):
                document.update(payload)
                return
        if upsert:
            self.docs.append({**query, **payload})

    def bulk_write(self, operations: list[Any]) -> None:
        for operation in operations:
            query = operation._filter
            payload = operation._doc.get("$set") or operation._doc.get("$setOnInsert") or {}
            for document in self.docs:
                if self._matches(document, query):
                    document.update(payload)
                    break
            else:
                if operation._upsert:
                    self.docs.append({**query, **payload})

    def delete_many(self, query: dict[str, Any]) -> None:
        self.docs = [document for document in self.docs if not self._matches(document, query)]


class InMemoryMongoDatabase:
    def __init__(self) -> None:
        self.collections: dict[str, InMemoryMongoCollection] = {}

    def __getitem__(self, name: str) -> InMemoryMongoCollection:
        return self.collections.setdefault(name, InMemoryMongoCollection())


class InMemoryMongoClient:
    def __init__(self) -> None:
        self.databases: dict[str, InMemoryMongoDatabase] = {}

    def __getitem__(self, name: str) -> InMemoryMongoDatabase:
        return self.databases.setdefault(name, InMemoryMongoDatabase())


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    return AgentSettings(_env_file=None, **kwargs)


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _wiring_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((25, 45), (84, 45), color=(0, 0.5, 0), width=0.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        document.save(path)


def _text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


def _media(messages: list[Any]) -> str:
    return "\n".join(_text(message) for message in messages)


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


def test_model_parameters_reuse_pv_vlm_and_hide_secret() -> None:
    settings = _settings(
        vlm_model="deepseek-flash",
        vlm_base_url="https://vlm.example.test/v1",
        vlm_api_key=SecretStr("runtime-vlm-secret"),
        vlm_max_tokens=2048,
        vlm_timeout=45.0,
        vlm_max_retries=2,
    )
    parameters = model_parameters(settings)
    assert parameters["model"] == "deepseek-flash"
    assert parameters["api_base"] == "https://vlm.example.test/v1"
    assert parameters["custom_llm_provider"] == "openai"
    assert parameters["max_tokens"] == 2048
    assert parameters["request_timeout"] == 45.0
    assert parameters["max_retries"] == 1
    assert parameters["model_kwargs"] == {"num_retries": 0}
    assert "runtime-vlm-secret" not in repr(build_model(settings))


def test_run_booklet_writes_status_before_otel_span_ends(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    tracer = RecordingTracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", FakeRuntimeGateway)
    model = RecordingModel(responses=["尚未交付"])

    review = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        _settings(otel_enabled=True),
        None,
        "thread-otel-normal",
        None,
        lambda status, data: None,
        model=model,
    ))

    assert review.delivery is None
    span = next(item for item in tracer.spans if item.name == "pv.agent.run")
    assert span.ended is True
    assert span.attributes["pv.status"] == "incomplete"
    assert span.violations == []


def test_run_booklet_cancellation_marks_span_before_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    tracer = RecordingTracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", FakeRuntimeGateway)

    def cancelled(status: str, data: dict[str, Any]) -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run_booklet(
            tmp_path,
            "book.pdf",
            {},
            _settings(otel_enabled=True),
            None,
            "thread-otel-cancel",
            None,
            cancelled,
            model=RecordingModel(responses=["unused"]),
        ))

    span = next(item for item in tracer.spans if item.name == "pv.agent.run")
    assert span.ended is True
    assert span.attributes["pv.status"] == "error"
    assert span.attributes["pv.error"] == "CancelledError"
    assert span.violations == []


def test_real_agent_delegation_requires_unit_scope_and_isolates_parent_files(tmp_path: Path) -> None:
    _wiring_pdf(tmp_path / "book.pdf")
    settings = _settings()
    skill_files, _warnings = runtime.load_skill_files(settings)
    model = RecordingModel(responses=[
        _tool_call("task", {
            "subagent_type": "general-purpose",
            "unit_ids": ["P1"],
            "description": "检查授权单元并尝试读取父草稿和越界单元",
        }, "task-1"),
        AIMessage(
            content="",
            tool_calls=[
                {"name": "read_file", "args": {"file_path": "/draft.txt"}, "id": "read-1", "type": "tool_call"},
                {"name": "view_unit", "args": {"unit_id": "P2"}, "id": "view-1", "type": "tool_call"},
                {
                    "name": "write_file",
                    "args": {"file_path": "/draft.txt", "content": "OVERWRITE"},
                    "id": "write-1",
                    "type": "tool_call",
                },
            ],
        ),
        "SUBAGENT_OBSERVATION",
        "MAIN_DONE",
    ])

    async def exercise() -> None:
        async with runtime.client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, None, lambda status, data: None)
            await gateway.bind("book.pdf", {})
            assert gateway.units == {"P1"}
            agent = runtime.build_booklet_agent(
                tmp_path,
                gateway,
                settings,
                model=model,
                skill_files=skill_files,
            )
            result = await agent.ainvoke(
                {
                    "messages": [HumanMessage(content="PARENT_CONTEXT_MARKER")],
                    "files": {
                        **skill_files,
                        "/draft.txt": runtime.create_file_data("PARENT_DRAFT_SECRET"),
                    },
                },
                config={"recursion_limit": 80, "configurable": {"thread_id": "delegation-isolation"}},
            )
            assert "MAIN_DONE" in _text(result["messages"][-1])

            main_call = model.calls[0]
            assert "task" in main_call["tool_names"]
            task_tool = next(tool for tool in main_call["tools"] if tool.name == "task")
            schema = task_tool.tool_call_schema.model_json_schema()
            assert {"description", "subagent_type", "unit_ids"} <= set(schema["properties"])
            assert "unit_ids" in schema["required"]
            with pytest.raises(ValueError, match="Unknown or unauthorized"):
                await task_tool.ainvoke({
                    "subagent_type": "general-purpose",
                    "unit_ids": ["UNKNOWN"],
                    "description": "invalid scope",
                })

            assert len(model.calls) == 4
            subagent_first = model.calls[1]
            subagent_second = model.calls[2]
            assert "task" not in subagent_first["tool_names"]
            assert "extract" not in subagent_first["tool_names"]
            assert "classify_units" not in subagent_first["tool_names"]
            assert {"read_file", "view_unit", "write_file"} <= set(subagent_first["tool_names"])
            assert "PARENT_CONTEXT_MARKER" not in _media(subagent_first["messages"])
            assert "PARENT_DRAFT_SECRET" not in _media(subagent_first["messages"])
            assert "PARENT_CONTEXT_MARKER" not in _media(subagent_second["messages"])
            assert "PARENT_DRAFT_SECRET" not in _media(subagent_second["messages"])

            tools_by_id = {
                message.tool_call_id: message
                for message in subagent_second["messages"]
                if isinstance(message, ToolMessage)
            }
            assert "error" in _text(tools_by_id["view-1"])
            assert "Only assigned original views" in _text(tools_by_id["view-1"])
            assert "PARENT_DRAFT_SECRET" not in _text(tools_by_id["read-1"])
            assert "not found" in _text(tools_by_id["read-1"]).lower()
            assert "permission denied" in _text(tools_by_id["write-1"]).lower()

    asyncio.run(exercise())


def test_image_is_offloaded_from_mongodb_checkpoint_and_rehydrated_on_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    settings = _settings()
    skill_files, _warnings = runtime.load_skill_files(settings)
    png_bytes = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 16
    image_digest = hashlib.sha256(png_bytes).hexdigest()
    image_b64 = base64.b64encode(png_bytes).decode("ascii")

    async def get_image() -> list[dict[str, Any]]:
        return [{
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{image_b64}"},
        }]

    image_tool = StructuredTool.from_function(
        coroutine=get_image,
        name="get_image",
        description="return a synthetic image",
        args_schema=ImageInput,
    )
    gateways: list[FakeRuntimeGateway] = []

    def gateway_factory(root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> FakeRuntimeGateway:
        gateway = FakeRuntimeGateway(root, client, settings, expected, progress)
        gateway.lead_tools = [image_tool]
        gateways.append(gateway)
        return gateway

    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", gateway_factory)
    mongo_saver = MongoDBSaver(InMemoryMongoClient(), db_name="pv_runtime_test")
    config = {"configurable": {"thread_id": "thread-image-mongo"}, "recursion_limit": 80}
    first_model = RecordingModel(responses=[
        _tool_call("get_image", {}, "image-1"),
        "IMAGE_PROCESSED",
    ])

    first = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        settings,
        None,
        "thread-image-mongo",
        mongo_saver,
        lambda status, data: None,
        model=first_model,
    ))
    assert first.delivery is None
    assert (tmp_path / "blobs" / image_digest).read_bytes() == png_bytes
    assert image_b64 in _media(first_model.calls[1]["messages"])

    def stored_documents() -> str:
        documents = [
            *mongo_saver.checkpoint_collection.docs,
            *mongo_saver.writes_collection.docs,
        ]
        return repr(documents)

    documents = stored_documents()
    assert image_digest in documents
    assert image_b64 not in documents

    second_model = RecordingModel(responses=["RESUMED"])
    resumed_agent = runtime.build_booklet_agent(
        tmp_path,
        gateways[0],
        settings,
        mongo_saver,
        model=second_model,
        skill_files=skill_files,
    )
    resumed = asyncio.run(resumed_agent.ainvoke(
        {"messages": [HumanMessage(content="继续核对图像")]},
        config,
    ))
    assert "RESUMED" in _text(resumed["messages"][-1])
    assert image_b64 in _media(second_model.calls[0]["messages"])
    assert image_b64 not in stored_documents()


def test_checkpoint_revision_and_inconsistent_recovery_require_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    settings = _settings()
    task_id = "a" * 32
    task_root = tmp_path / "runs" / task_id
    revision_path = tmp_path / "workspace_revision.json"
    gateways: list[FakeRuntimeGateway] = []

    def gateway_factory(root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> FakeRuntimeGateway:
        gateway = FakeRuntimeGateway(root, client, settings, expected, progress)
        gateways.append(gateway)
        gateway.write_tool = write_tool if len(gateways) == 1 else None
        return gateway

    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", gateway_factory)

    async def persist_step() -> str:
        for relative in runtime.DELIVERY_ARTIFACTS:
            path = task_root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        revision_path.write_text(json.dumps({"revision": 1}), encoding="utf-8")
        return "persisted"

    write_tool = StructuredTool.from_function(
        coroutine=persist_step,
        name="persist_step",
        description="persist a step",
        args_schema=PersistInput,
    )
    built_agents: list[Any] = []
    original_builder = runtime.build_booklet_agent

    def capture_builder(*args: Any, **kwargs: Any) -> Any:
        agent = original_builder(*args, **kwargs)
        built_agents.append(agent)
        return agent

    monkeypatch.setattr(runtime, "build_booklet_agent", capture_builder)
    checkpointer = InMemorySaver()
    first_model = RecordingModel(responses=[
        _tool_call("persist_step", {}, "persist-1"),
        "FIRST_RUN_DONE",
    ])
    first = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        settings,
        None,
        "thread-recovery",
        checkpointer,
        lambda status, data: None,
        model=first_model,
    ))
    assert first.delivery is None
    snapshot = asyncio.run(built_agents[0].aget_state({
        "configurable": {"thread_id": "thread-recovery"},
    }))
    assert snapshot.values["workspace_revision"] == 1

    (tmp_path / "accepted.json").write_text(_stale_delivery().model_dump_json(), encoding="utf-8")
    revision_path.write_text(json.dumps({"revision": 2}), encoding="utf-8")
    (task_root / "result" / "issues.json").unlink()
    second_model = RecordingModel(responses=["NEED_RECONCILIATION"])

    second = asyncio.run(runtime.run_booklet(
        tmp_path,
        "book.pdf",
        {},
        settings,
        None,
        "thread-recovery",
        checkpointer,
        lambda status, data: None,
        model=second_model,
    ))

    assert second.delivery is None
    problem_types = {item.get("type") for item in second.problems}
    assert "workspace_revision_mismatch" in problem_types
    assert "missing_delivery_artifacts" in problem_types
    prompt = _text(second_model.calls[0]["messages"][-1])
    assert "重新对账" in prompt
    assert "workspace_revision_mismatch" in prompt
    assert "missing_delivery_artifacts" in prompt


def test_offline_chatlitellm_request_keeps_latest_image_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    settings = _settings(
        vlm_model="offline-image-review",
        vlm_base_url="http://127.0.0.1:9/v1",
        model_retries=0,
        vlm_max_tokens=512,
    )
    image_bytes = {
        key: b"\x89PNG\r\n\x1a\n" + key.encode("ascii") * 64
        for key in ("a", "b", "c")
    }
    image_b64 = {key: base64.b64encode(value).decode("ascii") for key, value in image_bytes.items()}
    image_digests = {key: hashlib.sha256(value).hexdigest() for key, value in image_bytes.items()}

    def image_tool(key: str) -> StructuredTool:
        async def get_image() -> list[dict[str, Any]]:
            return [
                {"type": "text", "text": f"IMAGE_{key.upper()}_CAPTION"},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{image_b64[key]}"},
                },
            ]

        return StructuredTool.from_function(
            coroutine=get_image,
            name=f"get_image_{key}",
            description="return a labeled offline synthetic image",
            args_schema=ImageInput,
        )

    async def query_text() -> str:
        return "QUERY_TEXT_MARKER"

    text_tool = StructuredTool.from_function(
        coroutine=query_text,
        name="query_text",
        description="return a bounded text observation",
        args_schema=PersistInput,
    )

    def tool_reply(index: int, calls: list[tuple[str, str]]) -> dict[str, Any]:
        return {
            "id": f"reply-{index}",
            "model": settings.vlm_model,
            "choices": [{
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": "{}"},
                        }
                        for call_id, name in calls
                    ],
                },
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }

    replies = [
        tool_reply(0, [("img-a", "get_image_a"), ("img-b", "get_image_b")]),
        tool_reply(1, [("query-1", "query_text")]),
        tool_reply(2, [("img-c", "get_image_c")]),
        {
            "id": "reply-3",
            "model": settings.vlm_model,
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "IMAGE_BATCH_DONE"},
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        },
    ]
    captured: list[list[dict[str, Any]]] = []

    async def fake_completion(self: Any, run_manager: Any = None, **kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs["messages"])
        return replies[len(captured) - 1]

    monkeypatch.setattr(ChatLiteLLM, "acompletion_with_retry", fake_completion)
    model = build_model(settings)
    gateway = FakeRuntimeGateway(tmp_path, None, settings, None, lambda status, data: None)
    gateway.lead_tools = [
        image_tool("a"),
        image_tool("b"),
        image_tool("c"),
        text_tool,
    ]
    checkpointer = InMemorySaver()
    agent = runtime.build_booklet_agent(
        tmp_path,
        gateway,
        settings,
        checkpointer,
        model=model,
        skill_files={},
    )
    config = {"recursion_limit": 40, "configurable": {"thread_id": "offline-image-batch"}}
    result = asyncio.run(agent.ainvoke(
        {"messages": [HumanMessage(content="TRACE_SOURCE_REQUEST")], "files": {}},
        config,
    ))

    assert "IMAGE_BATCH_DONE" in _text(result["messages"][-1])
    assert len(captured) == 4
    before_new_batch = json.dumps(captured[2], ensure_ascii=False)
    after_new_batch = json.dumps(captured[3], ensure_ascii=False)
    assert image_b64["a"] in before_new_batch
    assert image_b64["b"] in before_new_batch
    assert image_b64["a"] not in after_new_batch
    assert image_b64["b"] not in after_new_batch
    assert image_b64["c"] in after_new_batch
    assert "IMAGE_A_CAPTION" in after_new_batch
    assert image_digests["a"] not in after_new_batch
    assert image_digests["b"] not in after_new_batch
    assert "image/png" in after_new_batch
    assert "按前文原工具调用及参数重新获取" in after_new_batch

    def image_url_count(messages: list[dict[str, Any]]) -> int:
        return sum(
            block.get("type") == "image_url"
            for message in messages
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if isinstance(block, dict)
        )

    assert image_url_count(captured[2]) == 2
    assert image_url_count(captured[3]) == 1

    latest_messages = captured[3]
    tools_by_id = {
        message["tool_call_id"]: message
        for message in latest_messages
        if message.get("role") == "tool" and "tool_call_id" in message
    }
    assert set(tools_by_id) >= {"img-a", "img-b", "img-c", "query-1"}
    assert "QUERY_TEXT_MARKER" in json.dumps(tools_by_id["query-1"], ensure_ascii=False)
    old_a = json.dumps(tools_by_id["img-a"], ensure_ascii=False)
    assert "IMAGE_A_CAPTION" in old_a
    assert image_b64["a"] not in old_a
    assert image_digests["a"] not in old_a
    assert "/blobs/" not in old_a
    assert tools_by_id["img-a"]["content"][-1]["type"] == "text"
    current_blocks = tools_by_id["img-c"]["content"]
    image_blocks = [block for block in current_blocks if block.get("type") == "image_url"]
    assert image_blocks == [{
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{image_b64['c']}"},
    }]
    assistant_call_ids = {
        call["id"]
        for message in latest_messages
        if message.get("role") == "assistant"
        for call in message.get("tool_calls", [])
    }
    assert {"img-a", "img-b"} <= assistant_call_ids

    snapshot = asyncio.run(agent.aget_state(config))
    state_repr = repr(snapshot.values)
    assert all(value not in state_repr for value in image_b64.values())
    assert all(digest in state_repr for digest in image_digests.values())
    for key, value in image_bytes.items():
        assert (tmp_path / "blobs" / image_digests[key]).read_bytes() == value


def test_scoped_agents_isolate_blob_scope_and_keep_own_rendering(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "book.pdf").write_bytes(b"source")
    settings = _settings()
    skill_files, _warnings = runtime.load_skill_files(settings)
    main_backend = runtime._backend(tmp_path, settings)
    main_overlay = b"\x89PNG\r\n\x1a\nMAIN_OVERLAY_MARKER"
    main_prediction = b"MAIN_PREDICTION_MARKER"
    main_overlay_digest = hashlib.sha256(main_overlay).hexdigest()
    main_prediction_digest = hashlib.sha256(main_prediction).hexdigest()
    main_backend.upload_files([
        ("/blobs/" + main_overlay_digest, main_overlay),
        ("/blobs/" + main_prediction_digest, main_prediction),
    ])

    own_image = b"\x89PNG\r\n\x1a\nOWN_AGENT_IMAGE_MARKER"
    own_digest = hashlib.sha256(own_image).hexdigest()
    own_b64 = base64.b64encode(own_image).decode("ascii")

    async def get_own_image() -> list[dict[str, Any]]:
        return [{
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{own_b64}"},
        }]

    async def noop_text() -> str:
        return "OWN_TEXT_MARKER"

    own_image_tool = StructuredTool.from_function(
        coroutine=get_own_image,
        name="get_own_image",
        description="return an image owned by the subagent",
        args_schema=ImageInput,
    )
    noop_tool = StructuredTool.from_function(
        coroutine=noop_text,
        name="noop_text",
        description="return a text observation",
        args_schema=PersistInput,
    )

    class ScopedGateway(FakeRuntimeGateway):
        def available(self, role: str, scope: Any = None) -> list[Any]:
            if role in {"analyst", "reviewer"}:
                return [own_image_tool, noop_tool]
            return super().available(role, scope)

        @contextmanager
        def review_session(self):
            yield

    gateway = ScopedGateway(tmp_path, None, settings, None, lambda status, data: None)
    scopes: list[Path] = []
    original_temporary_directory = runtime.TemporaryDirectory

    def tracked_temporary_directory(*args: Any, **kwargs: Any) -> Any:
        directory = original_temporary_directory(*args, **kwargs)
        scopes.append(Path(directory.name))
        return directory

    monkeypatch.setattr(runtime, "TemporaryDirectory", tracked_temporary_directory)

    def model_for_probe() -> RecordingModel:
        return RecordingModel(responses=[
            AIMessage(content="", tool_calls=[
                {"name": "ls", "args": {"path": "/blobs"}, "id": "ls-1", "type": "tool_call"},
                {"name": "glob", "args": {"pattern": "*", "path": "/blobs"}, "id": "glob-1", "type": "tool_call"},
                {
                    "name": "read_file",
                    "args": {"file_path": "/blobs/" + main_prediction_digest},
                    "id": "read-pred",
                    "type": "tool_call",
                },
                {
                    "name": "read_file",
                    "args": {"file_path": "/blobs/" + main_overlay_digest},
                    "id": "read-overlay",
                    "type": "tool_call",
                },
                {
                    "name": "read_file",
                    "args": {"file_path": "/skills/pv-booklet/SKILL.md"},
                    "id": "read-skill",
                    "type": "tool_call",
                },
                {"name": "get_own_image", "args": {}, "id": "own-img", "type": "tool_call"},
            ]),
            _tool_call("noop_text", {}, "noop-1"),
            "ISOLATION_DONE",
        ])

    for role in ("analyst", "reviewer"):
        model = model_for_probe()
        if role == "analyst":
            tool = runtime._delegation_tool(gateway, settings, model, main_backend, skill_files, [])
            response = asyncio.run(tool.ainvoke({
                "description": "probe blob isolation",
                "subagent_type": "analyst",
                "unit_ids": ["P1"],
            }))
        else:
            tool = runtime._independent_review_tool(gateway, settings, model, main_backend, skill_files, [])
            response = asyncio.run(tool.ainvoke({"unit_ids": ["P1"]}))
        assert "ISOLATION_DONE" in response
        assert len(model.calls) == 3
        tools_by_id = {
            message.tool_call_id: message
            for message in model.calls[1]["messages"]
            if isinstance(message, ToolMessage)
        }
        assert main_prediction_digest not in _text(tools_by_id["ls-1"])
        assert main_overlay_digest not in _text(tools_by_id["ls-1"])
        assert main_prediction_digest not in _text(tools_by_id["glob-1"])
        assert main_overlay_digest not in _text(tools_by_id["glob-1"])
        assert "MAIN_PREDICTION_MARKER" not in _text(tools_by_id["read-pred"])
        assert "not found" in _text(tools_by_id["read-pred"]).lower()
        assert "MAIN_OVERLAY_MARKER" not in _text(tools_by_id["read-overlay"])
        assert "pv-booklet" in _text(tools_by_id["read-skill"])
        assert own_b64 in _media(model.calls[1]["messages"])
        assert own_b64 in _media(model.calls[2]["messages"])
        assert not (tmp_path / "blobs" / own_digest).exists()
        if role == "analyst":
            assert scopes == []
        else:
            assert scopes and not scopes[-1].exists()

    assert all(not path.exists() for path in scopes)
    assert (tmp_path / "blobs" / main_prediction_digest).read_bytes() == main_prediction
    assert (tmp_path / "blobs" / main_overlay_digest).read_bytes() == main_overlay
