from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pymupdf
import pytest
pytest.importorskip("langchain_core")
pytest.importorskip("pydantic_settings")
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from pv_agent.delivery import AcceptedStation, Review
from pv_agent.settings import AgentSettings
from pv_agent.station_runtime import STATION_REVIEW_MAX_UNITS, run_station
from pv_agent import station_runtime
from pv_topology.contracts.snapshot import StationSnapshot


def _snapshot(key: str) -> StationSnapshot:
    frame = {
        "uid": f"frame-{key}",
        "type": "pdf_display",
        "unit": "pt",
        "origin": [0, 0],
        "x_direction": "right",
        "y_direction": "down",
        "bounds": [0, 0, 100, 100],
        "rotation_deg": 0,
        "registration_status": "independent",
    }
    source = {
        "uid": f"source-{key}",
        "role": "main",
        "filename": f"{key}.pdf",
        "sha256": "a" * 64,
        "size_bytes": 1,
        "media_type": "application/pdf",
    }
    unit = {
        "uid": f"unit-{key}",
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
        "uid": f"ev-{key}",
        "unit_uid": unit["uid"],
        "coordinate_frame_uid": frame["uid"],
        "bbox": [0, 0, 100, 100],
        "description": "test",
    }
    topology = {
        "station": {"uid": f"station-{key}", "code": None, "name": key, "evidence_uids": []},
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
        "coverage": {
            "total_units": 1,
            "classified_units": 1,
            "extracted_units": 1,
            "reference_units": 0,
            "ignored_units": 0,
        },
        "validation": {"coverage_complete": True, "replay_consistent": True, "revisions_resolved": True},
    }
    return StationSnapshot(
        topology,
        {
            "sources": [source],
            "units": [unit],
            "evidence": [evidence],
            "model_confirmation": {"schema_version": 1, "batches": []},
        },
        {"issues": []},
        report,
    )


def _write_pdf(path: Path, label: str) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=100, height=100)
        page.insert_text((10, 20), label)
        document.save(path)


def _station_job(
    root: Path,
    booklet_ids: list[str],
    *,
    job_id: str = "job-batches",
) -> dict[str, Any]:
    booklets = []
    files = {}
    for index, booklet_id in enumerate(booklet_ids, start=1):
        name = f"input-{index}.pdf"
        _write_pdf(root / name, f"drawing-{index}")
        booklets.append({"booklet_id": booklet_id, "source": name, "references": []})
        files[name] = {"sha256": f"{index}" * 64, "size": 1}
    (root / ".station-inputs.json").write_text(json.dumps({
        "job_id": job_id,
        "project": "site",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "files": files,
    }), encoding="utf-8")
    return {
        "schema_version": 1,
        "job_id": job_id,
        "project": "site",
        "expected": None,
        "booklets": booklets,
    }


def _booklet_runtime(snapshots: dict[str, StationSnapshot]):
    async def run(booklet_root, source, references, settings, expected, thread_id, checkpointer, progress, **kwargs):
        booklet_id = Path(booklet_root).name
        return Review([], AcceptedStation(
            inputs_digest="digest",
            version=f"version-{booklet_id}",
            status="completed",
            input_hashes={},
            result={"task_id": thread_id, "source": source},
            decision="booklet accepted",
            provenance={},
            snapshot=snapshots[booklet_id],
        ))

    return run


def _prompt_parts(messages: list[BaseMessage]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    prompt = next(
        message.content
        for message in messages
        if isinstance(message, HumanMessage)
        and isinstance(message.content, str)
        and "跨册关系候选如下" in message.content
    )
    registrations = json.loads(
        prompt.split("跨册关系候选如下：\n", 1)[1].split("\n站级原图单元如下：", 1)[0]
    )
    units = json.loads(prompt.split("站级原图单元如下：\n", 1)[1])
    return registrations, units


class _BatchingReviewModel(BaseChatModel):
    prompts: list[dict[str, Any]] = Field(default_factory=list)
    call_count: int = 0
    completed_batches: int = 0
    stop_after_batches: int | None = None

    @property
    def _llm_type(self) -> str:
        return "pv-station-review-batching-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _BatchingReviewModel:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        phase = self.call_count % 3
        self.call_count += 1
        if phase == 0:
            if self.stop_after_batches is not None and self.completed_batches >= self.stop_after_batches:
                message: BaseMessage = AIMessage(content="结束本批复核。")
            else:
                registrations, units = _prompt_parts(messages)
                self.prompts.append({
                    "registration_ids": [row["uid"] for row in registrations],
                    "unit_ids": [row["unit_id"] for row in units],
                })
                message = AIMessage(content="", tool_calls=[{
                    "name": "view_unit",
                    "args": {"unit_id": row["unit_id"]},
                    "id": f"view-{self.call_count}-{index}",
                    "type": "tool_call",
                } for index, row in enumerate(units)])
        elif phase == 1:
            registrations, units = _prompt_parts(messages)
            refs = []
            for item in messages:
                if not isinstance(item, ToolMessage) or item.name != "view_unit":
                    continue
                payload = item.content if isinstance(item.content, list) else json.loads(item.content)
                text = next(row["text"] for row in payload if row.get("type") == "text")
                refs.append(json.loads(text)["source_ref"])
            assert [ref["unit_id"] for ref in refs] == [row["unit_id"] for row in units]
            message = AIMessage(content="", tool_calls=[{
                "name": "confirm_station_registration",
                "args": {
                    "unit_ids": [row["unit_id"] for row in units],
                    "source_refs": refs,
                    "observation": "已查看本批全部原图单元。",
                    "decisions": [{
                        "registration_id": row["uid"],
                        "judgment": "matched",
                        "status": "confirmed",
                        "evidence_class": "direct",
                        "basis": ["title"],
                        "reason": "本批原图标题一致。",
                    } for row in registrations],
                },
                "id": f"confirm-{self.call_count}",
                "type": "tool_call",
            }])
        else:
            self.completed_batches += 1
            message = AIMessage(content="本批复核已完成。")
        return ChatResult(generations=[ChatGeneration(message=message)])


class _UnexpectedStationReviewModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "pv-station-review-unexpected"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _UnexpectedStationReviewModel:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise AssertionError("completed station confirmation should be reused")


def _capture_review_configs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    configs = []
    original_build = station_runtime.AgentFactory.build

    def capture(self, *args, **kwargs):
        agent = original_build(self, *args, **kwargs)
        original_invoke = agent.ainvoke

        async def invoke(inputs, config=None, **invoke_kwargs):
            configs.append(config)
            return await original_invoke(inputs, config=config, **invoke_kwargs)

        agent.ainvoke = invoke
        return agent

    monkeypatch.setattr(station_runtime.AgentFactory, "build", capture)
    return configs


def test_station_review_batches_aliases_evidence_revisions_and_reuses_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booklet_ids = ["接入 册", "main", "dc", "中文 二", "access"]
    station_job = _station_job(tmp_path, booklet_ids)
    snapshots = {booklet_id: _snapshot(f"b{index}") for index, booklet_id in enumerate(booklet_ids)}
    review_configs = _capture_review_configs(monkeypatch)
    progress_events: list[dict[str, Any]] = []
    review_root = tmp_path / "station-review"
    revision_path = review_root / "workspace_revision.json"

    def progress(status: str, data: dict[str, Any]) -> None:
        event = dict(data)
        if revision_path.is_file():
            event["file_revision"] = json.loads(revision_path.read_text(encoding="utf-8"))["revision"]
        progress_events.append(event)

    settings = AgentSettings(_env_file=None, otel_enabled=False, model_retries=0)
    model = _BatchingReviewModel()
    first = asyncio.run(run_station(
        tmp_path,
        station_job,
        settings,
        None,
        "job-batches",
        None,
        progress,
        booklet_runtime=_booklet_runtime(snapshots),
        model=model,
    ))

    assert first.problems == []
    assert first.delivery is not None
    assert [prompt["registration_ids"] for prompt in model.prompts].__len__() == 3
    assert [len(prompt["registration_ids"]) for prompt in model.prompts] == [4, 4, 2]
    assert all(len(prompt["registration_ids"]) <= 4 for prompt in model.prompts)
    assert all(len(prompt["unit_ids"]) <= STATION_REVIEW_MAX_UNITS for prompt in model.prompts)
    assert [len(prompt["unit_ids"]) for prompt in model.prompts] == [5, 4, 3]
    submitted = [identifier for prompt in model.prompts for identifier in prompt["registration_ids"]]
    assert len(submitted) == len(set(submitted)) == 10

    assert [config["configurable"]["thread_id"] for config in review_configs] == [
        "job-batches:station-review",
        "job-batches:station-review:batch-2",
        "job-batches:station-review:batch-3",
    ]
    review_booklet = json.loads((review_root / "booklet.json").read_text(encoding="utf-8"))
    assert set(review_booklet["inventory"]["source_ids"]) == {"main", "ref1", "ref2", "ref3", "ref4"}

    confirmation_path = review_root / "station_confirmations.json"
    saved = json.loads(confirmation_path.read_text(encoding="utf-8"))
    assert [len(batch["decisions"]) for batch in saved["batches"]] == [4, 4, 2]
    state = json.loads((tmp_path / "station_review_state.json").read_text(encoding="utf-8"))
    assert state["phase"] == "ready_to_publish"
    assert state["station_review"]["topology_digest"]
    assert state["station_review"]["confirmation_digest"] == saved["digest"]
    assert state["station_review"]["version"] == first.delivery.version
    assert saved["topology_digest"] == state["station_review"]["confirmation_topology_digest"]
    assert all(batch["unit_ids"] and batch["source_refs"] for batch in saved["batches"])
    confirmation_progress = [
        event for event in progress_events
        if event.get("phase") == "station_registration_review" and "confirmation_id" in event
    ]
    assert len(confirmation_progress) == 3
    assert all(event["workspace_revision"] == event["file_revision"] for event in confirmation_progress)
    assert [event["workspace_revision"] for event in confirmation_progress] == sorted(
        event["workspace_revision"] for event in confirmation_progress
    )
    final_revision = json.loads(revision_path.read_text(encoding="utf-8"))["revision"]
    assert confirmation_progress[-1]["workspace_revision"] == final_revision

    snapshot = first.delivery.snapshot
    assert [row["booklet_id"] for row in snapshot.topology["booklets"]] == booklet_ids
    registrations = snapshot.topology["cross_file_registrations"]
    assert len(registrations) == 10
    assert all(row["status"] == "confirmed" and row["evidence_uids"] for row in registrations)
    assert {row["uid"] for row in registrations} == set(submitted)
    evidence_ids = {row["uid"] for row in snapshot.evidence["evidence"]}
    assert all(set(row["evidence_uids"]) <= evidence_ids for row in registrations)

    saved_bytes = confirmation_path.read_bytes()
    second = asyncio.run(run_station(
        tmp_path,
        station_job,
        settings,
        None,
        "job-batches",
        None,
        lambda status, data: None,
        booklet_runtime=_booklet_runtime(snapshots),
        model=_UnexpectedStationReviewModel(),
    ))
    assert second.problems == []
    assert second.delivery is not None
    assert second.delivery.version == first.delivery.version
    assert confirmation_path.read_bytes() == saved_bytes
    assert len(model.prompts) == 3
    assert len(review_configs) == 3

    changed_snapshots = {
        booklet_id: _snapshot(f"changed-{index}")
        for index, booklet_id in enumerate(booklet_ids)
    }
    changed_model = _BatchingReviewModel()
    third = asyncio.run(run_station(
        tmp_path,
        station_job,
        settings,
        None,
        "job-batches",
        None,
        lambda status, data: None,
        booklet_runtime=_booklet_runtime(changed_snapshots),
        model=changed_model,
    ))
    assert third.problems == []
    assert third.delivery is not None
    assert len(changed_model.prompts) == 3
    assert list((review_root / "station_confirmations.history").glob("*.json"))


def test_station_review_resume_limits_prompts_to_pending_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    booklet_ids = ["dc", "main", "ac", "中文 册", "access"]
    station_job = _station_job(tmp_path, booklet_ids, job_id="job-resume")
    snapshots = {booklet_id: _snapshot(f"r{index}") for index, booklet_id in enumerate(booklet_ids)}
    review_configs = _capture_review_configs(monkeypatch)
    settings = AgentSettings(_env_file=None, otel_enabled=False, model_retries=0)
    first_model = _BatchingReviewModel(stop_after_batches=1)

    first = asyncio.run(run_station(
        tmp_path,
        station_job,
        settings,
        None,
        "job-resume",
        None,
        lambda status, data: None,
        booklet_runtime=_booklet_runtime(snapshots),
        model=first_model,
    ))
    assert first.delivery is None
    assert any(problem["type"] == "station_model_confirmation_required" for problem in first.problems)
    confirmation_path = tmp_path / "station-review" / "station_confirmations.json"
    partial = json.loads(confirmation_path.read_text(encoding="utf-8"))
    assert len(partial["batches"]) == 1
    submitted_first = {decision["registration_id"] for decision in partial["batches"][0]["decisions"]}
    assert len(submitted_first) == 4
    assert len(first_model.prompts) == 1

    review_configs.clear()
    second_model = _BatchingReviewModel()
    second = asyncio.run(run_station(
        tmp_path,
        station_job,
        settings,
        None,
        "job-resume",
        None,
        lambda status, data: None,
        booklet_runtime=_booklet_runtime(snapshots),
        model=second_model,
    ))
    assert second.problems == []
    assert second.delivery is not None
    resumed_ids = [
        identifier
        for prompt in second_model.prompts
        for identifier in prompt["registration_ids"]
    ]
    assert len(resumed_ids) == len(set(resumed_ids)) == 6
    assert not submitted_first.intersection(resumed_ids)
    assert [len(prompt["registration_ids"]) for prompt in second_model.prompts] == [4, 2]
    assert [config["configurable"]["thread_id"] for config in review_configs] == [
        "job-resume:station-review:batch-2",
        "job-resume:station-review:batch-3",
    ]
    saved = json.loads(confirmation_path.read_text(encoding="utf-8"))
    assert len(saved["batches"]) == 3
    assert sum(len(batch["decisions"]) for batch in saved["batches"]) == 10


def test_station_runtime_does_not_copy_inputs_after_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pv_agent import budget

    clock = [1000.0]
    monkeypatch.setattr(budget, "time", lambda: clock[0])
    station_job = _station_job(tmp_path, ["first", "second"])
    snapshots = {name: _snapshot(name) for name in ("first", "second")}
    calls = []
    booklet_runtime = _booklet_runtime(snapshots)

    async def stop_after_first(booklet_root, *args, **kwargs):
        calls.append(Path(booklet_root).name)
        clock[0] = 1101.0
        return await booklet_runtime(booklet_root, *args, **kwargs)

    result = asyncio.run(run_station(
        tmp_path,
        station_job,
        AgentSettings(
            _env_file=None,
            otel_enabled=False,
            model_retries=0,
            task_timeout_seconds=100.0,
            job_started_at=1000.0,
        ),
        None,
        "job-batches",
        None,
        lambda status, data: None,
        booklet_runtime=stop_after_first,
    ))

    assert calls == ["first"]
    assert not (tmp_path / "booklets" / "second").exists()
    assert result.delivery is None
    assert any(problem["type"] == "task_timeout" for problem in result.problems)


def test_station_runtime_skips_copy_and_extraction_when_already_expired(tmp_path: Path) -> None:
    station_job = _station_job(tmp_path, ["first", "second"])
    snapshots = {name: _snapshot(name) for name in ("first", "second")}
    calls = []
    booklet_runtime = _booklet_runtime(snapshots)

    async def record_call(booklet_root, *args, **kwargs):
        calls.append(Path(booklet_root).name)
        return await booklet_runtime(booklet_root, *args, **kwargs)

    result = asyncio.run(run_station(
        tmp_path,
        station_job,
        AgentSettings(
            _env_file=None,
            otel_enabled=False,
            model_retries=0,
            task_timeout_seconds=1.0,
            job_started_at=1.0,
        ),
        None,
        "job-batches",
        None,
        lambda status, data: None,
        booklet_runtime=record_call,
    ))

    assert calls == []
    assert not (tmp_path / "booklets").exists()
    assert result.delivery is None
    assert result.problems[0]["type"] == "task_timeout"
