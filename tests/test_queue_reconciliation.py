"""Requeue persisted runs whose broker message may have been lost."""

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
