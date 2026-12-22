from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pymupdf
import pytest
pytest.importorskip("langchain_core")
pytest.importorskip("pydantic_settings")
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from pv_agent.delivery import AcceptedStation, Review
from pv_agent.settings import AgentSettings
from pv_agent.station_runtime import run_station
from pv_topology.contracts.integrity import validate_references
from pv_topology.contracts.snapshot import StationSnapshot


def _snapshot(name: str) -> StationSnapshot:
    frame = {
        "uid": f"frame-{name}",
        "type": "pdf_display",
        "unit": "pt",
        "origin": [0, 0],
        "x_direction": "right",
        "y_direction": "down",
        "bounds": [0, 0, 10, 10],
        "rotation_deg": 0,
        "registration_status": "independent",
    }
    source = {
        "uid": f"source-{name}",
        "role": "main",
        "filename": f"{name}.pdf",
        "sha256": "a" * 64,
        "size_bytes": 1,
        "media_type": "application/pdf",
    }
    unit = {
        "uid": f"unit-{name}",
        "source_uid": source["uid"],
        "kind": "pdf_page",
        "page": 1,
        "layout": None,
        "frame_uid": frame["uid"],
        "decision": "extract",
        "duplicate_of": None,
        "reason": "test",
    }
    evidence = {
        "uid": f"ev-{name}",
        "unit_uid": unit["uid"],
        "coordinate_frame_uid": frame["uid"],
        "bbox": [0, 0, 10, 10],
        "description": "test",
    }
    topology = {
        "station": {"uid": f"station-{name}", "code": None, "name": name, "evidence_uids": []},
        "coordinate_frames": [frame],
        "coordinate_transforms": [],
        "modules": [],
        "strings": [],
        "relations": {"series": [], "string_connections": [], "terminal_mppts": [], "mppt_inverters": []},
        "inverters": [],
        "mppts": [],
        "terminals": [],
    }
    report = {
        "status": "completed",
        "summary": {"module_count": 0, "assigned_module_count": 0, "string_count": 0, "series_edge_count": 0},
        "claims": [],
        "counts": {},
        "unresolved_count": 0,
        "coverage": {"total_units": 1, "classified_units": 1, "extracted_units": 1, "reference_units": 0, "ignored_units": 0},
        "validation": {"coverage_complete": True, "replay_consistent": True, "revisions_resolved": True},
    }
    return StationSnapshot(topology, {"sources": [source], "units": [unit], "evidence": [evidence]}, {"issues": []}, report)


def _confirmed_snapshot(name: str) -> StationSnapshot:
    snapshot = _snapshot(name)
    evidence = {
        **snapshot.evidence,
        "model_confirmation": {"schema_version": 1, "batches": []},
    }
    return StationSnapshot(snapshot.topology, evidence, snapshot.issues, snapshot.report)


class _StationReviewModel(BaseChatModel):
    calls: list[list[BaseMessage]] = Field(default_factory=list)
    index: int = 0
    judgment: str = "matched"

    @property
    def _llm_type(self) -> str:
        return "pv-station-review-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append(list(messages))
        prompt = next(message.content for message in messages if hasattr(message, "content") and isinstance(message.content, str)
                      and "跨册关系候选如下" in message.content)
        if self.index == 0:
            units = json.loads(prompt.split("站级原图单元如下：", 1)[1])
            message = AIMessage(content="", tool_calls=[
                {"name": "view_unit", "args": {"unit_id": row["unit_id"]},
                 "id": f"view-{index}", "type": "tool_call"}
                for index, row in enumerate(units)
            ])
        elif self.index == 1:
            refs = []
            for item in messages:
                if not isinstance(item, ToolMessage) or item.name != "view_unit":
                    continue
                payload = item.content if isinstance(item.content, list) else json.loads(item.content)
                text = next(row["text"] for row in payload if row.get("type") == "text")
                refs.append(json.loads(text)["source_ref"])
            registrations = json.loads(prompt.split("跨册关系候选如下：\n", 1)[1].split("\n站级原图单元如下：", 1)[0])
            message = AIMessage(content="", tool_calls=[{
                "name": "confirm_station_registration",
                "args": {
                    "unit_ids": [ref["unit_id"] for ref in refs],
                    "source_refs": refs,
                    "observation": "两册原图的标题、编号和几何位置均支持匹配。",
                    "decisions": [{
                        "registration_id": row["uid"],
                        "judgment": self.judgment,
                        "status": "confirmed",
                        "evidence_class": "direct",
                        "basis": ["title"],
                        "reason": "原图中的标题一致。",
                    } for row in registrations],
                },
                "id": "confirm-1", "type": "tool_call",
            }])
        else:
            message = AIMessage(content="已完成跨册确认。")
        self.index += 1
        return ChatResult(generations=[ChatGeneration(message=message)])


class _UnexpectedStationReviewCall(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "pv-station-review-unexpected"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise AssertionError("station review model should be reused from the persisted confirmation")


def test_station_merge_records_unresolved_cross_file_relation():
    from pv_topology.contracts import merge_station_snapshots

    merged = merge_station_snapshots("job-1", "site", [("dc", _snapshot("dc")), ("ac", _snapshot("ac"))])

    assert merged.report["status"] == "completed_with_unresolved"
    assert merged.report["evidence_summary"] == {"direct": 0, "inferred": 0, "unresolved": 1}
    assert merged.topology["cross_file_registrations"][0]["status"] == "unresolved"
    assert merged.issues["issues"][0]["target_uid"] == merged.topology["cross_file_registrations"][0]["uid"]
    validate_references(merged.bodies())

    from pv_topology.contracts.bundle import build_bundle, read_bundle

    bundle = build_bundle("job-1", merged, "2026-12-20T00:00:00+00:00")
    assert [row["booklet_id"] for row in bundle["manifest.json"]["booklets"]] == ["dc", "ac"]
    read_bundle(bundle)


def test_station_merge_namespaces_booklet_uids():
    from pv_topology.contracts.station_merge import _namespace_snapshot

    snapshot = _snapshot("same")
    first = _namespace_snapshot(snapshot, "job-1", "dc")
    second = _namespace_snapshot(snapshot, "job-1", "ac")

    assert first.topology["station"]["uid"] != second.topology["station"]["uid"]
    assert first.evidence["sources"][0]["uid"] != second.evidence["sources"][0]["uid"]


def test_station_merge_rejects_cross_file_registration_with_wrong_unit_booklet():
    from pv_topology.contracts import merge_station_snapshots

    merged = merge_station_snapshots("job-1", "site", [("dc", _snapshot("dc")), ("ac", _snapshot("ac"))])
    registration = merged.topology["cross_file_registrations"][0]
    registration["left"]["unit_uid"] = registration["right"]["unit_uid"]

    with pytest.raises(ValueError, match="unit belongs to a different booklet"):
        validate_references(merged.bodies())


def test_station_merge_builds_candidate_graph_once_for_registry(monkeypatch):
    import pv_topology.contracts.station_merge as station_merge
    import pv_topology.contracts.station_registry as station_registry

    original = station_merge.build_entity_candidate_graph
    calls = []

    def counted_graph(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    def unexpected_rebuild(*args, **kwargs):
        raise AssertionError("candidate graph should be reused")

    monkeypatch.setattr(station_merge, "build_entity_candidate_graph", counted_graph)
    monkeypatch.setattr(station_registry, "build_entity_candidate_graph", unexpected_rebuild)

    merged = station_merge.merge_station_snapshots(
        "job-1", "site", [("dc", _snapshot("dc")), ("ac", _snapshot("ac"))],
    )

    assert len(calls) == 1
    assert merged.topology["station_entity_registry"]["candidate_graph"] == merged.topology["entity_candidate_graph"]


def test_station_runtime_runs_each_booklet_and_returns_one_delivery(tmp_path: Path):
    root = tmp_path / "station"
    root.mkdir()
    for name in ("dc.pdf", "ac.pdf"):
        with pymupdf.open() as document:
            page = document.new_page(width=100, height=100)
            page.insert_text((10, 20), name)
            document.save(root / name)
    (root / ".station-inputs.json").write_text(json.dumps({
        "job_id": "job-1",
        "project": "site",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "files": {
            "dc.pdf": {"sha256": "a" * 64, "size": 2},
            "ac.pdf": {"sha256": "b" * 64, "size": 2},
        },
    }), encoding="utf-8")
    station_job = {
        "schema_version": 1,
        "job_id": "job-1",
        "project": "site",
        "expected": None,
        "booklets": [
            {"booklet_id": "dc", "source": "dc.pdf", "references": []},
            {"booklet_id": "ac", "source": "ac.pdf", "references": []},
        ],
    }
    calls = []

    async def booklet_runtime(booklet_root, source, references, settings, expected, thread_id, checkpointer, progress, **kwargs):
        calls.append((booklet_root, source, thread_id))
        name = Path(source).stem
        delivery = AcceptedStation(
            inputs_digest="digest",
            version="version",
            status="completed",
            input_hashes={},
            result={"task_id": thread_id, "source": source},
            decision="booklet accepted",
            provenance={},
                snapshot=_confirmed_snapshot(name),
        )
        return Review([], delivery)

    result = asyncio.run(run_station(
        root,
        station_job,
        AgentSettings(_env_file=None, otel_enabled=False, model_retries=0),
        None,
        "job-1",
        None,
        lambda status, detail: None,
        booklet_runtime=booklet_runtime,
        model=_StationReviewModel(),
    ))

    assert result.problems == []
    assert result.delivery is not None
    assert [item[1] for item in calls] == ["dc.pdf", "ac.pdf"]
    assert (root / "booklets" / "dc" / "dc.pdf").is_file()
    assert result.delivery.snapshot.report["summary"]["booklet_count"] == 2


def test_station_runtime_reviews_originals_compiles_registration_and_reuses_confirmation(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "station"
    root.mkdir()
    for name in ("dc.pdf", "ac.pdf"):
        with pymupdf.open() as document:
            page = document.new_page(width=100, height=100)
            page.insert_text((10, 20), name)
            document.save(root / name)
    (root / ".station-inputs.json").write_text(json.dumps({
        "job_id": "job-1",
        "project": "site",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "files": {
            "dc.pdf": {"sha256": "a" * 64, "size": 2},
            "ac.pdf": {"sha256": "b" * 64, "size": 2},
        },
    }), encoding="utf-8")
    station_job = {
        "schema_version": 1,
        "job_id": "job-1",
        "project": "site",
        "expected": None,
        "booklets": [
            {"booklet_id": "dc", "source": "dc.pdf", "references": []},
            {"booklet_id": "ac", "source": "ac.pdf", "references": []},
        ],
    }
    booklet_calls = []
    review_configs = []

    from pv_agent.runtime import AgentFactory

    original_build = AgentFactory.build

    def capture_review_config(self, *args, **kwargs):
        agent = original_build(self, *args, **kwargs)
        original_invoke = agent.ainvoke

        async def invoke(inputs, config=None, **invoke_kwargs):
            review_configs.append(config)
            return await original_invoke(inputs, config=config, **invoke_kwargs)

        agent.ainvoke = invoke
        return agent

    monkeypatch.setattr(AgentFactory, "build", capture_review_config)

    async def booklet_runtime(booklet_root, source, references, settings, expected, thread_id, checkpointer, progress, **kwargs):
        booklet_calls.append(Path(source).stem)
        return Review([], AcceptedStation(
            inputs_digest="digest",
            version="version",
            status="completed",
            input_hashes={},
            result={"task_id": thread_id, "source": source},
            decision="booklet accepted",
            provenance={},
            snapshot=_confirmed_snapshot(Path(source).stem),
        ))

    settings = AgentSettings(_env_file=None, otel_enabled=False, model_retries=0)
    model = _StationReviewModel()
    first = asyncio.run(run_station(
        root, station_job, settings, None, "job-1", None, lambda status, detail: None,
        booklet_runtime=booklet_runtime, model=model,
    ))

    assert first.problems == []
    assert first.delivery is not None
    assert first.delivery.snapshot.topology["cross_file_registrations"][0]["status"] == "confirmed"
    assert first.delivery.snapshot.report["evidence_summary"]["direct"] == 1
    from pv_topology.contracts.bundle import build_bundle, read_bundle

    bundle = build_bundle("job-1", first.delivery.snapshot, "2026-12-20T00:00:00+00:00")
    read_bundle(bundle)
    assert bundle["evidence.json"]["station_confirmation"]["summary"]["decision_count"] == 1
    assert [row["booklet_id"] for row in bundle["manifest.json"]["booklets"]] == ["dc", "ac"]
    confirmation_path = root / "station-review" / "station_confirmations.json"
    saved_confirmation = confirmation_path.read_bytes()
    assert len(json.loads(saved_confirmation)["batches"]) == 1
    assert booklet_calls == ["dc", "ac"]
    assert model.index == 3

    second = asyncio.run(run_station(
        root, station_job, settings, None, "job-1", None, lambda status, detail: None,
        booklet_runtime=booklet_runtime, model=_UnexpectedStationReviewCall(),
    ))

    assert second.problems == []
    assert second.delivery is not None
    assert second.delivery.version == first.delivery.version
    assert confirmation_path.read_bytes() == saved_confirmation
    assert booklet_calls == ["dc", "ac", "dc", "ac"]
    assert review_configs[0]["configurable"]["thread_id"] == "job-1:station-review"
    assert review_configs[0]["metadata"]["pv_agent_role"] == "station-reviewer"


def test_station_runtime_recovers_completed_booklet_after_later_booklet_failure(tmp_path: Path, monkeypatch):
    root = tmp_path / "station"
    root.mkdir()
    for name in ("dc.pdf", "ac.pdf"):
        with pymupdf.open() as document:
            page = document.new_page(width=100, height=100)
            page.insert_text((10, 20), name)
            document.save(root / name)
    (root / ".station-inputs.json").write_text(json.dumps({
        "job_id": "job-1",
        "project": "site",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "files": {
            "dc.pdf": {"sha256": "a" * 64, "size": 2},
            "ac.pdf": {"sha256": "b" * 64, "size": 2},
        },
    }), encoding="utf-8")
    station_job = {
        "schema_version": 1,
        "job_id": "job-1",
        "project": "site",
        "expected": None,
        "booklets": [
            {"booklet_id": "dc", "source": "dc.pdf", "references": []},
            {"booklet_id": "ac", "source": "ac.pdf", "references": []},
        ],
    }
    calls = []
    accepted = {}

    async def booklet_runtime(booklet_root, source, references, settings, expected, thread_id, checkpointer, progress, **kwargs):
        booklet_id = Path(source).stem
        calls.append(booklet_id)
        if booklet_id == "ac" and calls.count("ac") == 1:
            return Review([{"type": "synthetic_booklet_failure"}])
        delivery = AcceptedStation(
            inputs_digest="digest",
            version=f"version-{booklet_id}",
            status="completed",
            input_hashes={},
            result={"task_id": thread_id, "source": source},
            decision="booklet accepted",
            provenance={},
            snapshot=_confirmed_snapshot(booklet_id),
        )
        accepted[booklet_id] = delivery
        (booklet_root / "booklet.json").write_text(json.dumps({"task_id": "a" * 32}), encoding="utf-8")
        (booklet_root / "accepted.json").write_text("persisted", encoding="utf-8")
        return Review([], delivery)

    def recover_delivery(booklet_root, task_id, expected, settings):
        booklet_id = booklet_root.name
        if (booklet_root / "accepted.json").is_file() and booklet_id in accepted:
            return accepted[booklet_id], []
        return None, []

    monkeypatch.setattr("pv_agent.delivery.recover_delivery", recover_delivery)
    first = asyncio.run(run_station(
        root, station_job, object(), None, "job-1", None, lambda status, detail: None,
        booklet_runtime=booklet_runtime,
    ))
    assert first.delivery is None
    assert first.problems[0]["type"] == "synthetic_booklet_failure"
    assert calls == ["dc", "ac"]

    second = asyncio.run(run_station(
        root, station_job, AgentSettings(_env_file=None, otel_enabled=False, model_retries=0),
        None, "job-1", None, lambda status, detail: None,
        booklet_runtime=booklet_runtime, model=_StationReviewModel(),
    ))

    assert second.problems == []
    assert second.delivery is not None
    assert calls == ["dc", "ac", "ac"]
    progress = json.loads((root / "station_progress.json").read_text(encoding="utf-8"))
    assert progress["booklets"]["dc"]["status"] == "completed"
    assert progress["booklets"]["ac"]["status"] == "completed"


@pytest.mark.parametrize("matched", [True, False])
def test_station_combines_separate_access_and_wiring_drawings(tmp_path, matched):
    import hashlib
    from pv_agent.gateway import Gateway, client_for
    from pv_agent.confirmations import required_relation_decisions
    from pv_topology.contracts.bundle import read_bundle
    from test_agent_automatic_delivery import booklet

    booklet(tmp_path / "both.pdf")
    files = {}
    with pymupdf.open(tmp_path / "both.pdf") as original:
        for index, name in enumerate(("dc.pdf", "table.pdf")):
            with pymupdf.open() as part:
                part.insert_pdf(original, from_page=index, to_page=index)
                part.save(tmp_path / name)
            raw = (tmp_path / name).read_bytes()
            files[name] = dict(object_key=name, content_type="application/pdf",
                               sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
    job = dict(schema_version=1, job_id="split", project="test", expected=2, booklets=[
        dict(booklet_id=name, source=name + ".pdf", references=[]) for name in ("table", "dc")
    ])
    inputs = dict(job_id="split", project="test", expected=2, files=files,
                  station_job=job, created_at="2026-12-22T00:00:00+00:00")
    (tmp_path / ".station-inputs.json").write_text(json.dumps(inputs))
    settings = AgentSettings(_env_file=None, otel_enabled=False, model_retries=0)
    calls = []

    async def extract(root, source, references, settings, expected, thread, checkpointer, progress, **kwargs):
        calls.append(source)
        assert source == "dc.pdf" and references == {"ref1": "table.pdf"}
        async with client_for(root) as client:
            gateway = Gateway(root, client, settings, expected, progress)
            gateway.enable_model_confirmation()
            await gateway.bind(source, references)
            assert (await gateway.extract_automatically())["status"] == "completed"
            refs = []
            for unit_id in sorted(gateway.units):
                response = await gateway.invoke("lead", "view_unit", {"unit_id": unit_id}, gateway.units)
                refs.append(json.loads(next(row["text"] for row in response if row["type"] == "text"))["source_ref"])
            topology = gateway.store.read_artifact(gateway.task, "topology")
            await gateway.confirm_booklet(
                unit_ids=sorted(gateway.units), region_ids=[], source_refs=refs, observation="两串接线与表格相符",
                decisions=[dict(target_object=target, field=field, status="confirmed",
                                evidence_class="direct", reason="已查阅原图")
                           for target, field in required_relation_decisions(topology)],
            )
            assert "accepted" in await gateway.request_delivery("原图与表格均已确认")
            return Review([], gateway.delivery)

    def run(model):
        return asyncio.run(run_station(tmp_path, job, settings, 2, "split", None, lambda *_: None,
                                       booklet_runtime=extract, model=model))

    result = run(_StationReviewModel(judgment="matched" if matched else "not_matched"))
    if not matched:
        assert result.delivery is None
        assert result.problems[0]["type"] == "joint_booklet_match_required"
        return
    assert not result.problems
    checked = read_bundle(result.delivery.bundle("split", inputs))
    assert checked.report["booklet_count"] == 2
    assert {row["booklet_id"] for row in checked.evidence["units"]} == {"dc", "table"}
    assert {(row["booklet_id"], row["filename"], row["role"]) for row in checked.evidence["sources"]} == {
        ("dc", "dc.pdf", "main"), ("table", "table.pdf", "main")}
    assert len(checked.topology["modules"]) == 8
    connections = checked.topology["relations"]["string_connections"]
    assert len(connections) == 2
    assert all(row["mppt"]["target_uid"] and row["terminal"]["target_uid"] for row in connections)
    assert run(_UnexpectedStationReviewCall()).delivery.version == result.delivery.version
    assert calls == ["dc.pdf"]
