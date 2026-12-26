"""Requeue persisted runs whose broker message may have been lost."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import update

pytest.importorskip("sqlalchemy")
pytest.importorskip("celery")
pytest.importorskip("redis")
pytest.importorskip("pydantic_settings")

from pv_service import worker
from pv_service.database import Job, Repository
from pv_service.settings import ServiceSettings


def _settings(tmp_path: Path) -> ServiceSettings:
    return ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'queue.db'}",
        redis_url="redis://localhost:6379/0",
        mongodb_uri="mongodb://localhost:27017",
        minio_endpoint="localhost:9000",
        minio_access_key="test-access",
        minio_secret_key=SecretStr("test-secret"),
        minio_secure=False,
        minio_bucket="pv-results",
        work_root=tmp_path / "work",
        api_tokens={"alice": "token"},
    )


def _age_jobs(repository: Repository, job_ids: list[str], *, status: str | None = None) -> None:
    values = {"updated_at": datetime.now(timezone.utc) - timedelta(seconds=300)}
    if status is not None:
        values["status"] = status
    with repository.engine.begin() as connection:
        connection.execute(update(Job).where(Job.id.in_(job_ids)).values(**values))


def test_reconcile_requeues_stale_queued_and_waiting_jobs(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    repository = Repository(settings)
    for run_id, drawing_id in (("association-stale", "drawing-stale"),
                               ("association-waiting", "drawing-waiting")):
        repository.create_association_run(
            "alice", "project", run_id,
            {"kind": "association", "plant_id": "1", "drawing_job_id": drawing_id},
            drawing_job={"id": drawing_id, "project": "project",
                         "inputs": {"main.pdf": "sha"}, "expected": None},
        )
    _age_jobs(repository, ["drawing-stale", "association-stale"])
    _age_jobs(repository, ["association-waiting"], status="waiting_inputs")
    repository.create("alice", "project", "drawing-fresh", {"main.pdf": "sha"}, None)
    calls = []
    monkeypatch.setattr(worker.extract_booklet, "apply_async",
                        lambda **kwargs: calls.append(("drawing", kwargs["args"][0])))
    monkeypatch.setattr(worker.associate_plant, "apply_async",
                        lambda **kwargs: calls.append(("association", kwargs["args"][0])))
    dependencies = worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _settings: repository,
        storage_factory=lambda _settings: None,
        runtime=None,
        redis_factory=lambda _url: None,
    )
    report = worker.reconcile_queued_jobs(dependencies=dependencies, stale_seconds=60)
    assert report["scanned"] == 3
    assert report["failed"] == []
    assert set(calls) == {
        ("drawing", "drawing-stale"),
        ("association", "association-stale"),
        ("association", "association-waiting"),
    }
    assert set(report["dispatched"]) == {"drawing-stale", "association-stale", "association-waiting"}
    assert repository.get("association-waiting")["status"] == "waiting_inputs"
    assert worker.reconcile_queued_jobs(dependencies=dependencies, stale_seconds=60)["scanned"] == 0


def test_beat_schedule_registers_queue_reconciliation():
    scheduled = {entry["task"] for entry in worker.celery_app.conf.beat_schedule.values()}
    assert "pv_service.worker.reconcile_queued_jobs" in scheduled
    assert "pv_service.worker.cleanup_pending_jobs" in scheduled


@pytest.mark.parametrize("terminal", ["completed", "completed_with_unresolved", "incomplete", "failed", "cancelled"])
def test_terminal_drawing_wakes_only_its_waiting_association(tmp_path, monkeypatch, terminal):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    for key in ("first", "other"):
        repo.create_association_run(
            "alice", "project", key, {"kind": "association", "plant_id": "1", "drawing_job_id": f"d-{key}"},
            drawing_job={"id": f"d-{key}", "project": "project", "inputs": {"main.pdf": "sha"}, "expected": None},
        )
    _age_jobs(repo, ["first", "other"], status="waiting_inputs")
    deps = replace(worker.DEFAULT_DEPENDENCIES, settings_factory=lambda: settings, repository_factory=lambda _: repo)
    monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", deps)
    monkeypatch.setattr(worker, "_execute_task", lambda task, key: {"status": terminal})
    calls = []
    monkeypatch.setattr(worker.associate_plant, "delay", calls.append)
    assert worker.extract_booklet.run("d-first") == {"status": terminal}
    assert calls == ["first"]
    _age_jobs(repo, ["first"], status="completed")
    worker.extract_booklet.run("d-first")
    assert calls == ["first"]


def test_waiting_run_preserves_delayed_recovery_and_explicit_interval(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    repo.create_association_run(
        "alice", "project", "run", {"kind": "association", "plant_id": "1", "drawing_job_id": "draw"},
        drawing_job={"id": "draw", "project": "project", "inputs": {"main.pdf": "sha"}, "expected": None},
    )
    deps = replace(worker.DEFAULT_DEPENDENCIES, settings_factory=lambda: settings, repository_factory=lambda _: repo)
    monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", deps)
    monkeypatch.delenv("PV_ASSOCIATION_POLL_SECONDS", raising=False)
    claimed = []
    def execute(task, key):
        claimed.append(key)
        return {"status": "waiting_inputs", "drawing_job_id": "draw"}

    monkeypatch.setattr(worker, "_execute_task", execute)
    calls = []
    monkeypatch.setattr(worker.associate_plant, "apply_async", lambda **kw: calls.append(kw))
    worker.associate_plant.run("run")
    monkeypatch.setenv("PV_ASSOCIATION_POLL_SECONDS", "5")
    worker.associate_plant.run("run", "draw")
    worker.associate_plant.run("run", "obsolete")
    assert claimed == ["run"]
    assert calls == [dict(args=["run", "draw"], countdown=60), dict(args=["run", "draw"], countdown=5)]

    _age_jobs(repo, ["draw"], status="completed")
    worker.associate_plant.run("run")
    assert calls[-1] == dict(args=["run", "draw"], countdown=0)
    worker.associate_plant.run("run", "draw")
    assert claimed == ["run"] * 3
    _age_jobs(repo, ["run"], status="completed")
    assert worker.associate_plant.run("run", "draw")["status"] == "completed"
    assert claimed == ["run"] * 3


def test_wake_failure_preserves_published_drawing(monkeypatch, caplog):
    def disconnected(*args):
        raise ConnectionError("broker offline")

    deps = replace(worker.DEFAULT_DEPENDENCIES, settings_factory=disconnected)
    monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", deps)
    monkeypatch.setattr(worker, "_execute_task", lambda task, key: {"status": "completed"})
    assert worker.extract_booklet.run("draw") == {"status": "completed"}
    assert "Association wake-up failed" in caplog.text
