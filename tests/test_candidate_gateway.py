"""Gateway candidate visibility, original-evidence selection and local freeze handoff."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pytest.importorskip("mcp")
pytest.importorskip("pymupdf")


from pv_agent import runtime
from pv_agent.delivery import DeliveryReceipt
from pv_agent.gateway import Gateway
from pv_agent.settings import AgentSettings


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "visible string path"}


def _settings() -> AgentSettings:
    return AgentSettings(_env_file=None, otel_enabled=False)


async def _call(gateway: Gateway, role: str, name: str, args: dict, scope=None):
    reply = await gateway.invoke(role, name, args, gateway.units if scope is None else scope)
    assert not (isinstance(reply, dict) and "error" in reply), reply
    return json.loads(reply) if isinstance(reply, str) else reply


def _electrical(route_id: str, reference: dict, mppt: str, terminal: str) -> dict:
    return {
        "type": "electrical",
        "region_id": "P1-R1",
        "route_id": route_id,
        "inverter_id": "INV-A",
        "mppt": mppt,
        "terminal": terminal,
        "basis": "visible original device labels",
        "source_ref": reference,
    }


class _AsyncClient:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: object) -> bool:
        return False


class _FakeGateway:
    def __init__(self, root: Path, client: object, settings: AgentSettings, expected: int | None, progress) -> None:
        self.root = Path(root)
        self.settings, self.expected = settings, expected
        self.receipt = self.root / "selection.json"
        self.task = "b" * 32
        self.units = {"P1"}
        self.booklet = {"task_id": self.task, "units": [{"unit_id": "P1"}]}
        self.delivery = None
        self.gaps: list[dict] = []
        self.progress = progress

    def enable_model_confirmation(self):
        self.require_model_confirmation = True

    async def bind(self, source: str, references: dict[str, str], *, inventory_only: bool) -> dict:
        return self.booklet

    def available(self, role: str, scope=None) -> list:
        return []


def _delivery(candidate_id: str) -> DeliveryReceipt:
    return DeliveryReceipt(
        version="v1",
        status="completed",
        input_hashes={},
        inputs_digest="a" * 64,
        result={},
        decision="selected from original image",
        provenance={
            "candidate": candidate_id,
            "candidate_selection": {"selection_digest": "selection-digest"},
        },
    )


def test_local_delivery_freezes_only_when_enabled_and_failure_keeps_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "client_for", lambda root: _AsyncClient())
    monkeypatch.setattr(runtime, "Gateway", _FakeGateway)
    delivery = _delivery("c" * 32)
    async def deliver(gateway, *args, **kwargs):
        gateway.delivery = delivery

    monkeypatch.setattr("pv_agent.pi_booklet.investigate", deliver)
    calls: list[tuple] = []

    def freeze(*args, **kwargs):
        calls.append((args, kwargs))
        return {"cleanup_complete": True}

    monkeypatch.setattr(runtime, "freeze_candidate_selection", freeze)
    local_root = tmp_path / "local"
    local_root.mkdir()
    (local_root / "book.pdf").write_bytes(b"source")
    review = asyncio.run(runtime.run_station_agent(
        local_root, "book.pdf", {}, _settings(), None, "thread-local", lambda *args: None,
    ))
    assert review.delivery is delivery and review.problems == []
    assert len(calls) == 1
    assert calls[0][0][1] == "b" * 32 and calls[0][0][2] == "c" * 32
    assert calls[0][1]["selection_digest"] == "selection-digest"

    calls.clear()
    service_root = tmp_path / "service"
    service_root.mkdir()
    (service_root / "book.pdf").write_bytes(b"source")
    review = asyncio.run(runtime.run_station_agent(
        service_root, "book.pdf", {}, _settings(), None, "thread-service", lambda *args: None,
        freeze_after_delivery=False,
    ))
    assert review.delivery is delivery and calls == []

    def fail_freeze(*args, **kwargs):
        raise OSError("cleanup interrupted")

    monkeypatch.setattr(runtime, "freeze_candidate_selection", fail_freeze)
    failure_root = tmp_path / "failure"
    failure_root.mkdir()
    (failure_root / "book.pdf").write_bytes(b"source")
    review = asyncio.run(runtime.run_station_agent(
        failure_root, "book.pdf", {}, _settings(), None, "thread-failure", lambda *args: None,
    ))
    assert review.delivery is delivery and review.problems == []
    actions = [json.loads(line) for line in (failure_root / "actions.jsonl").read_text().splitlines()]
    assert any(item.get("tool") == "candidate_freeze_failed" for item in actions)
