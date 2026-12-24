"""Bounded automatic drawing revision for association runs."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("sqlalchemy")

from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from pv_agent import runtime as runtime_module
from pv_agent.association_review import DrawingRevision
from pv_agent.runtime import _request_delivery_tool
from pv_agent.settings import AgentSettings
from pv_service import association as association_service
from pv_service import worker
from pv_service.database import Job, Repository
from pv_service.settings import ServiceSettings
from pv_topology.contracts.drawing import uid as drawing_unit_uid


def _settings(tmp_path: Path) -> ServiceSettings:
    return ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'revision.db'}",
        redis_url="redis://localhost:6379/0",
        mongodb_uri="mongodb://localhost:27017",
        minio_endpoint="localhost:9000",
        minio_access_key="access",
        minio_secret_key=SecretStr("secret"),
        minio_secure=False,
        minio_bucket="pv-results",
        work_root=tmp_path / "work",
        api_tokens={"alice": "token"},
    )


class _RevisionStorage:
    def __init__(self) -> None:
        self.contracts: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, bytes]] = {}
        self.snapshots: dict[str, Any] = {}

    def put_inputs(self, job_id: str, files: dict[str, bytes], *, contract: dict) -> dict[str, str]:
        self.contracts[job_id] = {
            **contract,
            "job_id": job_id,
            "files": {
                name: {"filename": contract["filenames"][name]}
                for name in files
            },
        }
        self.files[job_id] = dict(files)
        return {name: sha256(data).hexdigest() for name, data in files.items()}

    def _read_inputs(self, job_id: str) -> dict[str, Any]:
        return dict(self.contracts[job_id])

    def original_inputs(self, job_id: str) -> dict[str, bytes]:
        return dict(self.files[job_id])

    def published_snapshot(self, job_id: str, index: dict[str, Any]) -> Any:
        assert index["job_id"] == job_id
        return self.snapshots[job_id]


def _source_drawing(repo: Repository, storage: _RevisionStorage) -> str:
    files = {"main.pdf": b"%PDF-1.7 original drawing"}
    contract = {
        "schema_version": "2.0",
        "created_at": "2026-12-22T00:00:00+00:00",
        "project": "site-a",
        "expected": 12,
        "filenames": {"main.pdf": "original.pdf"},
    }
    hashes = storage.put_inputs("drawing-1", files, contract=contract)
    repo.create("alice", "site-a", "drawing-1", hashes, 12, plant_id="819")
    assert repo.claim("drawing-1", "drawing-attempt") is not None
    index = {
        "schema_version": "2.0",
        "job_id": "drawing-1",
        "version": "drawing-v1",
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish("drawing-1", "drawing-attempt", "completed", {}, index=index)
    storage.snapshots["drawing-1"] = SimpleNamespace(plant_id="819", drawing_id="drawing-1")
    return "drawing-v1"


def _run_job(repo: Repository, *, revision_depth: int | None = None) -> dict[str, Any]:
    inputs: dict[str, Any] = {
        "kind": "association",
        "plant_id": "819",
        "drawing_job_id": "drawing-1",
        "own_drawing_job": False,
    }
    if revision_depth is not None:
        inputs["revision_depth"] = revision_depth
    stored, created = repo.create_association_run(
        "alice", "site-a", "run-1", inputs, drawing_job=None
    )
    assert created and stored == "run-1"
    return repo.claim("run-1", "attempt-1") or {}


def _install_contract(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    versions: list[str] = []
    monkeypatch.setattr(association_service, "read_device_snapshot", lambda payload, plant: SimpleNamespace())
    monkeypatch.setattr(association_service, "bind_components", lambda *args: {})
    monkeypatch.setattr(association_service, "validate_mapping_contract", lambda *args: None)

    def associate_mapping(snapshot, devices, *, drawing_version, component_ids=None, observations=None):
        versions.append(drawing_version)
        return {
            "strings": {"s1": {"drawing_string_no": getattr(snapshot, "number", 1), "evidence_refs": ["ev-1"]}},
            "mapping_id": f"mapping-{drawing_version}",
            "device_version": "device-v1",
            "status": "completed",
            "plant_id": "819",
            "drawing_version": drawing_version,
            "issues": [],
        }

    monkeypatch.setattr(association_service, "associate_mapping", associate_mapping)
    return versions


def _finding(*, source_version: str = "drawing-v1") -> DrawingRevision:
    return DrawingRevision(
        "inv-1",
        ["unit-1"],
        "接入表串号与设备候选冲突",
        drawing_uids=["s1"],
        drawing_inverter_uids=["inv-1"],
        group_id="group-1",
        target_uids=["s1"],
        candidate_device_strings=["dev-s1", "dev-s2"],
        evidence_uids=["ev-1"],
        discrepancy={"field": "drawing_string_no", "extracted": 1, "observed": 2},
        source_version=source_version,
    )


@pytest.mark.parametrize("new_number", [1, 2, 3])
def test_eligible_finding_reuses_run_and_clones_original_into_revision_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_number: int
) -> None:
    repo = Repository(_settings(tmp_path))
    storage = _RevisionStorage()
    _source_drawing(repo, storage)
    run = _run_job(repo)
    versions = _install_contract(monkeypatch)
    provider_calls: list[tuple[str, str]] = []
    queued: list[str] = []
    findings: list[dict[str, Any]] = []

    def investigate(context):
        findings.append({"drawing_job_id": context.drawing_job_id, "version": context.drawing_version})
        if context.drawing_job_id == "drawing-1":
            raise _finding()
        return None

    result = association_service.run_association(
        "run-1",
        "attempt-1",
        repository=repo,
        storage=storage,
        job=run,
        fetch_provider=lambda owner, plant: provider_calls.append((owner, plant)) or {"plant_id": plant},
        investigator=investigate,
        revision_enqueue=queued.append,
    )

    assert result["status"] == "waiting_inputs"
    revision_job_id = result["drawing_job_id"]
    assert revision_job_id != "drawing-1"
    assert queued == [revision_job_id]
    assert result["drawing_revision"] == {
        **_finding().finding,
        "source_version": "drawing-v1",
    }
    association = repo.get("run-1", owner="alice")
    assert association is not None
    assert association["owner"] == "alice"
    assert association["inputs"]["plant_id"] == "819"
    assert association["inputs"]["drawing_job_id"] == revision_job_id
    assert association["inputs"]["revision_depth"] == 1
    assert repo.get_association_devices("run-1", owner="alice") == {"plant_id": "819"}
    revision = repo.get(revision_job_id, owner="alice")
    original = repo.get("drawing-1", owner="alice")
    assert revision is not None and original is not None
    assert revision["owner"] == original["owner"] == "alice"
    assert revision["project"] == original["project"] == "site-a"
    assert revision["plant_id"] == original["plant_id"] == "819"
    assert revision["inputs"] == original["inputs"]
    assert storage.original_inputs("drawing-1") == {"main.pdf": b"%PDF-1.7 original drawing"}
    assert storage.original_inputs(revision_job_id) == storage.original_inputs("drawing-1")
    assert revision["progress"]["revision"]["finding"] == result["drawing_revision"]
    assert revision["progress"]["revision"]["source_run_id"] == "run-1"

    replay = association_service.run_association(
        "run-1",
        "attempt-2",
        repository=repo,
        storage=storage,
        job=repo.claim("run-1", "attempt-2"),
        fetch_provider=lambda owner, plant: pytest.fail("device snapshot must be reused"),
        investigator=investigate,
        revision_enqueue=queued.append,
    )
    assert replay["status"] == "waiting_inputs"
    assert replay["drawing_job_id"] == revision_job_id
    assert queued == [revision_job_id]

    assert repo.claim(revision_job_id, "revision-attempt") is not None
    revision_index = {
        "schema_version": "2.0",
        "job_id": revision_job_id,
        "version": "drawing-v2",
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish(revision_job_id, "revision-attempt", "completed", {}, index=revision_index)
    storage.snapshots[revision_job_id] = SimpleNamespace(plant_id="819", drawing_id=revision_job_id, number=new_number)

    completed = association_service.run_association(
        "run-1",
        "attempt-3",
        repository=repo,
        storage=storage,
        job=repo.claim("run-1", "attempt-3"),
        fetch_provider=lambda owner, plant: pytest.fail("device snapshot must be reused"),
        investigator=investigate,
        revision_enqueue=queued.append,
    )
    if new_number != 2:
        assert completed["status"] == "incomplete"
        assert "observed value" in completed["error"]
        assert repo.get_mapping("mapping-drawing-v2", owner="alice") is None
        return
    assert completed["status"] == "completed"
    assert completed["mapping_id"] == "mapping-drawing-v2"
    assert versions == ["drawing-v1", "drawing-v2"]
    assert provider_calls == [("alice", "819")]
    assert findings == [
        {"drawing_job_id": "drawing-1", "version": "drawing-v1"},
        {"drawing_job_id": revision_job_id, "version": "drawing-v2"},
    ]


@pytest.mark.parametrize(
    ("case", "version", "depth"),
    [
        ("no-discrepancy", "drawing-v1", None),
        ("stale-version", "drawing-v0", None),
        ("budget-exhausted", "drawing-v1", 1),
    ],
)
def test_inexact_cross_version_or_exhausted_revision_stays_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, version: str, depth: int | None
) -> None:
    repo = Repository(_settings(tmp_path))
    storage = _RevisionStorage()
    _source_drawing(repo, storage)
    run = _run_job(repo, revision_depth=depth)
    _install_contract(monkeypatch)

    def investigate(context):
        if case == "no-discrepancy":
            raise DrawingRevision(
                "inv-1", ["unit-1"], "只有文字描述",
                drawing_uids=["s1"], evidence_uids=["ev-1"], source_version="drawing-v1",
            )
        raise _finding(source_version=version)

    result = association_service.run_association(
        "run-1",
        "attempt-1",
        repository=repo,
        storage=storage,
        job=run,
        fetch_provider=lambda owner, plant: {"plant_id": plant},
        investigator=investigate,
        revision_enqueue=pytest.fail,
    )

    assert result["status"] == "incomplete"
    with repo.engine.connect() as connection:
        assert set(connection.scalars(select(Job.id))) == {"drawing-1", "run-1"}
    association = repo.get("run-1", owner="alice")
    assert association is not None and association["status"] == "incomplete"
    assert association["inputs"]["drawing_job_id"] == "drawing-1"


def test_revision_must_publish_a_new_version_before_reassociation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(_settings(tmp_path))
    storage = _RevisionStorage()
    _source_drawing(repo, storage)
    run = _run_job(repo)
    _install_contract(monkeypatch)
    provider_calls: list[tuple[str, str]] = []

    def first(context):
        raise _finding(source_version=context.drawing_version)

    created = association_service.run_association(
        "run-1",
        "attempt-1",
        repository=repo,
        storage=storage,
        job=run,
        fetch_provider=lambda owner, plant: provider_calls.append((owner, plant)) or {"plant_id": plant},
        investigator=first,
        revision_enqueue=lambda job_id: None,
    )
    revision_job_id = created["drawing_job_id"]
    assert repo.claim(revision_job_id, "revision-attempt") is not None
    same_version = {
        "schema_version": "2.0",
        "job_id": revision_job_id,
        "version": "drawing-v1",
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish(
        revision_job_id, "revision-attempt", "completed", {}, index=same_version
    )
    storage.snapshots[revision_job_id] = SimpleNamespace(plant_id="819", drawing_id=revision_job_id)

    result = association_service.run_association(
        "run-1",
        "attempt-2",
        repository=repo,
        storage=storage,
        job=repo.claim("run-1", "attempt-2"),
        fetch_provider=lambda owner, plant: pytest.fail("device snapshot must be reused"),
        investigator=lambda context: pytest.fail("same drawing version must not be republished"),
        revision_enqueue=lambda job_id: None,
    )
    assert result["status"] == "incomplete"
    assert "new drawing version" in result["error"]
    assert provider_calls == [("alice", "819")]
    assert repo.get_mapping("mapping-drawing-v1", owner="alice") is None


def test_repeated_revision_finding_after_retry_stays_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(_settings(tmp_path))
    storage = _RevisionStorage()
    _source_drawing(repo, storage)
    run = _run_job(repo)
    _install_contract(monkeypatch)
    provider_calls: list[tuple[str, str]] = []

    def investigate(context):
        error = _finding(source_version=context.drawing_version)
        if context.drawing_job_id != "drawing-1":
            error.finding["discrepancy"].update(extracted=2, observed=3)
        raise error

    created = association_service.run_association(
        "run-1",
        "attempt-1",
        repository=repo,
        storage=storage,
        job=run,
        fetch_provider=lambda owner, plant: provider_calls.append((owner, plant)) or {"plant_id": plant},
        investigator=investigate,
        revision_enqueue=lambda job_id: None,
    )
    revision_job_id = created["drawing_job_id"]
    assert repo.claim(revision_job_id, "revision-attempt") is not None
    new_version = {
        "schema_version": "2.0",
        "job_id": revision_job_id,
        "version": "drawing-v2",
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish(
        revision_job_id, "revision-attempt", "completed", {}, index=new_version
    )
    storage.snapshots[revision_job_id] = SimpleNamespace(plant_id="819", drawing_id=revision_job_id, number=2)

    result = association_service.run_association(
        "run-1",
        "attempt-2",
        repository=repo,
        storage=storage,
        job=repo.claim("run-1", "attempt-2"),
        fetch_provider=lambda owner, plant: pytest.fail("device snapshot must be reused"),
        investigator=investigate,
        revision_enqueue=lambda job_id: None,
    )
    assert result["status"] == "incomplete"
    assert "budget is exhausted" in result["error"]
    assert provider_calls == [("alice", "819")]
    assert repo.get_mapping("mapping-drawing-v2", owner="alice") is None


def test_drawing_worker_passes_revision_finding_to_formal_runtime_settings(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    finding = _finding().finding
    runtime_settings = worker._runtime_settings(settings, 10.0, revision_finding=finding)
    assert runtime_settings.revision_finding == finding


def test_revision_settings_require_reviewable_fields() -> None:
    with pytest.raises(ValidationError):
        AgentSettings(_env_file=None, otel_enabled=False, revision_finding={})


def test_revision_delivery_requires_target_view_and_new_acceptance_work(tmp_path: Path) -> None:
    finding = {
        **_finding().finding,
        "unit_uids": ["unit_1d33f0b9b5038de89fbcc1e654c67322"],
        "source_version": "drawing-v1",
    }
    gateway = SimpleNamespace(
        root=tmp_path,
        units={"P11"},
        request_delivery=AsyncMock(return_value={"accepted": "v1"}),
    )
    tool = _request_delivery_tool(gateway, revision_finding=finding)
    actions = tmp_path / "actions.jsonl"
    actions.write_text(
        "\n".join(
            json.dumps(event, ensure_ascii=False)
            for event in (
                {"role": "lead", "tool": "view_unit", "args": {"unit_id": "P11"}},
                {"role": "lead", "tool": "extract", "args": {}},
                {"role": "runtime", "tool": "run_start"},
                {"role": "runtime", "tool": "extract"},
            )
        ) + "\n",
        encoding="utf-8",
    )

    blocked = json.loads(asyncio.run(tool.ainvoke({"decision": "修订完成"})))
    assert blocked["problems"][0]["type"] == "revision_review_required"
    gateway.request_delivery.assert_not_awaited()

    with actions.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(
            {"role": "lead", "tool": "view_unit", "args": {"unit_id": "P11"}},
            ensure_ascii=False,
        ) + "\n")
        stream.write(json.dumps(
            {"role": "lead", "tool": "extract", "args": {}},
            ensure_ascii=False,
        ) + "\n")
    accepted = json.loads(asyncio.run(tool.ainvoke({"decision": "已按原图修订并复验"})))
    assert accepted == {"accepted": "v1"}
    gateway.request_delivery.assert_awaited_once_with("已按原图修订并复验")


def test_revision_delivery_does_not_accept_overlay_view(tmp_path: Path) -> None:
    finding = {
        **_finding().finding,
        "unit_uids": ["unit_1d33f0b9b5038de89fbcc1e654c67322"],
        "source_version": "drawing-v1",
    }
    gateway = SimpleNamespace(
        root=tmp_path,
        units={"P11"},
        request_delivery=AsyncMock(return_value={"accepted": "v1"}),
    )
    (tmp_path / "actions.jsonl").write_text(
        "\n".join(
            json.dumps(event, ensure_ascii=False)
            for event in (
                {"role": "runtime", "tool": "run_start"},
                {
                    "role": "lead",
                    "tool": "view_unit",
                    "args": {"unit_id": "P11", "overlay": True},
                },
                {"role": "lead", "tool": "extract", "args": {}},
            )
        ) + "\n",
        encoding="utf-8",
    )

    blocked = json.loads(
        asyncio.run(
            _request_delivery_tool(gateway, revision_finding=finding).ainvoke(
                {"decision": "修订完成"}
            )
        )
    )
    assert blocked["problems"][0]["type"] == "revision_review_required"
    gateway.request_delivery.assert_not_awaited()


@pytest.mark.parametrize(
    "finding_units,workspace_units",
    [
        (["P11"], {"P11"}),
        ([drawing_unit_uid("unit", "P12")], {"P11"}),
    ],
)
def test_revision_delivery_rejects_raw_or_unmapped_unit_uids(
    tmp_path: Path, finding_units: list[str], workspace_units: set[str]
) -> None:
    finding = {
        **_finding().finding,
        "unit_uids": finding_units,
        "source_version": "drawing-v1",
    }
    gateway = SimpleNamespace(
        root=tmp_path,
        units=workspace_units,
        request_delivery=AsyncMock(return_value={"accepted": "v1"}),
    )
    (tmp_path / "actions.jsonl").write_text(
        "\n".join(
            json.dumps(event, ensure_ascii=False)
            for event in (
                {"role": "runtime", "tool": "run_start"},
                {"role": "lead", "tool": "view_unit", "args": {"unit_id": "P11"}},
                {"role": "lead", "tool": "extract", "args": {}},
            )
        ) + "\n",
        encoding="utf-8",
    )

    blocked = json.loads(
        asyncio.run(
            _request_delivery_tool(gateway, revision_finding=finding).ainvoke(
                {"decision": "修订完成"}
            )
        )
    )
    assert blocked["problems"][0]["type"] == "revision_review_required"
    gateway.request_delivery.assert_not_awaited()


def test_revision_prompt_shows_mapped_workspace_units() -> None:
    finding = {
        **_finding().finding,
        "unit_uids": ["unit_1d33f0b9b5038de89fbcc1e654c67322"],
        "source_version": "drawing-v1",
    }

    prompt = runtime_module._revision_prompt(finding, workspace_units={"P11", "P15"})

    assert "P11" in prompt
    assert "unit_" in prompt


def test_review_checkpoint_survives_reclaim_and_is_private_and_attempt_fenced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pv_service.api import _association_view

    repo = Repository(_settings(tmp_path))
    storage = _RevisionStorage()
    _source_drawing(repo, storage)
    run = _run_job(repo)
    _install_contract(monkeypatch)
    checkpoint = {"model_calls": 3, "scope": "digest", "responses": {"request": {"basis": "private"}}}
    first = []

    def interrupted(context):
        first.append(context)
        context.save_review(checkpoint)
        raise ConnectionError("gateway interrupted")

    with pytest.raises(ConnectionError):
        association_service.run_association(
            "run-1", "attempt-1", repository=repo, storage=storage, job=run,
            fetch_provider=lambda owner, plant: {"plant_id": plant}, investigator=interrupted,
        )
    resumed = repo.claim("run-1", "attempt-2")
    assert resumed["progress"]["review_checkpoint"] == checkpoint
    view = _association_view(resumed)
    assert view["phase"] == "investigating" and "private" not in str(view)
    with pytest.raises(worker.AttemptLost):
        first[0].save_review({"model_calls": 0})

    def complete(context):
        assert context.review_checkpoint == checkpoint
        assert repo.get("run-1")["progress"]["review_checkpoint"] == checkpoint

    result = association_service.run_association(
        "run-1", "attempt-2", repository=repo, storage=storage, job=resumed, investigator=complete,
    )
    assert result["status"] == "completed"
    assert "review_checkpoint" not in repo.get("run-1")["progress"]


@pytest.mark.parametrize("changed", ["owner", "plant", "version", "finding"])
def test_revision_requires_own_published_parent_before_opening_archive(changed):
    from unittest.mock import Mock
    from pv_service.drawing_revision import load_fact_parent

    finding = dict(source_version="v1", drawing_uids=["string"])
    revision = dict(source_drawing_job_id="original", source_version="v1", finding=finding)
    job = dict(owner="alice", project="site", plant_id="1",
               progress=dict(revision=revision, revision_finding=dict(finding)))
    parent = dict(project="site", plant_id="1", status="completed", index=dict(version="v1"))
    if changed == "owner":
        parent = None
    elif changed == "plant":
        parent["plant_id"] = "2"
    elif changed == "version":
        parent["index"]["version"] = "v2"
    elif changed == "finding":
        job["progress"]["revision_finding"]["drawing_uids"] = ["other"]
    repo, storage = Mock(), Mock()
    repo.get.return_value = parent
    with pytest.raises(ValueError, match="REVISION_SOURCE_MISMATCH"):
        load_fact_parent(repo, storage, job)
    repo.get.assert_called_once_with("original", owner="alice")
    storage.published_snapshot.assert_not_called()
    storage.fact_baseline.assert_not_called()
