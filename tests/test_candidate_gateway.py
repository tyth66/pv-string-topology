"""Gateway candidate visibility, original-evidence selection and local freeze handoff."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pytest.importorskip("mcp")
pytest.importorskip("pymupdf")

from mcp.server.mcpserver.exceptions import ToolError

from pv_agent import runtime
from pv_agent.delivery import Delivery
from pv_agent.gateway import Gateway, client_for
from pv_agent.settings import AgentSettings
from pv_topology.interfaces import mcp_server
from pv_topology.tools import candidate_versions as versions
from pv_topology.workflow import pipeline
from test_minimal_pipeline import wiring_config, wiring_pdf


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


def test_gateway_candidate_tools_scope_original_evidence_and_commit(tmp_path: Path) -> None:
    wiring_pdf(tmp_path / "book.pdf")

    async def exercise() -> None:
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            view = await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            source_ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            config = wiring_config()
            await _call(gateway, "lead", "extract", {"config": config})
            route_id = (await _call(gateway, "lead", "read_artifact", {"role": "topology"}))[
                "strings"][0]["route_id"]
            trial = await _call(gateway, "lead", "trial_regions", {
                "region_ids": ["P1-R1"], "config": config,
            })
            candidates = {}
            for mppt, terminal in (("MPPT1", "PV1"), ("MPPT2", "PV2")):
                candidate_config = {
                    **config,
                    "corrections": [_electrical(route_id, source_ref, mppt, terminal)],
                }
                merged = await _call(gateway, "lead", "merge_regions", {
                    "selections": {"P1-R1": trial["trial_id"]},
                    "config": candidate_config,
                })
                candidate_id = merged["candidate_id"]
                for operation in ("match_access", "compile_topology"):
                    await _call(gateway, "lead", operation, {"candidate_id": candidate_id})
                assert (await _call(gateway, "lead", "validate_topology", {
                    "candidate_id": candidate_id,
                }))["status"] == "completed"
                candidates[mppt] = candidate_id

            lead = {tool.name: tool for tool in gateway.available("lead")}
            analyst = {tool.name: tool for tool in gateway.available("analyst", {"P1"})}
            assert {"list_candidates", "diff_candidates", "select_candidate"} <= set(lead)
            assert {"list_candidates", "diff_candidates"} <= set(analyst)
            assert "select_candidate" not in analyst
            commit_schema = lead["commit_candidate"].args_schema
            assert {"rationale", "evidence_refs"} <= set(commit_schema["properties"])
            assert not {"rationale", "evidence_refs"} & set(commit_schema.get("required", []))

            a, b = candidates["MPPT1"], candidates["MPPT2"]
            listed = await _call(gateway, "lead", "list_candidates", {})
            assert {a, b} <= set(listed["valid_candidate_ids"])
            hidden = await _call(gateway, "analyst", "list_candidates", {}, set())
            assert hidden["candidates"] == [] and hidden["valid_candidate_ids"] == []
            assert "error" in await gateway.invoke(
                "analyst", "diff_candidates", {"candidate_a": a, "candidate_b": b}, set()
            )

            diff = await _call(gateway, "analyst", "diff_candidates", {
                "candidate_a": a, "candidate_b": b,
            }, {"P1"})
            assert diff["changed"] is True
            assert any("mppt" in item["fields"] for item in diff["connections"]["changed"])

            forged = await gateway.invoke("lead", "select_candidate", {
                "candidate_id": a,
                "rationale": "A matches the visible MPPT label",
                "evidence_refs": [{**source_ref, "bbox": [0, 0, 1, 1]}],
            }, gateway.units)
            assert isinstance(forged, dict) and "error" in forged

            selection = await _call(gateway, "lead", "select_candidate", {
                "candidate_id": a,
                "rationale": "A matches the visible MPPT label",
                "evidence_refs": [source_ref],
            })
            assert selection["candidate_id"] == a
            assert versions.require_candidate_selection(gateway.store, gateway.task, a)[
                "selection_digest"] == selection["selection_digest"]
            committed = await _call(gateway, "lead", "commit_candidate", {
                "candidate_id": a,
                "rationale": "A matches the visible MPPT label",
                "evidence_refs": [source_ref],
            })
            assert committed["status"] == "completed"
            assert json.loads((tmp_path / "selection.json").read_text(encoding="utf-8"))[
                "candidate"] == a
            delivery = await gateway.request_delivery("selected candidate A from original image evidence")
            assert "accepted" in delivery, delivery

    asyncio.run(exercise())


def test_reopened_frozen_gateway_rejects_writes_and_allows_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiring_pdf(tmp_path / "book.pdf")

    async def prepare() -> dict:
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            view = await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            source_ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            config = wiring_config()
            await _call(gateway, "lead", "extract", {"config": config})
            route_id = (await _call(gateway, "lead", "read_artifact", {"role": "topology"}))[
                "strings"][0]["route_id"]
            trial = await _call(gateway, "lead", "trial_regions", {
                "region_ids": ["P1-R1"], "config": config,
            })
            candidate_config = {
                **config,
                "corrections": [_electrical(route_id, source_ref, "MPPT1", "PV1")],
            }
            merged = await _call(gateway, "lead", "merge_regions", {
                "selections": {"P1-R1": trial["trial_id"]}, "config": candidate_config,
            })
            candidate_id = merged["candidate_id"]
            for operation in ("match_access", "compile_topology"):
                await _call(gateway, "lead", operation, {"candidate_id": candidate_id})
            assert (await _call(gateway, "lead", "validate_topology", {
                "candidate_id": candidate_id,
            }))["status"] == "completed"
            selection = await _call(gateway, "lead", "select_candidate", {
                "candidate_id": candidate_id,
                "rationale": "Matches the visible MPPT label",
                "evidence_refs": [source_ref],
            })
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": candidate_id})
            delivery = await gateway.request_delivery("selected the candidate from original evidence")
            assert "accepted" in delivery, delivery
            versions.freeze_candidate_selection(
                gateway.store,
                gateway.task,
                candidate_id,
                selection_digest=selection["selection_digest"],
            )
            return {
                "task": gateway.task,
                "candidate": candidate_id,
                "source_ref": source_ref,
                "config": config,
                "trial": trial["trial_id"],
                "version": delivery["accepted"],
                "revision": json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")),
            }

    state = asyncio.run(prepare())

    async def verify() -> None:
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            assert gateway.task == state["task"]
            topology = await _call(gateway, "lead", "read_artifact", {"role": "topology"})
            assert topology["strings"]
            listed = await _call(gateway, "lead", "list_candidates", {})
            assert listed["frozen"]["candidate_id"] == state["candidate"]
            await _call(gateway, "lead", "query_primitives", {"unit_id": "P1", "kind": "text"})
            await _call(gateway, "lead", "plan_regions", {"config": state["config"]})
            await _call(gateway, "lead", "calibrate_region", {"unit_id": "P1"})
            await _call(gateway, "lead", "read_candidate", {
                "candidate_id": state["candidate"], "section": "strings",
            })
            await _call(gateway, "lead", "diff_candidates", {
                "candidate_a": state["candidate"], "candidate_b": state["candidate"],
            })
            await _call(gateway, "lead", "read_trial", {
                "trial_id": state["trial"], "region_id": "P1-R1", "section": "calibration",
            })
            await _call(gateway, "lead", "trial_glyphs", {
                "trial_id": state["trial"], "region_id": "P1-R1",
            })

            blocked = (
                ("view_unit", {"unit_id": "P1"}),
                ("extract", {"config": state["config"]}),
                ("classify_units", {"units": {"P1": WIRING}}),
                ("trial_regions", {"region_ids": ["P1-R1"], "config": state["config"]}),
                ("merge_regions", {"selections": {"P1-R1": state["trial"]}, "config": state["config"]}),
                ("match_access", {"candidate_id": state["candidate"]}),
                ("compile_topology", {"candidate_id": state["candidate"]}),
                ("validate_topology", {"candidate_id": state["candidate"]}),
                ("commit_candidate", {"candidate_id": state["candidate"]}),
                ("select_candidate", {
                    "candidate_id": state["candidate"],
                    "rationale": "late change",
                    "evidence_refs": [state["source_ref"]],
                }),
                ("record_string_count", {
                    "count": 1,
                    "unit_id": "P1",
                    "source_ref": state["source_ref"],
                    "basis": "late change",
                }),
            )
            for name, args in blocked:
                reply = await gateway.invoke("lead", name, args, gateway.units)
                assert isinstance(reply, dict) and "frozen" in reply.get("error", ""), (name, reply)
            assert "frozen" in (await gateway.run_python("print('late')", {}))["error"]
            with gateway.review_session(), pytest.raises(ValueError, match="frozen"):
                await gateway.record_independent_observation(
                    ["P1"], 1, "late independent observation",
                )
            assert await gateway.request_delivery("late request") == {"accepted": state["version"]}
            revision = json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8"))
            assert revision == state["revision"]

            units_path = tmp_path / "runs" / state["task"] / "units.json"
            units_before = units_path.read_bytes()
            monkeypatch.setattr(pipeline, "WORKSPACE", tmp_path)
            monkeypatch.setattr(pipeline, "RUNS", tmp_path / "runs")
            with pytest.raises(ToolError, match="frozen"):
                mcp_server.classify_units(state["task"], {"P1": WIRING})
            with pytest.raises(ToolError, match="frozen"):
                mcp_server.view_unit(state["task"], "P1")
            assert units_path.read_bytes() == units_before

    asyncio.run(verify())


def test_gateway_request_delivery_rejects_invalidations_before_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = []
    gateway = Gateway(tmp_path, None, _settings(), None, lambda status, data: events.append((status, data)))
    gateway.task = "a" * 32
    gateway.store.task_directory(gateway.task, create=True)
    gateway.receipt.write_text(json.dumps({"tool": "extract", "candidate": None}), encoding="utf-8")
    monkeypatch.setattr(
        "pv_agent.gateway.tools.prepare_plan",
        lambda store, task: SimpleNamespace(invalidations=[{"revision_id": "rev-1"}]),
    )

    def fail_inspection(*args, **kwargs):
        raise AssertionError("inspect_delivery must not run with unresolved invalidations")

    monkeypatch.setattr("pv_agent.gateway.inspect_delivery", fail_inspection)
    result = asyncio.run(gateway.request_delivery("requested too early"))
    assert "accepted" not in result
    assert result["problems"][0]["type"] == "revision_invalidations"
    assert not (tmp_path / "accepted.json").exists()
    assert any(status == "correcting" for status, _ in events)


class _AsyncClient:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: object) -> bool:
        return False


class _FakeGateway:
    def __init__(self, root: Path, client: object, settings: AgentSettings, expected: int | None, progress) -> None:
        self.root = Path(root)
        self.task = "b" * 32
        self.units = {"P1"}
        self.booklet = {"task_id": self.task, "units": [{"unit_id": "P1"}]}
        self.delivery = None
        self.gaps: list[dict] = []
        self.progress = progress

    async def bind(self, source: str, references: dict[str, str]) -> dict:
        return self.booklet

    def available(self, role: str, scope=None) -> list:
        return []


class _FakeAgent:
    def __init__(self, gateway: _FakeGateway, delivery: Delivery) -> None:
        self.gateway = gateway
        self.delivery = delivery

    async def ainvoke(self, value: object, config: object) -> dict:
        self.gateway.delivery = self.delivery
        return {"messages": []}


def _delivery(candidate_id: str) -> Delivery:
    return Delivery(
        version="v1",
        status="completed",
        input_hashes={},
        scope={},
        settings={},
        corrections={},
        result={},
        topology={},
        manifest={},
        issues={},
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
    monkeypatch.setattr(runtime, "build_booklet_agent", lambda *args, **kwargs: _FakeAgent(args[1], delivery))
    calls: list[tuple] = []

    def freeze(*args, **kwargs):
        calls.append((args, kwargs))
        return {"cleanup_complete": True}

    monkeypatch.setattr(runtime, "freeze_candidate_selection", freeze)
    local_root = tmp_path / "local"
    local_root.mkdir()
    (local_root / "book.pdf").write_bytes(b"source")
    review = asyncio.run(runtime.run_booklet(
        local_root, "book.pdf", {}, _settings(), None, "thread-local", None, lambda *args: None,
    ))
    assert review.delivery is delivery and review.problems == []
    assert len(calls) == 1
    assert calls[0][0][1] == "b" * 32 and calls[0][0][2] == "c" * 32
    assert calls[0][1]["selection_digest"] == "selection-digest"

    calls.clear()
    service_root = tmp_path / "service"
    service_root.mkdir()
    (service_root / "book.pdf").write_bytes(b"source")
    review = asyncio.run(runtime.run_booklet(
        service_root, "book.pdf", {}, _settings(), None, "thread-service", None, lambda *args: None,
        freeze_after_delivery=False,
    ))
    assert review.delivery is delivery and calls == []

    def fail_freeze(*args, **kwargs):
        raise OSError("cleanup interrupted")

    monkeypatch.setattr(runtime, "freeze_candidate_selection", fail_freeze)
    failure_root = tmp_path / "failure"
    failure_root.mkdir()
    (failure_root / "book.pdf").write_bytes(b"source")
    review = asyncio.run(runtime.run_booklet(
        failure_root, "book.pdf", {}, _settings(), None, "thread-failure", None, lambda *args: None,
    ))
    assert review.delivery is delivery and review.problems == []
    actions = [json.loads(line) for line in (failure_root / "actions.jsonl").read_text().splitlines()]
    assert any(item.get("tool") == "candidate_freeze_failed" for item in actions)
