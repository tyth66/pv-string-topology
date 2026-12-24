"""Pi RPC provider failures, accounting and isolation against a loopback HTTP server."""

import asyncio
import json
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import threading
from typing import Any

import pytest

pytest.importorskip("opensandbox")
pytest.importorskip("langchain_core")

from pv_agent import model_errors, pi_runtime
from pv_agent.budget import TaskBudget, TaskBudgetExceeded
from pv_agent.runtime import AgentAudit
from pv_agent.settings import AgentSettings
from pv_topology.model.probe import probe_image


class _StubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _ModelStub:
    """Local OpenAI-compatible responses for Pi RPC integration tests."""

    tool_call = None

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
                stub.body = json.loads(self.rfile.read(length))
                status = stub.statuses[min(stub.requests, len(stub.statuses) - 1)]
                stub.requests += 1
                if status == 200:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    delta, stop = {"role": "assistant", "content": "STUB_OK"}, "stop"
                    call = stub.tool_call(stub.body) if stub.tool_call else None
                    if call:
                        delta = {"role": "assistant", "tool_calls": [
                            {"index": 0, "id": f"call_{stub.requests}", "type": "function", "function": call},
                        ]}
                        stop = "tool_calls"
                    for delta, stop in [(delta, None), ({}, stop)]:
                        packet = {"choices": [{"index": 0, "delta": delta, "finish_reason": stop}]}
                        self.wfile.write(b"data: " + json.dumps(packet).encode() + b"\n\n")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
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
    stubs: list[_ModelStub] = []

    def start(statuses: list[int]) -> _ModelStub:
        stub = _ModelStub(statuses)
        stubs.append(stub)
        return stub

    yield start
    for stub in reversed(stubs):
        stub.close()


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


@pytest.mark.parametrize(("status", "category", "retryable"), [
    (400, "model_invalid_request", False), (401, "model_authentication_failed", False),
    (403, "model_access_denied", False), (404, "model_not_found", False),
    (408, "model_timeout", True), (429, "model_rate_limited", True),
    (502, "model_service_unavailable", True), (503, "model_service_unavailable", True),
])
def test_pi_errors_report_only_the_status_envelope(status, category, retryable):
    error = model_errors.PiModelError(f"{status}: synthetic-secret", 1)
    assert error.problem["type"] == category
    assert error.problem["retryable"] is retryable
    assert error.problem["status_code"] == status
    assert "synthetic-secret" not in str(error.problem)
    assert model_errors.classify_model_error(RuntimeError(f"HTTP {status}")) is None
    assert model_errors.PiModelError("secret 429", 1).status_code is None


@pytest.mark.parametrize(("responses", "retries", "limit", "outcome", "requests"), [
    ([200], 0, 2, "ok", 1),
    ([401], 1, 2, "model_authentication_failed", 1),
    ([403], 1, 2, "model_access_denied", 1),
    ([429, 200], 1, 2, "ok", 2),
    ([503], 1, 2, "model_service_unavailable", 2),
    ([503], 0, 2, "model_service_unavailable", 1),
    ([429], 1, 1, "budget", 1),
])
def test_pi_review_http_retries_and_budget(tmp_path, _local_model_stub, responses, retries, limit, outcome, requests):
    import base64

    if not shutil.which("pi"):
        pytest.skip("Pi executable not installed")
    stub = _local_model_stub(responses)
    settings = AgentSettings(_env_file=None, vlm_model="stub-model", vlm_api_key="local-only",
                             vlm_base_url=f"http://127.0.0.1:{stub.port}/v1", model_retries=retries,
                             task_timeout_seconds=20, max_model_calls=limit)
    budget = TaskBudget(tmp_path, settings)
    audit = AgentAudit(tmp_path)
    image = dict(type="image", mimeType="image/png", data=base64.b64encode(probe_image()).decode())
    run = pi_runtime.review_originals(settings, "Inspect", role="reviewer", audit=audit, budget=budget, images=[image])
    if outcome == "ok":
        assert asyncio.run(run) == "STUB_OK"
    elif outcome == "budget":
        with pytest.raises(TaskBudgetExceeded):
            asyncio.run(run)
    else:
        with pytest.raises(model_errors.PiModelError) as raised:
            asyncio.run(run)
        assert raised.value.problem["type"] == outcome
        assert raised.value.problem["attempts"] == requests
        assert "SYNTHETIC_STUB_ERROR_BODY" not in str(raised.value)
    assert stub.requests == requests == budget.snapshot()["used"]["model_calls"]
    assert not stub.body.get("tools")
    assert any(block["type"] == "image_url" for block in stub.body["messages"][1]["content"])
    events = (tmp_path / "actions.jsonl").read_text()
    assert "SYNTHETIC_STUB_ERROR_BODY" not in events and "local-only" not in events
    assert audit.summary()["model_requests"] == requests


def test_read_only_pi_exposes_only_scoped_tools_and_charges_the_shared_budget(tmp_path, _local_model_stub):
    from unittest.mock import Mock
    from langchain_core.tools import StructuredTool
    from pv_agent.pi_review import ReviewTools

    if not shutil.which("pi"):
        pytest.skip("Pi executable not installed")
    stub = _local_model_stub([200])
    stub.tool_call = lambda body: ({"name": "view_unit", "arguments": json.dumps({"unit_id": "P2"})}
                                   if stub.requests == 1 else None)
    settings = AgentSettings(_env_file=None, vlm_model="stub-model", vlm_api_key="local-only",
                             vlm_base_url=f"http://127.0.0.1:{stub.port}/v1", model_retries=0,
                             task_timeout_seconds=20, max_model_calls=2, max_tool_calls=1)
    budget = TaskBudget(tmp_path, settings)
    gateway = Mock()

    async def view_unit(unit_id: str):
        return "original:" + unit_id

    gateway.available.return_value = [StructuredTool.from_function(coroutine=view_unit, description="原图")]
    tools = ReviewTools(gateway, ["P2"])
    gateway.available.assert_called_once_with("reviewer", ["P2"])
    assert "error" in asyncio.run(tools.invoke("request_delivery", {}, None))
    result = asyncio.run(pi_runtime.review_originals(settings, "Inspect", role="reviewer", tools=tools, budget=budget))
    assert result == "STUB_OK"
    assert [tool["function"]["name"] for tool in stub.body["tools"]] == ["view_unit"]
    assert any(m["role"] == "tool" and m["content"] == "original:P2" for m in stub.body["messages"])
    assert budget.snapshot()["used"]["model_calls"] == 2
    assert budget.snapshot()["used"]["tool_calls"] == 1


def test_pi_main_http_reviews_two_pages_and_recovers_without_another_request(tmp_path, _local_model_stub):
    from pv_agent import runtime
    from test_agent_automatic_delivery import booklet

    if not shutil.which("pi"):
        pytest.skip("Pi executable not installed")
    booklet(tmp_path / "book.pdf")
    stub = _local_model_stub([200])
    settings = AgentSettings(_env_file=None, vlm_model="stub-model", vlm_api_key="local-only",
                             vlm_base_url=f"http://127.0.0.1:{stub.port}/v1", model_retries=0,
                             sandbox_domain="unused.invalid", task_timeout_seconds=30, max_model_calls=6)

    def respond(body):
        replies = [m["content"] for m in body["messages"] if m["role"] == "tool"]
        if len(replies) < 2:
            name, args = "view_unit", {"unit_id": f"P{len(replies) + 1}"}
        elif len(replies) == 2:
            name, args = "run_engine", {}
        elif len(replies) == 3:
            assert json.loads(replies[2])["strings"] == 2
            name, args = "confirmation_requirements", {"pending_only": True}
        elif len(replies) == 4:
            rows = json.loads(replies[3])["relations"]
            name = "confirm_booklet"
            args = dict(unit_ids=["P1", "P2"], region_ids=[], observation="fixture",
                        source_refs=[json.loads(r)["source_ref"] for r in replies[:2]],
                        decisions=[dict(target_object=r["target_object"], field=r["field"], status="confirmed",
                                        evidence_class="direct", reason="fixture") for r in rows])
        else:
            name, args = "request_delivery", {"decision": "fixture"}
        return {"name": name, "arguments": json.dumps(args)}

    stub.tool_call = respond

    def run():
        return asyncio.run(runtime.run_station_agent(tmp_path, "book.pdf", {}, settings, None, "book", lambda *_: None))

    first = run()
    assert first.delivery is not None, first.problems
    assert "model_confirmation_record" in first.delivery.provenance
    assert {"review_batches", "independent_review", "delegate_investigation", "bash"} <= {
        tool["function"]["name"] for tool in stub.body["tools"]
    }
    events = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    calls = [event for event in events if event["tool"] == "model_call"]
    assert len(calls) == 6
    assert all(call["tool_calls"] == 1 and call["seconds"] >= 0 for call in calls)
    assert (tmp_path / "pi/attempt-000001/checkpoint.zip").is_file()
    assert run().delivery.version == first.delivery.version
    assert stub.requests == 6
