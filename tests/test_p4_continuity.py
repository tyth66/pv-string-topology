"""P4-5A continuity summaries, receipt invalidation, and closing estimates."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
import tarfile
from typing import Any
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from pv_agent.budget import TaskBudget, format_budget_note
from pv_agent.fact_progress import empty_fact_progress
from pv_agent.investigation_continuity import (
    REVIEWED_FACTS_PATH,
    VALIDATED_FACTS_PATH,
    canonical_script_digests,
    clean_checkpoint_metadata,
)
from pv_agent.settings import AgentSettings
from pv_topology.contracts.fact_snapshot import FACT_RULES
from pv_topology.contracts.facts import facts_digest, parse_facts


def _settings(*, timeout: float = 300.0, started: float = 100.0) -> AgentSettings:
    return AgentSettings(
        _env_file=None,
        max_model_calls=16,
        max_tool_calls=32,
        task_timeout_seconds=timeout,
        job_started_at=started,
        model_retries=0,
    )


def _facts(*, extra_module: bool = False, computations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    modules = ["M1", "M2"] + (["M3"] if extra_module else [])
    objects = [
        {
            "id": module,
            "kind": "module",
            "refs": ["E1"],
            "polygon": [[10.0 + 20 * i, 10.0], [20.0 + 20 * i, 10.0],
                        [20.0 + 20 * i, 20.0], [10.0 + 20 * i, 20.0]],
        }
        for i, module in enumerate(modules)
    ]
    objects.append({"id": "S1", "kind": "string", "refs": ["E1"], "original_code": "S-01"})
    return {
        "schema": "drawing-facts/2",
        "inventory_id": "inventory-test",
        "parent": None,
        "survey": [],
        "evidence": [{
            "id": "E1", "unit_id": "U1", "bbox": [0.0, 0.0, 100.0, 100.0],
            "seqnos": [1], "observation": "secret-original-note",
        }],
        "objects": objects,
        "relations": [{
            "id": "R1", "kind": "series", "subject": "S1",
            "membership": {"status": "confirmed", "value": modules, "refs": ["E1"], "basis": "original"},
            "order": {"status": "confirmed", "value": modules, "refs": ["E1"], "basis": "original"},
            "edges": [
                {"from": left, "to": right, "refs": ["E1"]}
                for left, right in zip(modules, modules[1:])
            ],
        }],
        "claims": [],
        "gaps": [],
        "computations": list(computations or []),
        "scripts": ["analysis.py"] if computations else [],
    }


def _raw(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _workspace_archive(files: dict[str, bytes]) -> bytes:
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, BytesIO(content))
    return buffer.getvalue()


def _read_workspace_archive(archive: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=BytesIO(archive), mode="r:gz") as bundle:
        for member in bundle.getmembers():
            if not member.isfile():
                continue
            stream = bundle.extractfile(member)
            if stream is not None:
                files[member.name.removeprefix("./")] = stream.read()
    return files


def _program_computation() -> dict[str, Any]:
    return {
        "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
        "archive": "scripts", "argv": ["python", "analysis.py"], "lock": "lock",
        "inputs": ["drawing.pdf"], "outputs": ["out.json"],
    }


def _validated_result(
    doc: dict[str, Any],
    *,
    action: str = "validate",
    replay_id: str | None = None,
    review_id: str | None = None,
    issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    raw = _raw(doc)
    checked = ["contract", "references", "evidence", "electrical", "original_relations"]
    if action in {"replay", "review"} or replay_id is not None:
        checked.append("replay")
    if action == "review":
        checked.append("source_review")
    result: dict[str, Any] = {
        "action": action,
        "raw": raw,
        "facts_digest": facts_digest(parse_facts(raw)),
        "rules": FACT_RULES,
        "checked": checked,
        "issues": list(issues or []),
        "requirements": {"total": 16, "confirmed": 16, "unresolved": 0, "missing": 0, "contradicted": 0},
        "verification": {"R1": {"membership": "supported", "order": "supported"}},
    }
    if replay_id is not None:
        result["replay_id"] = replay_id
    if review_id is not None:
        result["review_id"] = review_id
    return result


def _save_checkpoint(
    attempt: Path, *, workspace: bytes, session: bytes,
    digest: str = "d" * 64, image: str = "image:test",
) -> tuple[Any, dict[str, Any]]:
    from pv_agent.pi_workspace import Checkpoint

    sessions = attempt / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "pi.jsonl").write_bytes(session)
    checkpoint = Checkpoint(attempt, digest, "/inputs/drawing.pdf", image)
    checkpoint.binding["task_id"] = "task-one"
    metadata = asyncio.run(checkpoint.save(SimpleNamespace(snapshot=AsyncMock(return_value=workspace))))
    return checkpoint, metadata


def _result(
    doc: dict[str, Any],
    *,
    action: str = "validate",
    replay_id: str | None = None,
    review_id: str | None = None,
    rules: str = FACT_RULES,
    issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    raw = _raw(doc)
    checked = ["contract", "references", "evidence", "electrical", "original_relations"]
    if action == "replay" or replay_id:
        checked.append("replay")
    result: dict[str, Any] = {
        "action": action,
        "raw": raw,
        "facts_digest": sha256(raw).hexdigest(),
        "rules": rules,
        "checked": checked,
        "verification": {"R1": {"membership": "supported", "order": "supported"}},
        "issues": list(issues or []),
        "requirements": {
            "total": 16, "confirmed": 16, "unresolved": 0, "missing": 0, "contradicted": 0,
        },
    }
    if replay_id is not None:
        result["replay_id"] = replay_id
    if review_id is not None:
        result["review_id"] = review_id
    return result


def _view() -> dict[str, Any]:
    return {
        "action": "view", "unit_id": "U1", "source_id": "main",
        "bbox": [0.0, 0.0, 100.0, 100.0], "unit_bbox": [0.0, 0.0, 100.0, 100.0],
        "scale": 1, "can_cite": True,
    }


def _receipt(continuity: dict[str, Any], kind: str, receipt_id: str) -> dict[str, Any] | None:
    return next(
        (row for row in continuity["receipts"] if row["kind"] == kind and row["id"] == receipt_id),
        None,
    )


def test_continuity_receipts_are_bound_to_current_draft_scripts_and_rules(tmp_path: Path) -> None:
    computation = {
        "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
        "argv": ["python", "analysis.py"], "outputs": ["out.json"],
    }
    doc_a = _facts(computations=[computation])
    digest_a = sha256(_raw(doc_a)).hexdigest()
    replay_a = "a" * 64
    review_a = "b" * 64
    clock = [100.0]
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: clock[0])

    budget.after_tool_call("lead", "drawing_facts", _view())
    budget.after_tool_call("lead", "drawing_facts", _result(doc_a))
    budget.after_tool_call("lead", "drawing_facts", _result(doc_a, action="replay", replay_id=replay_a))
    budget.observe_scripts({"analysis.py": "1" * 64})
    budget.after_tool_call(
        "lead", "drawing_facts",
        _result(doc_a, action="review", replay_id=replay_a, review_id=review_a),
    )

    continuity = budget.snapshot()["continuity"]
    assert continuity["draft"]["facts_digest"] == digest_a
    assert continuity["draft"]["scripts"] == ["analysis.py"]
    assert continuity["draft"]["outputs"] == ["out.json"]
    assert continuity["checked"]["units"] == 1
    assert _receipt(continuity, "replay", replay_a)["scripts_sha256"] == budget.snapshot()["continuity"]["scripts_sha256"]
    assert _receipt(continuity, "review", review_a)["replay_id"] == replay_a
    assert continuity["latest_reviewed"]["matches_current"] is True
    assert continuity["deliverable"]["steps"] == ["submit"]

    changed_scripts = budget.observe_scripts({"analysis.py": "2" * 64})
    continuity = budget.snapshot()["continuity"]
    assert _receipt(continuity, "replay", replay_a) is None
    assert _receipt(continuity, "review", review_a) is None
    assert continuity["latest_reviewed"]["matches_current"] is False
    assert continuity["latest_reviewed"]["reason"] == "scripts_changed"
    assert continuity["remaining_computations"] == ["C1"]
    assert continuity["deliverable"]["steps"] == ["replay", "review", "submit"]
    reasons = {(row["kind"], row["id"], row["reason"]) for row in continuity["invalidated"]}
    assert ("replay", replay_a, "scripts_changed") in reasons
    assert ("review", review_a, "replay_invalidated") in reasons
    assert changed_scripts["changed"] is True

    doc_b = _facts(extra_module=True, computations=[computation])
    budget.after_tool_call("lead", "drawing_facts", _result(doc_b))
    continuity = budget.snapshot()["continuity"]
    assert continuity["draft"]["facts_digest"] == sha256(_raw(doc_b)).hexdigest()
    assert continuity["receipts"] == []
    assert continuity["latest_reviewed"]["review_id"] == review_a
    assert continuity["latest_reviewed"]["matches_current"] is False
    assert continuity["latest_reviewed"]["reason"] == "facts_changed"

    stale_rules = _result(doc_b, action="replay", replay_id="c" * 64, rules="drawing-facts/station-2")
    budget.after_tool_call("lead", "drawing_facts", stale_rules)
    continuity = budget.snapshot()["continuity"]
    assert _receipt(continuity, "replay", "c" * 64) is None
    assert any(row["reason"] == "rules_changed" for row in continuity["invalidated"])


def test_optional_telemetry_corruption_is_rebuilt_and_prompt_stays_bounded(tmp_path: Path) -> None:
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 120.0)
    doc = _facts(computations=[{"id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"]}])
    budget.after_tool_call("lead", "drawing_facts", _result(doc))
    budget.record_timing("model_call", 2.0)
    stored = json.loads((tmp_path / "task_budget.json").read_text(encoding="utf-8"))
    assert "continuity" not in stored
    stored["timings"] = {"model_call": ["bad"]}
    stored["checkpoint"] = ["bad"]
    stored["facts"]["receipts"] = [
        {"kind": "replay", "id": "x" * 64, "facts_digest": "secret", "rules": FACT_RULES}
        for _ in range(100)
    ]
    (tmp_path / "task_budget.json").write_text(json.dumps(stored), encoding="utf-8")

    restored = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 120.0)
    snapshot = restored.snapshot()
    note = format_budget_note(snapshot)
    assert snapshot["timings"]["model_call"]["average_seconds"] is None
    assert snapshot["continuity"]["draft"]["facts_digest"] == sha256(_raw(doc)).hexdigest()
    assert "secret-original-note" not in note
    assert len(note) <= 1800
    partial = clean_checkpoint_metadata({
        "task_id": "task", "progress": {"facts_digest": sha256(_raw(doc)).hexdigest()},
    })
    assert partial is not None
    assert partial["progress"] == {"facts_digest": sha256(_raw(doc)).hexdigest()}


def test_timing_feedback_reports_unknown_then_measured_and_closing_time_without_moving_deadline(
    tmp_path: Path,
) -> None:
    clock = [100.0]
    settings = _settings(timeout=120.0, started=100.0)
    budget = TaskBudget(tmp_path, settings, clock=lambda: clock[0])
    doc = _facts(computations=[{
        "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
        "argv": ["python", "analysis.py"], "outputs": ["out.json"],
    }])
    budget.after_tool_call("lead", "drawing_facts", _result(doc))
    initial = budget.snapshot()
    assert initial["timings"]["model_call"]["average_seconds"] is None
    assert initial["timings"]["tool_call"]["average_seconds"] is None
    assert initial["closing_estimate"]["seconds"] is None
    initial_note = format_budget_note(initial)
    assert "未知" in initial_note
    assert "收尾" in initial_note

    budget.record_timing("model_call", 3.0)
    budget.record_timing("model_call", 5.0)
    budget.record_timing("tool_call", 0.01)
    generic_only = budget.snapshot()
    assert generic_only["timings"]["tool_call"]["samples"] == 1
    assert generic_only["closing_estimate"]["seconds"] is None
    assert generic_only["closing_estimate"]["missing"] == [
        "facts_replay", "facts_review", "facts_submit",
    ]
    assert generic_only["closing_estimate"]["known_steps"] == []
    generic_note = format_budget_note(generic_only)
    assert "收尾估算未知" in generic_note
    assert "普通工具调用" not in generic_note

    budget.record_timing("facts_replay", 9.0)
    replay_only = budget.snapshot()
    assert replay_only["closing_estimate"]["seconds"] is None
    assert replay_only["closing_estimate"]["missing"] == ["facts_review", "facts_submit"]
    assert replay_only["closing_estimate"]["known_steps"] == ["replay"]
    assert replay_only["closing_estimate"]["known_seconds"] == 13.0
    replay_note = format_budget_note(replay_only)
    assert "收尾估算未知" in replay_note and "已知" in replay_note

    budget.record_timing("facts_review", 7.0)
    assert budget.snapshot()["closing_estimate"]["seconds"] is None
    budget.record_timing("facts_submit", 5.0)
    measured = budget.snapshot()
    assert measured["timings"]["model_call"]["average_seconds"] == 4.0
    assert measured["timings"]["model_call"]["samples"] == 2
    assert measured["closing_estimate"]["seconds"] is not None
    assert measured["closing_estimate"]["seconds"] > 0
    assert measured["closing_estimate"]["seconds"] == 33.0
    assert measured["closing_estimate"]["missing"] == []
    assert measured["remaining_seconds"] == 120.0
    budget.record_timing("restore", 0.5)

    before = budget.snapshot()["remaining_seconds"]
    request = {
        "model_calls": 2, "tool_calls": 2, "progress": "checked one unit",
        "remaining": "replay and review", "purpose": "finish current draft",
    }
    granted = budget.request_resources(**request)
    assert granted["remaining_seconds"] == before
    clock[0] = 215.0
    tight = budget.snapshot()
    assert tight["remaining_seconds"] == 5.0
    assert tight["closing_estimate"]["seconds"] > tight["remaining_seconds"]
    tight_note = format_budget_note(tight)
    assert "余时" in tight_note
    assert "恢复" in tight_note or "检查点" in tight_note
    assert "恢复均0.5s/1次" in tight_note
    assert len(tight_note) <= 1800


def test_recovery_copies_follow_only_successful_station_validate_and_review(tmp_path: Path) -> None:
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 100.0)
    doc = _facts(computations=[_program_computation()])
    raw = _raw(doc)
    replay_id = "a" * 64
    review_id = "b" * 64

    malformed = _validated_result(doc)
    malformed["raw"] = b"{"
    budget.after_tool_call("lead", "drawing_facts", malformed)
    budget.after_tool_call("lead", "drawing_facts", {**_validated_result(doc), "fragment": True})
    budget.after_tool_call("lead", "drawing_facts", {**_validated_result(doc), "scope": "R1"})
    budget.after_tool_call(
        "lead", "drawing_facts",
        {**_validated_result(doc), "checked": ["references", "electrical"]},
    )
    budget.after_tool_call("lead", "drawing_facts", {**_validated_result(doc), "rules": "drawing-facts/1"})
    assert budget.recovery_updates() == {}

    validated = _validated_result(doc)
    budget.after_tool_call("lead", "drawing_facts", validated)
    assert budget.recovery_updates() == {VALIDATED_FACTS_PATH: raw}
    assert budget.snapshot()["continuity"]["receipts"] == []

    for failed_review in (
        _validated_result(doc, action="review", replay_id=replay_id, review_id=review_id,
                          issues=[{"code": "BLOCK", "severity": "blocking"}]),
        {**_validated_result(doc, action="review", replay_id=replay_id, review_id=review_id),
         "checked": ["contract", "electrical"]},
        {**_validated_result(doc, action="review", replay_id=replay_id, review_id=review_id),
         "review_id": "not-a-digest"},
    ):
        budget.after_tool_call("lead", "drawing_facts", failed_review)
        assert budget.recovery_updates() == {VALIDATED_FACTS_PATH: raw}

    budget.observe_scripts({"analysis.py": "1" * 64})
    budget.after_tool_call(
        "lead", "drawing_facts",
        _validated_result(doc, action="replay", replay_id=replay_id),
    )
    budget.after_tool_call(
        "lead", "drawing_facts",
        _validated_result(doc, action="review", replay_id=replay_id, review_id=review_id),
    )
    assert budget.recovery_updates() == {
        VALIDATED_FACTS_PATH: raw,
        REVIEWED_FACTS_PATH: raw,
    }


def test_recovery_copy_keeps_valid_station_facts_over_default_file_limit(tmp_path: Path) -> None:
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 100.0)
    doc = _facts(computations=[_program_computation()])
    doc["evidence"][0]["observation"] = "x" * 4_825_355
    raw = _raw(doc)
    assert len(raw) > 4 * 1024 * 1024

    budget.after_tool_call("lead", "drawing_facts", _validated_result(doc))
    assert budget.recovery_updates() == {VALIDATED_FACTS_PATH: raw}


class _MemorySandbox:
    def __init__(self, snapshots: list[bool]) -> None:
        self.snapshots = snapshots
        self.files: dict[str, bytes] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def restore(self, archive: bytes) -> None:
        self.files = _read_workspace_archive(archive)

    async def operation(self, request: dict[str, Any]) -> dict[str, Any]:
        if request["op"] == "write":
            self.files[request["path"]] = request["content"].encode()
        return {}

    async def snapshot(self, *, scripts_only: bool = False) -> bytes:
        self.snapshots.append(scripts_only)
        return _workspace_archive(self.files)


def test_turn_checkpoint_stages_recovery_files_without_extra_snapshot_or_agent_overwrite(
    tmp_path: Path,
) -> None:
    from pv_agent.pi_runtime import _conversation
    from pv_agent.pi_workspace import Checkpoint, Workspace

    budget_root = tmp_path / "budget"
    budget_root.mkdir()
    budget = TaskBudget(budget_root, _settings(started=100.0), clock=lambda: 100.0)
    doc = _facts(computations=[_program_computation()])
    raw = _raw(doc)
    budget.after_tool_call("lead", "drawing_facts", _validated_result(doc))

    initial = {
        "facts.json": b'{"still":"agent-owned"}',
        "analysis.py": b"print('agent')\n",
        "drafts/manual.json": b'{"manual":true}',
    }
    snapshots: list[bool] = []

    def create(_record: dict[str, Any]) -> _MemorySandbox:
        return _MemorySandbox(snapshots)

    output = tmp_path / "pi" / "attempt-000001"
    (output / "sessions").mkdir(parents=True)
    (output / "sessions" / "pi.jsonl").write_bytes(b"session")
    checkpoint = Checkpoint(output, "d" * 64, "/inputs/drawing.pdf", "image:test")
    checkpoint.binding["task_id"] = "task-one"
    model_request = {
        "type": "extension_ui_request", "method": "input", "id": "model-1", "title": "pv-sandbox",
        "placeholder": json.dumps({"op": "model"}),
    }
    process, sent = _conversation_process([
        model_request,
        {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse", "content": []}},
        {"type": "turn_end", "message": {"stopReason": "toolUse"}},
        model_request,
        {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                               "content": [{"type": "text", "text": "done"}]}},
        {"type": "agent_settled", "aborted": False},
    ])
    gateway = SimpleNamespace(delivery=None, gaps=[], _commit_workspace=AsyncMock())
    report = {"tools": [], "model_calls": 0}
    workspace = Workspace(create, [], 30)
    workspace.files = _workspace_archive(initial)

    asyncio.run(_conversation(
        process, workspace, "继续", _settings(started=100.0), report, checkpoint,
        gateway=gateway, budget=budget,
    ))

    assert snapshots == [False]
    assert budget.recovery_updates() == {}
    assert len(sent) >= 2
    with ZipFile(output / "checkpoint.zip") as archive:
        saved = _read_workspace_archive(archive.read("workspace.tar.gz"))
    assert saved[VALIDATED_FACTS_PATH] == raw
    assert REVIEWED_FACTS_PATH not in saved
    for path, content in initial.items():
        assert saved[path] == content


def _conversation_process(events: list[dict[str, Any]]) -> tuple[SimpleNamespace, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    lines = iter(json.dumps(event).encode() + b"\n" for event in events)

    async def readuntil():
        line = next(lines, None)
        if line is None:
            raise asyncio.IncompleteReadError(b"", None)
        return line

    process = SimpleNamespace(
        stdin=SimpleNamespace(write=lambda line: sent.append(json.loads(line)), drain=AsyncMock()),
        stdout=SimpleNamespace(readuntil=readuntil),
        wait=AsyncMock(return_value=0),
    )
    return process, sent


def test_pi_recovery_prompt_and_turn_note_include_compact_current_summary(tmp_path: Path) -> None:
    from pv_agent.pi_runtime import _conversation

    clock = [100.0]
    budget = TaskBudget(tmp_path, _settings(timeout=200.0, started=100.0), clock=lambda: clock[0])
    doc = _facts(computations=[{"id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"]}])
    digest = sha256(_raw(doc)).hexdigest()
    replay_id = "d" * 64
    budget.after_tool_call("lead", "drawing_facts", _result(doc))
    budget.after_tool_call("lead", "drawing_facts", _result(doc, action="replay", replay_id=replay_id))
    budget.observe_scripts({"analysis.py": "4" * 64})
    budget.record_timing("model_call", 3.0)
    binding = {
        "drawing_sha256": "f" * 64, "source": "/inputs/drawing.pdf", "image": "image:test",
        "engine_sha256": "e" * 64, "task_id": "task-one",
    }
    checkpoint_meta = {
        **binding, "workspace_sha256": "1" * 64, "session_sha256": "2" * 64,
    }
    budget.record_checkpoint(checkpoint_meta, binding=binding)
    # Simulate a worker resuming an older committed workspace under the same task/binding.
    restored = {**checkpoint_meta, "workspace_sha256": "3" * 64, "session_sha256": "4" * 64}
    model_request = {
        "type": "extension_ui_request", "method": "input", "id": "model-1", "title": "pv-sandbox",
        "placeholder": json.dumps({"op": "model"}),
    }
    events = [
        model_request,
        {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                               "content": [{"type": "text", "text": "done"}]}},
        {"type": "agent_settled", "aborted": False},
    ]
    process, sent = _conversation_process(events)
    settings = _settings(timeout=200.0, started=100.0)
    report = {"tools": [], "model_calls": 0, "restored": restored}
    checkpoint = SimpleNamespace(binding=binding, save=AsyncMock(return_value=checkpoint_meta))

    asyncio.run(_conversation(
        process, None, "继续调查", settings, report, checkpoint, budget=budget,
    ))

    prompt = sent[0]["message"]
    assert "【恢复摘要】" in prompt
    assert "余时" in prompt
    assert digest[:12] in prompt
    assert replay_id[:12] in prompt
    assert "workspace" in prompt and "丢失" in prompt
    note = json.loads(sent[1]["value"])["note"]
    assert "【任务预算与进展】" in note
    assert "模型调用" in note and "工具调用" in note and "硬截止余" in note
    assert "analysis.py" in note
    assert "有效收据：无" in note
    assert "恢复点丢失范围：session, workspace" in note
    assert len(note) <= 1800


def test_pi_turn_uses_workspace_checkpoint_archive_without_second_snapshot(tmp_path: Path) -> None:
    from pv_agent.pi_runtime import _conversation, _workspace_script_digests
    from pv_agent.pi_workspace import Workspace

    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        content = b"print('cached')\n"
        info = tarfile.TarInfo("./analysis.py")
        info.size = len(content)
        archive.addfile(info, BytesIO(content))
    workspace = Workspace(lambda _: None, [], 30)
    assert _workspace_script_digests(workspace) == {}
    workspace.files = buffer.getvalue()

    async def forbidden_snapshot(**_kwargs):
        raise AssertionError("turn checkpoint must reuse Workspace.files")

    workspace.snapshot = forbidden_snapshot
    binding = {
        "drawing_sha256": "a" * 64, "source": "/inputs/a.pdf", "image": "image:a",
        "engine_sha256": "b" * 64, "task_id": "task-a",
    }
    checkpoint_meta = {**binding, "workspace_sha256": "c" * 64, "session_sha256": "d" * 64}
    checkpoint = SimpleNamespace(binding=binding, save=AsyncMock(return_value=checkpoint_meta))
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 100.0)
    model_request = {
        "type": "extension_ui_request", "method": "input", "id": "model-1", "title": "pv-sandbox",
        "placeholder": json.dumps({"op": "model"}),
    }
    events = [
        model_request,
        {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse", "content": []}},
        {"type": "turn_end", "message": {"stopReason": "toolUse"}},
        model_request,
        {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                               "content": [{"type": "text", "text": "done"}]}},
        {"type": "agent_settled", "aborted": False},
    ]
    process, _ = _conversation_process(events)
    gateway = SimpleNamespace(delivery=None, gaps=[], _commit_workspace=AsyncMock())
    report = {"tools": [], "model_calls": 0}

    asyncio.run(_conversation(
        process, workspace, "继续", _settings(started=100.0), report, checkpoint,
        gateway=gateway, budget=budget,
    ))

    snapshot = budget.snapshot()
    assert snapshot["checkpoint"] is not None
    assert snapshot["timings"]["checkpoint"]["samples"] == 1
    assert snapshot["continuity"]["scripts_sha256"] is not None
    assert workspace.timer is None


def test_canonical_script_digests_reads_only_selected_python_files() -> None:
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in (
            ("./analysis.py", b"print('selected')\n"),
            ("./helper.py", b"X = 1\n"),
            ("./notes.txt", b"not a script\n"),
            ("../escape.py", b"outside\n"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, BytesIO(content))
    archive = buffer.getvalue()
    selected = canonical_script_digests(archive, ["analysis.py", "notes.txt"])
    assert selected == {"analysis.py": sha256(b"print('selected')\n").hexdigest()}
    both = canonical_script_digests(archive)
    assert set(both) == {"analysis.py", "helper.py"}
    assert "selected" not in json.dumps(selected)


def test_unbound_replay_is_invalidated_when_scripts_change(tmp_path: Path) -> None:
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 100.0)
    doc = _facts(computations=[{
        "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
    }])
    replay_id = "e" * 64
    budget.observe_scripts({"analysis.py": "1" * 64})
    budget.after_tool_call("lead", "drawing_facts", _result(doc))
    budget.after_tool_call("lead", "drawing_facts", _result(doc, action="replay", replay_id=replay_id))
    unbound = budget.snapshot()["continuity"]
    assert _receipt(unbound, "replay", replay_id) is None
    assert unbound["remaining_computations"] == ["C1"]

    changed = budget.observe_scripts({"analysis.py": "2" * 64})
    continuity = budget.snapshot()["continuity"]
    assert changed["changed"] is True
    assert _receipt(continuity, "replay", replay_id) is None
    assert continuity["deliverable"]["steps"] == ["replay", "review", "submit"]
    assert any(
        row["kind"] == "replay" and row["id"] == replay_id and row["reason"] == "scripts_changed"
        for row in continuity["invalidated"]
    )


def test_restore_identity_mismatch_clears_evidence_without_refunding_used_budget(tmp_path: Path) -> None:
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 100.0)
    doc = _facts(computations=[{
        "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
    }])
    replay_id = "f" * 64
    review_id = "9" * 64
    binding = {
        "drawing_sha256": "1" * 64, "source": "/inputs/a.pdf", "image": "image:a",
        "engine_sha256": "2" * 64, "task_id": "task-a",
    }
    budget.after_tool_call("lead", "drawing_facts", _result(doc))
    budget.after_tool_call("lead", "drawing_facts", _result(doc, action="replay", replay_id=replay_id))
    budget.observe_scripts({"analysis.py": "3" * 64})
    budget.after_tool_call(
        "lead", "drawing_facts",
        _result(doc, action="review", replay_id=replay_id, review_id=review_id),
    )
    checkpoint = {**binding, "workspace_sha256": "4" * 64, "session_sha256": "5" * 64}
    budget.record_checkpoint(checkpoint, binding=binding)
    budget.begin_model_call("lead")

    other_binding = {**binding, "task_id": "task-b"}
    assessment = budget.observe_restore(checkpoint, other_binding)
    snapshot = budget.snapshot()
    assert assessment["identity_matches"] is False
    assert assessment["mismatches"] == ["task_changed"]
    assert snapshot["continuity"]["draft"] is None
    assert snapshot["continuity"]["receipts"] == []
    assert snapshot["continuity"]["deliverable"] is None
    assert snapshot["used"]["model_calls"] == 1


def test_restore_workspace_loss_invalidates_receipts_when_scripts_are_unchanged(tmp_path: Path) -> None:
    budget = TaskBudget(tmp_path, _settings(started=100.0), clock=lambda: 100.0)
    doc = _facts(computations=[_program_computation()])
    replay_id = "c" * 64
    review_id = "d" * 64
    binding = {
        "drawing_sha256": "1" * 64, "source": "/inputs/a.pdf", "image": "image:a",
        "engine_sha256": "2" * 64, "task_id": "task-a",
    }
    budget.observe_scripts({"analysis.py": "3" * 64})
    budget.after_tool_call("lead", "drawing_facts", _validated_result(doc))
    budget.after_tool_call(
        "lead", "drawing_facts",
        _validated_result(doc, action="replay", replay_id=replay_id),
    )
    budget.after_tool_call(
        "lead", "drawing_facts",
        _validated_result(doc, action="review", replay_id=replay_id, review_id=review_id),
    )
    checkpoint = {**binding, "workspace_sha256": "4" * 64, "session_sha256": "5" * 64}
    budget.record_checkpoint(checkpoint, binding=binding)
    budget.begin_model_call("lead")
    restored = {**checkpoint, "workspace_sha256": "6" * 64}

    assessment = budget.observe_restore(restored, binding)
    after = budget.snapshot()
    assert assessment["lost"] == ["workspace"]
    assert after["used"]["model_calls"] == 1
    assert after["continuity"]["receipts"] == []
    assert after["continuity"]["deliverable"] is None
    assert after["continuity"]["latest_reviewed"]["matches_current"] is False
    assert after["continuity"]["latest_reviewed"]["reason"] == "workspace_changed"


def test_empty_fact_progress_remains_json_compatible() -> None:
    state = empty_fact_progress()
    assert json.loads(json.dumps(state)) == state
    assert state["receipts"] == [] and state["invalidated_receipts"] == []


def test_checkpoint_save_retains_previous_turn_and_rejects_binding_mismatch(tmp_path: Path) -> None:
    from pv_agent.pi_workspace import Checkpoint

    attempt = tmp_path / "attempt-000001"
    old_workspace = _workspace_archive({"analysis.py": b"old"})
    _, first = _save_checkpoint(
        attempt,
        workspace=old_workspace,
        session=b"session-old",
    )
    assert not (attempt / "checkpoint.prev.zip").exists()
    _, second = _save_checkpoint(
        attempt,
        workspace=_workspace_archive({"analysis.py": b"new"}),
        session=b"session-new",
    )
    assert (attempt / "checkpoint.prev.zip").is_file()
    assert first["workspace_sha256"] != second["workspace_sha256"]

    (attempt / "checkpoint.zip").write_bytes(b"corrupt")
    next_root = tmp_path / "next"
    next_root.mkdir()
    target = Checkpoint(next_root, "d" * 64, "/inputs/drawing.pdf", "image:test")
    target.binding["task_id"] = "task-one"
    sandbox = SimpleNamespace(restore=AsyncMock())
    restored = asyncio.run(target.restore_latest(target.candidates([attempt]), sandbox))
    assert restored == first
    assert target.restore_seconds is not None and target.restore_seconds >= 0
    sandbox.restore.assert_awaited_once_with(old_workspace)

    mismatch = Checkpoint(next_root, "other-drawing", "/inputs/drawing.pdf", "image:test")
    mismatch.binding["task_id"] = "task-one"
    rejected = SimpleNamespace(restore=AsyncMock())
    with pytest.raises(ValueError, match="mismatch"):
        asyncio.run(mismatch.restore_latest(mismatch.candidates([attempt]), rejected))
    rejected.restore.assert_not_awaited()


def test_investigate_falls_back_to_previous_checkpoint_without_refunding_or_stale_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pv_agent import pi_booklet, pi_runtime

    settings = _settings(timeout=300.0, started=100.0)
    drawing_digest = sha256(b"drawing").hexdigest()
    old_workspace = _workspace_archive({"analysis.py": b"print('old')"})
    newest_workspace = _workspace_archive({"analysis.py": b"print('new')"})
    root = tmp_path / "pi"
    _, older_attempt = _save_checkpoint(
        root / "attempt-000001",
        workspace=_workspace_archive({"analysis.py": b"print('oldest')"}),
        session=b"session-oldest", digest=drawing_digest, image=settings.sandbox_image,
    )
    checkpoint, previous = _save_checkpoint(
        root / "attempt-000002", workspace=old_workspace, session=b"session-old",
        digest=drawing_digest, image=settings.sandbox_image,
    )
    _, latest = _save_checkpoint(
        root / "attempt-000002", workspace=newest_workspace, session=b"session-new",
        digest=drawing_digest, image=settings.sandbox_image,
    )
    (root / "attempt-000002" / "checkpoint.zip").write_bytes(b"corrupt")
    assert older_attempt["session_sha256"] != previous["session_sha256"]
    assert previous["session_sha256"] != latest["session_sha256"]

    budget = TaskBudget(tmp_path, settings, clock=lambda: 100.0)
    doc = _facts(computations=[{
        "id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"],
    }])
    replay_id = "a" * 64
    budget.after_tool_call("lead", "drawing_facts", _result(doc))
    budget.observe_scripts({"analysis.py": sha256(b"print('new')").hexdigest()})
    budget.after_tool_call("lead", "drawing_facts", _result(doc, action="replay", replay_id=replay_id))
    assert _receipt(budget.snapshot()["continuity"], "replay", replay_id) is not None
    for _ in range(3):
        budget.begin_model_call("lead")
    budget.record_checkpoint(latest, binding=checkpoint.binding)
    before = budget.snapshot()

    (tmp_path / "drawing.pdf").write_bytes(b"drawing")
    context = SimpleNamespace(source=b"drawing", filenames={"main": "drawing.pdf"})
    gateway = SimpleNamespace(
        settings=settings,
        root=tmp_path,
        drawing_inventory=context,
        _bound_task=lambda: "task-one",
        receipt=SimpleNamespace(exists=lambda: False),
        delivery=None,
        booklet={"inventory": "inventory-test", "units": []},
        expected=0,
    )

    @asynccontextmanager
    async def fake_drawing_sandbox(*_args, **_kwargs):
        yield SimpleNamespace()

    monkeypatch.setattr(pi_booklet, "pi_executable", lambda _settings: "/bin/pi")
    monkeypatch.setattr(pi_booklet, "sandbox_references", lambda _context: {})
    monkeypatch.setattr(pi_booklet, "BookletTools", lambda *args, **kwargs: SimpleNamespace(tools={}, schemas=[]))
    monkeypatch.setattr(pi_booklet, "drawing_sandbox", fake_drawing_sandbox)

    captured: list[dict[str, Any]] = []
    restored_files: list[bytes] = []

    async def fake_run_pi(executable, settings, sandbox, prompt, output, report, checkpoint, **kwargs):
        restored_files.append(sandbox.files)
        (output / "sessions").mkdir(parents=True, exist_ok=True)
        (output / "sessions" / "pi.jsonl").write_bytes(b"session-resumed")
        model_request = {
            "type": "extension_ui_request", "method": "input", "id": "model-1",
            "title": "pv-sandbox", "placeholder": json.dumps({"op": "model"}),
        }
        process, sent = _conversation_process([
            model_request,
            {"type": "message_start", "message": {"role": "assistant"}},
            {"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop",
                "content": [{"type": "text", "text": "done"}],
            }},
            {"type": "agent_settled", "aborted": False},
        ])
        await pi_runtime._conversation(
            process, sandbox, prompt, settings, report, checkpoint,
            gateway=kwargs["gateway"], tools=kwargs["tools"], budget=kwargs["budget"], audit=kwargs["audit"],
        )
        captured.extend(sent)

    monkeypatch.setattr(pi_booklet, "_run_pi", fake_run_pi)
    conclusion = asyncio.run(pi_booklet.investigate(
        gateway, budget, "drawing.pdf", {}, [], None,
        instructions="继续调查", skills={}, recovery_issues=(),
    ))

    assert conclusion == "done"
    assert restored_files == [old_workspace]
    report = json.loads((root / "attempt-000003" / "report.json").read_text(encoding="utf-8"))
    assert report["restored"] == previous

    after = budget.snapshot()
    assert after["used"] == {**before["used"], "model_calls": before["used"]["model_calls"] + 1}
    assert after["limits"] == before["limits"]
    assert after["timings"]["restore"]["samples"] == 1
    assert after["timings"]["restore"]["average_seconds"] is not None
    continuity = after["continuity"]
    assert continuity["receipts"] == []
    assert continuity["restore"]["lost"] == ["scripts", "session", "workspace"]
    assert any(row["id"] == replay_id and row["reason"] == "scripts_changed"
               for row in continuity["invalidated"])
    prompt = captured[0]["message"]
    assert "恢复点丢失范围：scripts, session, workspace" in prompt
    assert "有效收据：无" in prompt
    assert f"有效收据 replay#{replay_id[:12]}" not in prompt
    assert "恢复均" in json.loads(captured[1]["value"])["note"]
