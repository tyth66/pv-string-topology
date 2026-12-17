"""Service publication freezes the chosen candidate only after delivery is confirmed."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

pytest.importorskip("celery")
pytest.importorskip("redis")

from pv_service import worker
from pv_topology import tools
from pv_topology.tools import candidate_versions as versions
from pv_topology.workspace.io import read_json
from test_minimal_pipeline import wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "synthetic visible string"}


@dataclass
class Settings:
    work_root: Path
    redis_url: str = "redis://fake:6379/0"


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.closed = False

    def set(self, name, value, nx=False, px=None, ex=None):
        if nx and name in self.values:
            return None
        self.values[name] = value
        return True

    def eval(self, script, numkeys, key, *args):
        assert numkeys == 1
        if "pexpire" in script:
            return int(self.values.get(key) == args[0])
        if "del" in script:
            if self.values.get(key) != args[0]:
                return 0
            self.values.pop(key, None)
            return 1
        raise AssertionError("Unexpected Redis script")

    def get(self, name):
        return self.values.get(name)

    def close(self):
        self.closed = True


class FakeRepository:
    def __init__(self, job: dict, events: list[str]) -> None:
        self.job = deepcopy(job)
        self.events = events
        self.current_attempt: str | None = None

    def claim(self, job_id, attempt):
        if self.job["status"] in worker.TERMINAL_STATUSES:
            return None
        self.current_attempt = attempt
        self.job["status"] = "running"
        self.job["attempt"] = attempt
        return deepcopy(self.job)

    def get(self, job_id, owner=None):
        return deepcopy(self.job)

    def cancel(self, job_id, owner):
        if self.job.get("owner") == owner:
            self.job["status"] = "cancelled"
            self.job["attempt"] = None

    def progress(self, job_id, attempt, status, data):
        if self.current_attempt != attempt or self.job["status"] in worker.TERMINAL_STATUSES:
            return False
        self.job["status"] = status
        self.job["progress"] = deepcopy(data)
        return True

    def finish(self, job_id, attempt, status, data, index=None):
        if self.current_attempt != attempt or self.job["status"] in worker.TERMINAL_STATUSES:
            return False
        self.job["status"] = status
        self.job["progress"] = deepcopy(data)
        self.job["index"] = deepcopy(index)
        self.events.append("finish")
        return True


class WorkspaceStorage:
    def __init__(self, redis_client, repository, events, *, on_publish=None, publish_error=None):
        self.redis = redis_client
        self.repository = repository
        self.events = events
        self.on_publish = on_publish
        self.publish_error = publish_error
        self.snapshots: dict[str, dict] = {}
        self.publish_calls: list[tuple[str, object]] = []
        self.closed = 0

    @staticmethod
    def _snapshot(root: Path) -> dict:
        directories: list[str] = []
        files: dict[str, bytes] = {}
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            parts = relative.parts
            if ".artifacts" in parts:
                continue
            if (len(parts) >= 3 and parts[-3] == "regions"
                    and parts[-1].startswith("prepared-cache-")
                    and parts[-1].endswith(".json")):
                continue
            if path.is_dir():
                directories.append(relative.as_posix())
            else:
                files[relative.as_posix()] = path.read_bytes()
        return {"directories": directories, "files": files}

    def restore(self, job_id, inputs, root):
        self.events.append("restore")
        snapshot = self.snapshots.get(job_id)
        if snapshot is None:
            root.mkdir(parents=True, exist_ok=True)
            return
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        for relative in snapshot["directories"]:
            (root / relative).mkdir(parents=True, exist_ok=True)
        for relative, data in snapshot["files"].items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def save_work(self, job_id, root, *, preview_task_id=None, preview_revision=None):
        frozen = any((root / "runs").glob("*/candidates/frozen.json"))
        self.events.append("save:frozen" if frozen else "save:unfrozen")
        self.snapshots[job_id] = self._snapshot(root)
        return None

    def checkpointer(self):
        return object()

    def publish(self, job_id, delivery):
        self.events.append("publish")
        self.publish_calls.append((job_id, delivery))
        if self.on_publish is not None:
            self.on_publish(job_id, delivery)
        if self.publish_error is not None:
            raise self.publish_error
        return {"version": delivery.version, "objects": ["topology.json"]}

    def close(self):
        self.events.append("close")
        self.closed += 1


def _job(job_id: str) -> dict:
    return {
        "id": job_id,
        "owner": "alice",
        "status": "queued",
        "inputs": {"main.pdf": "sha-main"},
        "expected": 1,
        "progress": {},
        "index": None,
    }


def _dependencies(settings, redis_client, repository, storage, runtime):
    return worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _: repository,
        storage_factory=lambda _: storage,
        runtime=runtime,
        redis_factory=lambda _: redis_client,
    )


def _electrical_correction(route_id: str, reference: dict, mppt: str, terminal: str) -> dict:
    return {
        "type": "electrical",
        "region_id": "P1-R1",
        "route_id": route_id,
        "inverter_id": "INV-A",
        "mppt": mppt,
        "terminal": terminal,
        "basis": "synthetic device labels",
        "source_ref": reference,
    }


def _prepare_candidates(root: Path) -> dict:
    wiring_pdf(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    reference = meta["source_ref"]
    tools.classify_units(store, task, {"P1": dict(WIRING)})
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidates = {}
    for index, name in enumerate(("a", "b"), 1):
        candidate_config = {
            **config,
            "corrections": [_electrical_correction(route_id, reference, f"MPPT{index}", f"PV{index}")],
        }
        candidate_id = tools.merge_regions(store, task, {"P1-R1": trial}, candidate_config)["candidate_id"]
        tools.match_candidate(store, task, candidate_id)
        tools.compile_candidate(store, task, candidate_id)
        assert tools.validate_candidate(store, task, candidate_id)["status"] == "completed"
        candidates[name] = candidate_id

    selection = versions.select_candidate(
        store,
        task,
        candidates["a"],
        rationale="A matches the clearer original MPPT labels",
        evidence_refs=[reference],
    )
    directory = store.task_directory(task)

    def cache_files(candidate_id):
        inputs = read_json(directory / "candidates" / candidate_id / "inputs.json")
        return {
            f"{entry['name']}.{entry['cache_key'][:40]}.json"
            for stage in inputs["cache"].values()
            for entry in stage["entries"]
        }

    winning_cache = cache_files(candidates["a"])
    eliminated_cache = cache_files(candidates["b"]) - winning_cache
    (root / "booklet.json").write_text(json.dumps({"task_id": task}), encoding="utf-8")
    (root / "selection.json").write_text(
        json.dumps({"tool": "commit_candidate", "candidate": candidates["a"]}),
        encoding="utf-8",
    )
    delivery = SimpleNamespace(
        version="version-frozen",
        status="completed",
        decision="candidate A confirmed from original image",
        provenance={
            "tool": "commit_candidate",
            "candidate": candidates["a"],
            "candidate_selection": selection,
        },
    )
    return {
        "task": task,
        "candidates": candidates,
        "trial": trial,
        "delivery": delivery,
        "winning_cache": winning_cache,
        "eliminated_cache": eliminated_cache,
    }


def _runtime(holder: dict):
    async def run(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        holder.update(_prepare_candidates(root))
        return SimpleNamespace(problems=[], delivery=holder["delivery"])

    return run


def test_service_default_runtime_defers_freeze_until_publish(monkeypatch):
    import pv_agent.runtime as runtime_module

    calls = []

    def fake_run_booklet(*args, **kwargs):
        calls.append((args, kwargs))
        return "review"

    monkeypatch.setattr(runtime_module, "run_booklet", fake_run_booklet)
    assert worker._load_runtime("root", "main.pdf") == "review"
    assert calls == [(("root", "main.pdf"), {"freeze_after_delivery": False})]


def test_publish_freezes_after_confirmation_and_restore_uses_frozen_workspace(tmp_path):
    job_id = "job-freeze"
    job = _job(job_id)
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(job, events)
    storage = WorkspaceStorage(redis_client, repository, events)
    holder: dict = {}

    result = worker.execute_job(
        job_id,
        dependencies=_dependencies(settings, redis_client, repository, storage, _runtime(holder)),
    )

    root = (tmp_path / "work" / job_id).resolve()
    directory = root / "runs" / holder["task"]
    assert result == {"job_id": job_id, "status": "completed", "version": "version-frozen"}
    assert repository.job["status"] == "completed"
    assert repository.job["index"] == {"version": "version-frozen", "objects": ["topology.json"]}
    assert events.index("save:unfrozen") < events.index("publish") < events.index("finish")
    assert events.index("finish") < events.index("save:frozen")

    assert (directory / "candidates" / holder["candidates"]["a"]).is_dir()
    assert not (directory / "candidates" / holder["candidates"]["b"]).exists()
    assert (directory / "trials" / holder["trial"]).is_dir()
    assert read_json(directory / "candidates" / "frozen.json")["cleanup_complete"] is True
    remaining = {path.name for path in (directory / ".artifacts").glob("*.json")}
    assert holder["winning_cache"] <= remaining
    assert holder["eliminated_cache"].isdisjoint(remaining)

    shutil.rmtree(root)
    storage.restore(job_id, job["inputs"], root)
    assert (directory / "candidates" / holder["candidates"]["a"]).is_dir()
    assert not (directory / "candidates" / holder["candidates"]["b"]).exists()
    assert (directory / "trials" / holder["trial"]).is_dir()
    assert read_json(directory / "candidates" / "frozen.json")["cleanup_complete"] is True
    assert (directory / "result" / "result.json").is_file()


def test_publish_failure_does_not_freeze_candidates(tmp_path):
    job_id = "job-freeze-publish-failure"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(_job(job_id), events)
    storage = WorkspaceStorage(
        redis_client, repository, events, publish_error=RuntimeError("storage write failed")
    )
    holder: dict = {}

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=_dependencies(settings, redis_client, repository, storage, _runtime(holder)),
    )

    directory = (tmp_path / "work" / job_id).resolve() / "runs" / holder["task"]
    assert result["status"] == "failed"
    assert repository.job["status"] == "failed"
    assert repository.job["index"] is None
    assert (directory / "candidates" / holder["candidates"]["b"]).is_dir()
    assert not (directory / "candidates" / "frozen.json").exists()
    assert "save:frozen" not in events


def test_unconfirmed_finish_does_not_freeze_candidates(tmp_path):
    job_id = "job-freeze-finish-rejected"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(_job(job_id), events)
    storage = WorkspaceStorage(
        redis_client,
        repository,
        events,
        on_publish=lambda _job_id, _delivery: repository.cancel(job_id, "alice"),
    )
    holder: dict = {}

    result = worker.execute_job(
        job_id,
        dependencies=_dependencies(settings, redis_client, repository, storage, _runtime(holder)),
    )

    directory = (tmp_path / "work" / job_id).resolve() / "runs" / holder["task"]
    assert result == {"job_id": job_id, "status": "cancelled"}
    assert repository.job["index"] is None
    assert (directory / "candidates" / holder["candidates"]["b"]).is_dir()
    assert not (directory / "candidates" / "frozen.json").exists()
    assert "save:frozen" not in events


def test_cleanup_failure_does_not_overturn_published_job(tmp_path, monkeypatch):
    job_id = "job-freeze-cleanup-failure"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(_job(job_id), events)
    storage = WorkspaceStorage(redis_client, repository, events)
    holder: dict = {}

    def fail_cleanup(path):
        raise OSError("interrupted cleanup")

    with monkeypatch.context() as context:
        context.setattr(versions, "rmtree", fail_cleanup)
        result = worker.execute_job(
            job_id,
            dependencies=_dependencies(settings, redis_client, repository, storage, _runtime(holder)),
        )

    root = (tmp_path / "work" / job_id).resolve()
    directory = root / "runs" / holder["task"]
    assert result == {"job_id": job_id, "status": "completed", "version": "version-frozen"}
    assert repository.job["status"] == "completed"
    assert repository.job["index"] == {"version": "version-frozen", "objects": ["topology.json"]}
    assert read_json(directory / "candidates" / "frozen.json")["cleanup_complete"] is False
    assert (directory / "candidates" / holder["candidates"]["b"]).is_dir()
    assert events.index("finish") < events.index("save:frozen")

    shutil.rmtree(root)
    storage.restore(job_id, repository.job["inputs"], root)
    assert read_json(directory / "candidates" / "frozen.json")["cleanup_complete"] is False
    assert (directory / "candidates" / holder["candidates"]["b"]).is_dir()

    store = tools.TaskStore(root)
    retried = versions.freeze_candidate_selection(
        store, holder["task"], holder["candidates"]["a"])
    assert retried["cleanup_complete"] is True
    assert (directory / "candidates" / holder["candidates"]["a"]).is_dir()
    assert not (directory / "candidates" / holder["candidates"]["b"]).exists()
