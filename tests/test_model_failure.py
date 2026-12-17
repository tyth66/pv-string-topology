from __future__ import annotations

import os

os.environ["LITELLM_OFFLINE_MODE"] = "True"
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["DO_NOT_TRACK"] = "1"

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langchain_litellm")
pytest.importorskip("langgraph")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")

httpx = pytest.importorskip("httpx")
import litellm
import langchain.agents.middleware.model_retry as model_retry_module
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from litellm.exceptions import (
    APIConnectionError,
    APIError as LiteLLMAPIError,
    AuthenticationError,
    BadRequestError,
    BudgetExceededError,
    ContextWindowExceededError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout as LiteLLMTimeout,
)
from opentelemetry.trace import StatusCode
from pydantic import Field, SecretStr

from pv_agent import model_errors, runtime
from pv_agent.budget import TaskBudget, TaskBudgetExceeded
from pv_agent.delivery import Delivery
from pv_agent.settings import AgentSettings


def _response(status: int, marker: str) -> httpx.Response:
    return httpx.Response(
        status,
        request=httpx.Request("POST", f"https://synthetic.invalid/{marker}"),
        json={"error": {"message": marker}},
    )


def _permission_denied(marker: str = "SYNTHETIC_DENIED") -> PermissionDeniedError:
    message = f"{marker} api_key=SYNTHETIC_SECRET rate limit timeout 429"
    return PermissionDeniedError(
        message,
        llm_provider="openai",
        model="synthetic-model",
        response=_response(403, marker),
    )


def _authentication_error(marker: str = "SYNTHETIC_AUTH") -> AuthenticationError:
    message = f"{marker} permission denied 403"
    return AuthenticationError(
        message,
        llm_provider="openai",
        model="synthetic-model",
        response=_response(401, marker),
    )


def _rate_limit_error(marker: str = "SYNTHETIC_RATE_LIMIT") -> RateLimitError:
    message = f"{marker} permission denied 403"
    return RateLimitError(
        message,
        llm_provider="openai",
        model="synthetic-model",
        response=_response(429, marker),
    )


def _service_unavailable_error(marker: str = "SYNTHETIC_SERVICE_UNAVAILABLE") -> ServiceUnavailableError:
    message = f"{marker} invalid request"
    return ServiceUnavailableError(
        message,
        llm_provider="openai",
        model="synthetic-model",
        response=_response(503, marker),
    )


class _ScriptedModel(BaseChatModel):
    responder: Callable[[list[BaseMessage]], Any]
    calls: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pv-model-failure-scripted"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> _ScriptedModel:
        return self

    def _record(self, messages: list[BaseMessage]) -> Any:
        snapshot = [message.model_copy(deep=True) for message in messages]
        self.calls.append(snapshot)
        return self.responder(snapshot)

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
        return self._result(self._record(messages))

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        response = self._record(messages)
        if inspect.isawaitable(response):
            response = await response
        return self._result(response)


class _Span:
    def __init__(self, name: str, **start_kwargs: Any) -> None:
        self.name = name
        self.start_kwargs = start_kwargs
        self.attributes: dict[str, Any] = {}
        self.status: Any = None
        self.exceptions: list[BaseException] = []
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
        self.exceptions.append(error)

    def end(self) -> None:
        self.ended = True


class _Tracer:
    def __init__(self) -> None:
        self.spans: list[_Span] = []

    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: Any):
        span = _Span(name, **kwargs)
        self.spans.append(span)
        try:
            yield span
        finally:
            span.end()

    def start_span(self, name: str, **kwargs: Any) -> _Span:
        span = _Span(name, **kwargs)
        self.spans.append(span)
        return span


class _StubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _ModelStub:
    """Local OpenAI-compatible stub that records only request counts."""

    def __init__(self, statuses: list[int]) -> None:
        if not statuses:
            raise ValueError("statuses must not be empty")
        self.statuses = list(statuses)
        self.requests = 0
        self._server = _StubHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self._server.server_port
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._thread.start()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                status = stub.statuses[min(stub.requests, len(stub.statuses) - 1)]
                stub.requests += 1
                if status == 200:
                    payload = {
                        "id": "stub-chat-1",
                        "object": "chat.completion",
                        "created": 0,
                        "model": "stub-model",
                        "choices": [{
                            "index": 0,
                            "message": {"role": "assistant", "content": "STUB_OK"},
                            "finish_reason": "stop",
                        }],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    }
                else:
                    payload = {
                        "error": {
                            "message": "SYNTHETIC_STUB_ERROR_BODY",
                            "type": "invalid_request_error",
                            "code": None,
                        }
                    }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        return Handler

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


@pytest.fixture
def _local_model_stub(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[int]], _ModelStub]:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "PV_MODEL_RETRIES",
        "PV_VLM_MAX_RETRIES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("LITELLM_OFFLINE_MODE", "True")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    monkeypatch.setattr(litellm, "suppress_debug_info", True)
    monkeypatch.setattr(model_retry_module, "calculate_delay", lambda *args, **kwargs: 0.0)
    stubs: list[_ModelStub] = []

    def start(statuses: list[int]) -> _ModelStub:
        stub = _ModelStub(statuses)
        stubs.append(stub)
        return stub

    yield start
    for stub in reversed(stubs):
        stub.close()


class _AsyncClient:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: Any) -> bool:
        return False


def _delivery(version: str) -> Delivery:
    return Delivery(
        version=version,
        status="completed",
        input_hashes={},
        scope={},
        settings={},
        corrections={},
        result={},
        topology={},
        manifest={},
        issues={},
        decision="accepted",
        provenance={},
    )


class _Gateway:
    def __init__(self, root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> None:
        self.root = Path(root)
        self.task = "a" * 32
        self.units = {"P1"}
        self.booklet = {
            "inventory": {"source_ids": ["main"]},
            "units": [{"unit_id": "P1", "signals": {}}],
        }
        self.delivery: Delivery | None = None
        self.gaps: list[dict[str, Any]] = []
        self.lead_tools: list[Any] = []

    async def bind(self, source: str, references: dict[str, str]) -> dict[str, Any]:
        return self.booklet

    def available(self, role: str, scope: Any = None) -> list[Any]:
        return list(self.lead_tools) if role == "lead" else []

    async def request_delivery(self, decision: str) -> dict[str, Any]:
        self.delivery = _delivery("model-failure-delivery")
        self.gaps = []
        return {"accepted": self.delivery.version}


def _install_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    gaps: list[dict[str, Any]] | None = None,
) -> list[_Gateway]:
    created: list[_Gateway] = []

    def factory(root: Any, client: Any, settings: Any, expected: Any, progress: Any) -> _Gateway:
        gateway = _Gateway(root, client, settings, expected, progress)
        gateway.gaps = list(gaps or [])
        created.append(gateway)
        return gateway

    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", factory)
    return created


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    kwargs.setdefault("task_timeout_seconds", 30.0)
    kwargs.setdefault("model_retries", 1)
    return AgentSettings(_env_file=None, **kwargs)


def _run(root: Path, model: _ScriptedModel, settings: AgentSettings) -> Any:
    source = root / "book.pdf"
    if not source.exists():
        source.write_bytes(b"source")
    return asyncio.run(runtime.run_booklet(
        root,
        "book.pdf",
        {},
        settings,
        None,
        "thread-model-failure",
        None,
        lambda status, data: None,
        model=model,
    ))


def _run_built_model(root: Path, settings: AgentSettings) -> Any:
    source = root / "book.pdf"
    if not source.exists():
        source.write_bytes(b"source")
    return asyncio.run(runtime.run_booklet(
        root,
        "book.pdf",
        {},
        settings,
        None,
        "thread-model-failure-live",
        None,
        lambda status, data: None,
    ))


def _stub_settings(stub: _ModelStub, **kwargs: Any) -> AgentSettings:
    options: dict[str, Any] = {
        "vlm_model": "stub-model",
        "vlm_base_url": f"http://127.0.0.1:{stub.port}/v1",
        "vlm_provider": "openai",
        "vlm_api_key": SecretStr("stub-key"),
        "vlm_timeout": 5.0,
        "vlm_max_tokens": 64,
        "model_retries": 2,
    }
    options.update(kwargs)
    return _settings(**options)


def _budget_model_calls(root: Path) -> int:
    data = json.loads((root / "task_budget.json").read_text(encoding="utf-8"))
    return int(data["used"]["model_calls"])


def _actions(root: Path) -> list[dict[str, Any]]:
    path = root / "actions.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


def _system_text(messages: list[BaseMessage]) -> str:
    return "\n".join(
        _content_text(message.content)
        for message in messages
        if isinstance(message, SystemMessage)
    )


def _human_text(messages: list[BaseMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return _content_text(message.content)
    return ""


def _messages_text(messages: list[BaseMessage]) -> str:
    return "\n".join(_content_text(message.content) for message in messages)


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _assert_sanitized(
    markers: tuple[str, ...],
    review: Any,
    actions_path: Path,
    spans: list[_Span] | None = None,
) -> None:
    texts: list[str] = []
    if review is not None:
        texts.append(json.dumps(review, ensure_ascii=False, default=str))
    if actions_path.is_file():
        texts.append(actions_path.read_text(encoding="utf-8"))
    for span in spans or []:
        assert span.exceptions == []
        assert span.violations == []
        texts.append(json.dumps({
            "name": span.name,
            "attributes": span.attributes,
            "status": str(span.status),
        }, ensure_ascii=False, default=str))
    combined = "\n".join(texts)
    for marker in markers:
        assert marker not in combined


@pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (_permission_denied, ("model_access_denied", False, 403)),
        (_authentication_error, ("model_authentication_failed", False, 401)),
        (_rate_limit_error, ("model_rate_limited", True, 429)),
        (_service_unavailable_error, ("model_service_unavailable", True, 503)),
        (
            lambda: BadRequestError(
                "SYNTHETIC_RATE_LIMIT_429",
                model="synthetic-model",
                llm_provider="openai",
                response=_response(400, "SYNTHETIC_BAD_REQUEST"),
            ),
            ("model_invalid_request", False, 400),
        ),
        (
            lambda: NotFoundError(
                "SYNTHETIC_TIMEOUT_403",
                model="synthetic-model",
                llm_provider="openai",
                response=_response(404, "SYNTHETIC_NOT_FOUND"),
            ),
            ("model_not_found", False, 404),
        ),
        (
            lambda: LiteLLMTimeout("SYNTHETIC_TIMEOUT", model="synthetic-model", llm_provider="openai"),
            ("model_timeout", True, None),
        ),
        (
            lambda: APIConnectionError(
                "SYNTHETIC_CONNECTION",
                llm_provider="openai",
                model="synthetic-model",
            ),
            ("model_connection_error", True, None),
        ),
        (
            lambda: BudgetExceededError(current_cost=1.0, max_budget=0.5, message="SYNTHETIC_BUDGET"),
            ("model_budget_exceeded", False, None),
        ),
        (
            lambda: ContextWindowExceededError(
                "SYNTHETIC_CONTEXT",
                model="synthetic-model",
                llm_provider="openai",
            ),
            ("model_context_overflow", False, 400),
        ),
        (
            lambda: LiteLLMAPIError(
                status_code=503,
                message="SYNTHETIC_API_ERROR",
                llm_provider="openai",
                model="synthetic-model",
            ),
            ("model_service_unavailable", True, 503),
        ),
        (lambda: RuntimeError("HTTP 429 rate limit timeout"), None),
        (lambda: OSError("budget persistence failed"), None),
        (lambda: ValueError("permission denied 403"), None),
        (
            lambda: TaskBudgetExceeded("task_timeout", limit=1, used=1, detail="deadline"),
            None,
        ),
    ],
)
def test_classification_uses_known_sdk_errors_and_ignores_messages(factory: Callable[[], BaseException], expected: Any) -> None:
    exc = factory()
    failure = model_errors.classify_model_error(exc)
    if expected is None:
        assert failure is None
        assert runtime._retryable_model_error(exc) is False
        return
    assert failure is not None
    assert (failure.type, failure.retryable, failure.status_code) == expected
    assert runtime._retryable_model_error(exc) is expected[1]


def test_model_retries_primary_and_legacy_env_compatibility(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("PV_MODEL_RETRIES", raising=False)
    monkeypatch.delenv("PV_VLM_MAX_RETRIES", raising=False)
    assert AgentSettings(_env_file=None).model_retries == 2

    monkeypatch.setenv("PV_VLM_MAX_RETRIES", "0")
    assert AgentSettings(_env_file=None).model_retries == 0

    monkeypatch.setenv("PV_VLM_MAX_RETRIES", "1")
    assert AgentSettings(_env_file=None).model_retries == 1
    assert AgentSettings(_env_file=None, model_retries=0).model_retries == 0

    monkeypatch.setenv("PV_MODEL_RETRIES", "2")
    assert AgentSettings(_env_file=None).model_retries == 2

    monkeypatch.delenv("PV_MODEL_RETRIES")
    assert AgentSettings(_env_file=None, vlm_max_retries=0).model_retries == 0
    assert AgentSettings(_env_file=None, model_retries=2, vlm_max_retries=0).model_retries == 2

    from pv_service.settings import ServiceSettings

    service_kwargs: dict[str, Any] = {
        "_env_file": None,
        "database_url": "sqlite://",
        "redis_url": "redis://127.0.0.1:6379/0",
        "mongodb_uri": "mongodb://127.0.0.1:27017",
        "minio_endpoint": "127.0.0.1:9000",
        "minio_access_key": "synthetic",
        "minio_secret_key": "synthetic",
        "minio_secure": False,
        "minio_bucket": "synthetic",
        "work_root": tmp_path,
        "api_tokens": {},
    }
    monkeypatch.setenv("PV_VLM_MAX_RETRIES", "0")
    service = ServiceSettings(**service_kwargs)
    assert service.model_retries == 0
    assert service.model_copy(update={"job_started_at": 1.0}).model_retries == 0
    monkeypatch.setenv("PV_MODEL_RETRIES", "2")
    assert ServiceSettings(**service_kwargs).model_retries == 2


def test_sync_middleware_propagates_unknown_and_controls_non_retryable_model_errors() -> None:
    middleware = runtime._ModelRetryMiddleware(
        max_retries=2,
        retry_on=runtime._retryable_model_error,
        on_failure=lambda exc: model_errors.model_failure_message(exc, 3),
    )
    internal = RuntimeError("SYNTHETIC_SYNC_INTERNAL")

    def raise_internal(request: Any) -> Any:
        raise internal

    with pytest.raises(RuntimeError) as caught:
        middleware.wrap_model_call(object(), raise_internal)
    assert caught.value is internal

    denied = _permission_denied("SYNTHETIC_SYNC_DENIED")

    def raise_denied(request: Any) -> Any:
        raise denied

    response = middleware.wrap_model_call(object(), raise_denied)
    assert isinstance(response, runtime.ModelResponse)
    assert isinstance(response.result[0], AIMessage)
    assert "model_access_denied HTTP 403" in response.result[0].content
    assert "SYNTHETIC_SYNC_DENIED" not in response.result[0].content


@pytest.mark.parametrize(
    ("factory", "problem_type", "status_code"),
    [
        (_permission_denied, "model_access_denied", 403),
        (_authentication_error, "model_authentication_failed", 401),
    ],
)
def test_authorization_failures_do_not_retry_and_return_sanitized_incomplete_problem(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    factory: Callable[[], Exception],
    problem_type: str,
    status_code: int,
) -> None:
    preview = tmp_path / "preview.svg"
    preview.write_text("<svg>existing preview</svg>", encoding="utf-8")
    _install_runtime(monkeypatch, gaps=[{"type": "validation_error", "detail": "existing diagnostic"}])
    tracer = _Tracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    error = factory()
    model = _ScriptedModel(responder=lambda _messages: error)

    review = _run(tmp_path, model, _settings(model_retries=2, otel_enabled=True))

    assert review.delivery is None
    assert len(model.calls) == 1
    problems = {item["type"]: item for item in review.problems}
    assert set(problems) == {"validation_error", problem_type}
    problem = problems[problem_type]
    assert problem["status_code"] == status_code
    assert problem["error_type"] == type(error).__name__
    assert problem["reason"] == "non_retryable"
    assert problem["retryable"] is False
    assert problem["attempts"] == 1
    assert preview.read_text(encoding="utf-8") == "<svg>existing preview</svg>"

    actions = _actions(tmp_path)
    errors = [event for event in actions if event.get("tool") == "model_error"]
    assert len(errors) == 1
    assert errors[0]["failure_type"] == problem_type
    assert errors[0]["status_code"] == status_code
    assert errors[0]["agent_kind"] == "main"
    assert errors[0]["agent_role"] == "lead"
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "incomplete" and event.get("problems") == 2
        for event in actions
    )

    model_span = next(span for span in tracer.spans if span.name == "pv.model.call")
    assert model_span.ended
    assert model_span.status is not None and model_span.status.status_code == StatusCode.ERROR
    assert model_span.attributes["pv.model_error_type"] == problem_type
    assert model_span.attributes["pv.model_error_status_code"] == status_code
    assert model_span.attributes["pv.model_error_retryable"] is False
    _assert_sanitized(
        ("SYNTHETIC_DENIED", "SYNTHETIC_AUTH", "SYNTHETIC_SECRET", "synthetic.invalid"),
        review,
        tmp_path / "actions.jsonl",
        tracer.spans,
    )


def test_transient_rate_limit_retries_and_recovers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install_runtime(monkeypatch)
    responses = iter([
        _rate_limit_error(),
        _tool_call("request_delivery", {"decision": "retry recovered"}, "delivery-1"),
    ])
    model = _ScriptedModel(responder=lambda _messages: next(responses))

    review = _run(tmp_path, model, _settings(model_retries=1))

    assert review.delivery is not None
    assert review.problems == []
    assert len(model.calls) == 2
    actions = _actions(tmp_path)
    errors = [event for event in actions if event.get("tool") == "model_error"]
    assert len(errors) == 1
    assert errors[0]["failure_type"] == "model_rate_limited"
    assert errors[0]["status_code"] == 429
    assert errors[0]["retryable"] is True
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "delivered" and event.get("problems") == 0
        for event in actions
    )
    _assert_sanitized(
        ("SYNTHETIC_RATE_LIMIT", "SYNTHETIC_SECRET", "synthetic.invalid"),
        review,
        tmp_path / "actions.jsonl",
    )


def test_transient_service_unavailable_exhausts_retries_with_distinct_problem(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    error = _service_unavailable_error()
    model = _ScriptedModel(responder=lambda _messages: error)

    review = _run(tmp_path, model, _settings(model_retries=1))

    assert review.delivery is None
    assert len(model.calls) == 2
    assert len(review.problems) == 1
    problem = review.problems[0]
    assert problem["type"] == "model_service_unavailable"
    assert problem["reason"] == "retry_exhausted"
    assert problem["status_code"] == 503
    assert problem["error_type"] == "ServiceUnavailableError"
    assert problem["retryable"] is True
    assert problem["attempts"] == 2
    assert "delivery_not_requested" not in json.dumps(review.problems)

    errors = [event for event in _actions(tmp_path) if event.get("tool") == "model_error"]
    assert len(errors) == 2
    assert {event["failure_type"] for event in errors} == {"model_service_unavailable"}
    assert {event["status_code"] for event in errors} == {503}
    _assert_sanitized(
        ("SYNTHETIC_SERVICE_UNAVAILABLE", "SYNTHETIC_SECRET", "synthetic.invalid"),
        review,
        tmp_path / "actions.jsonl",
    )


@pytest.mark.parametrize(
    ("status", "failure_type"),
    [
        (429, "model_rate_limited"),
        (503, "model_service_unavailable"),
    ],
)
def test_real_chatlitellm_retry_exhaustion_matches_budget_and_audit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _local_model_stub: Callable[[list[int]], _ModelStub],
    status: int,
    failure_type: str,
) -> None:
    stub = _local_model_stub([status])
    _install_runtime(monkeypatch)
    tracer = _Tracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    settings = _stub_settings(stub, model_retries=2, max_model_calls=10, otel_enabled=True)

    review = _run_built_model(tmp_path, settings)

    assert stub.requests == 3
    assert _budget_model_calls(tmp_path) == 3
    assert review.delivery is None
    assert len(review.problems) == 1
    problem = review.problems[0]
    assert problem["type"] == failure_type
    assert problem["reason"] == "retry_exhausted"
    assert problem["status_code"] == status
    assert problem["retryable"] is True
    assert problem["attempts"] == 3
    assert "delivery_not_requested" not in json.dumps(review.problems)

    actions = _actions(tmp_path)
    errors = [event for event in actions if event.get("tool") == "model_error"]
    assert len(errors) == 3
    assert {event["failure_type"] for event in errors} == {failure_type}
    assert {event["status_code"] for event in errors} == {status}
    assert all(event["agent_kind"] == "main" and event["agent_role"] == "lead" for event in errors)
    assert not [event for event in actions if event.get("tool") == "model_call"]
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "incomplete" and event.get("problems") == 1
        for event in actions
    )

    model_spans = [span for span in tracer.spans if span.name == "pv.model.call"]
    assert len(model_spans) == 3
    assert all(
        span.ended and span.status is not None and span.status.status_code == StatusCode.ERROR
        for span in model_spans
    )
    assert {span.attributes["pv.model_error_type"] for span in model_spans} == {failure_type}
    assert {span.attributes["pv.model_error_status_code"] for span in model_spans} == {status}
    _assert_sanitized(
        ("SYNTHETIC_STUB_ERROR_BODY", "stub-key", "127.0.0.1"),
        review,
        tmp_path / "actions.jsonl",
        tracer.spans,
    )


@pytest.mark.parametrize(
    ("status", "failure_type"),
    [
        (401, "model_authentication_failed"),
        (403, "model_access_denied"),
    ],
)
def test_real_chatlitellm_authorization_failure_sends_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _local_model_stub: Callable[[list[int]], _ModelStub],
    status: int,
    failure_type: str,
) -> None:
    stub = _local_model_stub([status])
    _install_runtime(monkeypatch)
    settings = _stub_settings(stub, model_retries=2)

    review = _run_built_model(tmp_path, settings)

    assert stub.requests == 1
    assert _budget_model_calls(tmp_path) == 1
    assert review.delivery is None
    assert len(review.problems) == 1
    problem = review.problems[0]
    assert problem["type"] == failure_type
    assert problem["reason"] == "non_retryable"
    assert problem["status_code"] == status
    assert problem["retryable"] is False
    assert problem["attempts"] == 1

    actions = _actions(tmp_path)
    errors = [event for event in actions if event.get("tool") == "model_error"]
    assert len(errors) == 1
    assert errors[0]["failure_type"] == failure_type
    assert errors[0]["status_code"] == status
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "incomplete" and event.get("problems") == 1
        for event in actions
    )
    _assert_sanitized(
        ("SYNTHETIC_STUB_ERROR_BODY", "stub-key", "127.0.0.1"),
        review,
        tmp_path / "actions.jsonl",
    )


def test_real_chatlitellm_retry_recovers_without_stale_model_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _local_model_stub: Callable[[list[int]], _ModelStub],
) -> None:
    stub = _local_model_stub([429, 200])
    _install_runtime(monkeypatch)
    settings = _stub_settings(stub, model_retries=2)

    review = _run_built_model(tmp_path, settings)

    assert stub.requests == 2
    assert _budget_model_calls(tmp_path) == 2
    assert review.delivery is None
    assert len(review.problems) == 1
    assert review.problems[0]["type"] == "incomplete"
    assert review.problems[0]["reason"] == "delivery_not_requested"

    actions = _actions(tmp_path)
    errors = [event for event in actions if event.get("tool") == "model_error"]
    calls = [event for event in actions if event.get("tool") == "model_call"]
    assert len(errors) == 1
    assert errors[0]["failure_type"] == "model_rate_limited"
    assert errors[0]["status_code"] == 429
    assert len(calls) == 1
    assert calls[0]["finish_reason"] == "stop"
    _assert_sanitized(
        ("SYNTHETIC_STUB_ERROR_BODY", "stub-key", "127.0.0.1"),
        review,
        tmp_path / "actions.jsonl",
    )


def test_real_chatlitellm_zero_retries_sends_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _local_model_stub: Callable[[list[int]], _ModelStub],
) -> None:
    stub = _local_model_stub([429])
    _install_runtime(monkeypatch)
    settings = _stub_settings(stub, model_retries=0)

    review = _run_built_model(tmp_path, settings)

    assert stub.requests == 1
    assert _budget_model_calls(tmp_path) == 1
    assert review.delivery is None
    assert len(review.problems) == 1
    problem = review.problems[0]
    assert problem["type"] == "model_rate_limited"
    assert problem["reason"] == "retry_exhausted"
    assert problem["status_code"] == 429
    assert problem["attempts"] == 1
    errors = [event for event in _actions(tmp_path) if event.get("tool") == "model_error"]
    assert len(errors) == 1
    _assert_sanitized(
        ("SYNTHETIC_STUB_ERROR_BODY", "stub-key", "127.0.0.1"),
        review,
        tmp_path / "actions.jsonl",
    )


def test_real_chatlitellm_retry_respects_budget_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _local_model_stub: Callable[[list[int]], _ModelStub],
) -> None:
    stub = _local_model_stub([429])
    _install_runtime(monkeypatch)
    settings = _stub_settings(stub, model_retries=2, max_model_calls=1)

    review = _run_built_model(tmp_path, settings)

    assert stub.requests == 1
    assert _budget_model_calls(tmp_path) == 1
    assert review.delivery is None
    assert len(review.problems) == 1
    problem = review.problems[0]
    assert problem["type"] == "budget_exceeded"
    assert problem["reason"] == "model_call_limit"
    assert problem["limit"] == 1
    assert problem["used"] == 1

    actions = _actions(tmp_path)
    assert len([event for event in actions if event.get("tool") == "model_error"]) == 1
    assert any(
        event.get("tool") == "budget_exceeded"
        and event.get("reason") == "model_call_limit"
        and event.get("limit") == 1
        and event.get("used") == 1
        for event in actions
    )
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "incomplete" and event.get("problems") == 1
        for event in actions
    )
    _assert_sanitized(
        ("SYNTHETIC_STUB_ERROR_BODY", "stub-key", "127.0.0.1"),
        review,
        tmp_path / "actions.jsonl",
    )


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: RuntimeError("SYNTHETIC_INTERNAL_RUNTIME"),
        lambda: ValueError("SYNTHETIC_INTERNAL_VALUE"),
        lambda: OSError("SYNTHETIC_INTERNAL_OS"),
    ],
)
def test_unknown_internal_errors_propagate_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_factory: Callable[[], Exception],
) -> None:
    _install_runtime(monkeypatch)
    tracer = _Tracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    error = error_factory()
    model = _ScriptedModel(responder=lambda _messages: error)

    with pytest.raises(type(error)) as caught:
        _run(tmp_path, model, _settings(model_retries=2, otel_enabled=True))

    assert caught.value is error
    assert len(model.calls) == 1
    actions = _actions(tmp_path)
    assert any(event.get("tool") == "run_error" and event.get("error") == type(error).__name__ for event in actions)
    internal_errors = [
        event for event in actions
        if event.get("tool") == "model_error" and event.get("failure_type") == "internal_error"
    ]
    assert len(internal_errors) == 1
    _assert_sanitized(("SYNTHETIC_INTERNAL",), None, tmp_path / "actions.jsonl", tracer.spans)


def test_budget_persistence_oserror_propagates_through_model_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    error = OSError("SYNTHETIC_BUDGET_OSERROR")

    def fail_begin(self: TaskBudget, agent_role: str) -> Any:
        raise error

    monkeypatch.setattr(TaskBudget, "begin_model_call", fail_begin)
    model = _ScriptedModel(responder=lambda _messages: "NEVER")

    with pytest.raises(OSError) as caught:
        _run(tmp_path, model, _settings(model_retries=2))

    assert caught.value is error
    assert model.calls == []
    assert "SYNTHETIC_BUDGET_OSERROR" not in (tmp_path / "actions.jsonl").read_text(encoding="utf-8")


def test_budget_deadline_remains_reachable_without_model_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)

    async def block() -> str:
        await asyncio.sleep(10.0)
        return "NEVER"

    model = _ScriptedModel(responder=lambda _messages: block())
    settings = _settings(
        model_retries=2,
        task_timeout_seconds=1.5,
        job_started_at=time.time(),
    )

    review = _run(tmp_path, model, settings)

    assert review.delivery is None
    assert len(model.calls) == 1
    assert review.problems[0]["type"] == "task_timeout"
    assert review.problems[0]["reason"] == "deadline_exceeded"
    assert not any(
        event.get("failure_type") == "model_timeout"
        for event in _actions(tmp_path)
    )


def test_subagent_access_denied_does_not_overwrite_main_or_pollute_reused_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    lead_calls = 0
    subagent_history: list[list[BaseMessage]] = []

    def respond(messages: list[BaseMessage]) -> Any:
        nonlocal lead_calls
        system = _system_text(messages)
        human = _human_text(messages)
        if "整册光伏电气拓扑任务的主智能体" in system:
            lead_calls += 1
            if lead_calls == 1:
                return _tool_call(
                    "task",
                    {"description": "FIRST_FAILED_SCOPE", "subagent_type": "general-purpose", "unit_ids": ["P1"]},
                    "task-1",
                )
            if lead_calls == 2:
                return _tool_call(
                    "task",
                    {"description": "SECOND_RECOVERED_SCOPE", "subagent_type": "general-purpose", "unit_ids": ["P1"]},
                    "task-2",
                )
            if lead_calls == 3:
                return _tool_call(
                    "task",
                    {"description": "THIRD_REUSED_SCOPE", "subagent_type": "general-purpose", "unit_ids": ["P1"]},
                    "task-3",
                )
            if lead_calls == 4:
                return "MAIN_STOPPED_AFTER_SUBAGENT_CHECK"
            raise AssertionError("unexpected lead call")
        if "只读调查子智能体" in system:
            subagent_history.append(messages)
            if "FIRST_FAILED_SCOPE" in human:
                return _permission_denied("SYNTHETIC_SUBAGENT_DENIED")
            if "SECOND_RECOVERED_SCOPE" in human:
                return "RECOVERED_SUBAGENT_OBS"
            if "THIRD_REUSED_SCOPE" in human:
                return "REUSED_SUBAGENT_OBS"
            raise AssertionError("unexpected subagent scope")
        raise AssertionError("unexpected agent")

    model = _ScriptedModel(responder=respond)
    review = _run(tmp_path, model, _settings(model_retries=2))

    assert lead_calls == 4
    assert len(subagent_history) == 3
    assert len(model.calls) == 7
    assert review.delivery is None
    assert len(review.problems) == 1
    assert review.problems[0]["type"] == "incomplete"
    assert review.problems[0]["reason"] == "delivery_not_requested"
    assert "model_access_denied" not in json.dumps(review.problems)

    first = _messages_text(subagent_history[0])
    second = _messages_text(subagent_history[1])
    third = _messages_text(subagent_history[2])
    assert "FIRST_FAILED_SCOPE" in first
    assert "SECOND_RECOVERED_SCOPE" in second
    assert "FIRST_FAILED_SCOPE" not in second
    assert "model_access_denied" not in second
    assert "SECOND_RECOVERED_SCOPE" in third
    assert "RECOVERED_SUBAGENT_OBS" in third
    assert "THIRD_REUSED_SCOPE" in third
    assert "FIRST_FAILED_SCOPE" not in third
    assert "model_access_denied" not in third

    actions = _actions(tmp_path)
    errors = [event for event in actions if event.get("tool") == "model_error"]
    assert len(errors) == 1
    assert errors[0]["agent_kind"] == "subagent"
    assert errors[0]["agent_role"] == "general-purpose"
    assert errors[0]["failure_type"] == "model_access_denied"
    assert errors[0]["status_code"] == 403
    assert not any(
        event.get("tool") == "model_error" and event.get("agent_kind") == "main"
        for event in actions
    )
    _assert_sanitized(
        ("SYNTHETIC_SUBAGENT_DENIED", "SYNTHETIC_SECRET"),
        review,
        tmp_path / "actions.jsonl",
    )


def test_accepted_delivery_finishes_without_subsequent_main_model_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_runtime(monkeypatch)
    tracer = _Tracer()
    monkeypatch.setattr(runtime, "TRACER", tracer)
    calls = 0

    def respond(messages: list[BaseMessage]) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _tool_call("request_delivery", {"decision": "accept current version"}, "delivery-1")
        raise AssertionError("model called after accepted delivery")

    model = _ScriptedModel(responder=respond)
    review = _run(tmp_path, model, _settings(model_retries=2, otel_enabled=True))

    assert review.delivery is not None
    assert review.problems == []
    assert len(model.calls) == 1
    actions = _actions(tmp_path)
    assert not any(event.get("tool") == "model_error" for event in actions)
    assert any(
        event.get("tool") == "run_end" and event.get("status") == "delivered" and event.get("problems") == 0
        for event in actions
    )
    _assert_sanitized(
        ("SYNTHETIC_SECRET", "synthetic.invalid"),
        review,
        tmp_path / "actions.jsonl",
        tracer.spans,
    )
