"""Worker, retry, ownership, and deployment regression tests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

pytest.importorskip("celery")
pytest.importorskip("redis")

from pv_service import worker


@dataclass
class Settings:
    work_root: Path
    redis_url: str = "redis://fake:6379/0"
    minio_secret_key: str = "minio-super-secret"
    vlm_api_key: str = "vlm-super-secret"
    sandbox_key: str = "sandbox-super-secret"
    langfuse_secret_key: str = "langfuse-super-secret"
    api_tokens: dict[str, str] = field(default_factory=lambda: {"alice": "token-super-secret"})


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.closed = False

    def set(self, name, value, nx=False, px=None, ex=None):
        if nx and name in self.values:
            return None
        self.values[name] = value
        if px is not None:
            self.ttls[name] = int(px)
        elif ex is not None:
            self.ttls[name] = int(ex) * 1000
        return True

    def eval(self, script, numkeys, key, *args):
        assert numkeys == 1
        if "pexpire" in script:
            token, ttl = args
            if self.values.get(key) != token:
                return 0
            self.ttls[key] = int(ttl)
            return 1
        if "del" in script:
            if self.values.get(key) != args[0]:
                return 0
            self.values.pop(key)
            return 1
        raise AssertionError("Unexpected Redis script")

    def get(self, name):
        return self.values.get(name)

    def close(self):
        self.closed = True


class FakeRepository:
    def __init__(self, job: dict | None, events: list[str] | None = None) -> None:
        self.job = deepcopy(job)
        self.events = events if events is not None else []
        self.current_attempt: str | None = None
        self.claim_attempts: list[str] = []
        self.progress_attempts: list[tuple[str, str, dict]] = []
        self.progress_calls: list[tuple[str, str, dict]] = []
        self.finish_attempts: list[tuple[str, str, dict, dict | None]] = []
        self.finish_calls: list[tuple[str, str, dict, dict | None]] = []

    def claim(self, job_id, attempt):
        if self.job is None or self.job["status"] in worker.TERMINAL_STATUSES:
            return None
        self.current_attempt = attempt
        self.claim_attempts.append(attempt)
        self.job["status"] = "running"
        return deepcopy(self.job)

    def get(self, job_id, owner=None):
        return deepcopy(self.job)

    def cancel(self, job_id, owner):
        if self.job is not None and self.job.get("owner") == owner:
            self.job["status"] = "cancelled"

    def progress(self, job_id, attempt, status, data):
        self.progress_attempts.append((attempt, status, deepcopy(data)))
        if (
            self.job is None
            or self.current_attempt != attempt
            or self.job["status"] in worker.TERMINAL_STATUSES
        ):
            return False
        self.job["status"] = status
        self.job.setdefault("progress", []).append({"status": status, "data": deepcopy(data)})
        self.progress_calls.append((attempt, status, deepcopy(data)))
        return True

    def finish(self, job_id, attempt, status, data, index=None):
        self.finish_attempts.append((attempt, status, deepcopy(data), deepcopy(index)))
        if (
            self.job is None
            or self.current_attempt != attempt
            or self.job["status"] in worker.TERMINAL_STATUSES
        ):
            return False
        self.job["status"] = status
        self.job["index"] = deepcopy(index)
        self.finish_calls.append((attempt, status, deepcopy(data), deepcopy(index)))
        self.events.append("finish")
        return True


class FakeStorage:
    def __init__(
        self,
        redis_client: FakeRedis,
        repository: FakeRepository,
        events: list[str] | None = None,
        *,
        restore_error: Exception | None = None,
        on_publish=None,
    ) -> None:
        self.redis = redis_client
        self.repository = repository
        self.events = events if events is not None else []
        self.restore_error = restore_error
        self.on_publish = on_publish
        self.restore_calls: list[tuple[str, dict, Path]] = []
        self.save_calls: list[dict] = []
        self.publish_calls: list[tuple[str, object]] = []
        self.checkpoint = object()
        self.closed = 0

    def restore(self, job_id, inputs, root):
        self.events.append("restore")
        self.restore_calls.append((job_id, deepcopy(inputs), root))
        if self.restore_error is not None:
            raise self.restore_error

    def save_work(self, job_id, root):
        self.events.append("save")
        lock_value = self.redis.values.get(worker.lock_key(job_id))
        attempt = getattr(self.repository, "current_attempt", None)
        if attempt is None:
            current = self.repository.get(job_id)
            attempt = current.get("attempt") if current else None
        self.save_calls.append({
            "job_id": job_id,
            "root": root,
            "lock_value": lock_value,
            "attempt": attempt,
        })

    def checkpointer(self):
        self.events.append("checkpointer")
        return self.checkpoint

    def publish(self, job_id, delivery):
        self.events.append("publish")
        self.publish_calls.append((job_id, delivery))
        if self.on_publish is not None:
            self.on_publish(job_id, delivery)
        return {"version": delivery.version, "objects": ["topology.json"]}

    def close(self):
        self.events.append("close")
        self.closed += 1


def make_job(job_id="job-123", *, expected=200):
    return {
        "id": job_id,
        "owner": "alice",
        "project": "station-143",
        "status": "queued",
        "inputs": {"main.pdf": "sha-main", "ref1.dxf": "sha-ref1"},
        "expected": expected,
        "progress": [],
        "index": None,
    }


def make_dependencies(settings, redis_client, repository, storage, runtime):
    return worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _: repository,
        storage_factory=lambda _: storage,
        runtime=runtime,
        redis_factory=lambda _: redis_client,
    )


def test_sources_and_fixed_root_follow_server_naming(tmp_path):
    source, references = worker._booklet_sources({
        "main.pdf": "main-hash",
        "ref10.dxf": "ref10-hash",
        "ref2.pdf": "ref2-hash",
    })
    assert source == "main.pdf"
    assert references == {"ref2": "ref2.pdf", "ref10": "ref10.dxf"}

    for invalid in (
        {},
        {"other.pdf": "hash"},
        {"main.pdf": "a", "main.dxf": "b"},
        {"main.pdf": "a", "../ref1.pdf": "b"},
        {"main.pdf": "a", "ref0.pdf": "b"},
        {"main.pdf": "a", "ref1.pdf": "b", "ref1.dxf": "c"},
    ):
        with pytest.raises(worker.PermanentJobError):
            worker._booklet_sources(invalid)

    settings = Settings(work_root=tmp_path / "work")
    first = worker._job_root(settings, "job-123")
    second = worker._job_root(settings, "job-123")
    assert first == second == (tmp_path / "work" / "job-123").resolve()
    assert first.is_absolute() and first.is_dir()

    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "work" / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(worker.PermanentJobError):
        worker._job_root(settings, "escape")


def test_successful_delivery_publishes_validated_version_under_lock(tmp_path):
    job_id = "job-success"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)
    seen = {}
    delivery = SimpleNamespace(version="version-7", status="completed", decision="station checks pass")

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        events.append("runtime")
        seen.update({
            "root": root,
            "source": source,
            "references": references,
            "settings": agent_settings,
            "expected": expected,
            "thread_id": thread_id,
            "checkpointer": checkpointer,
        })
        progress("running", {"stage": "extract", "coverage": 1.0})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    root = (tmp_path / "work" / job_id).resolve()
    assert result == {"job_id": job_id, "status": "completed", "version": "version-7"}
    assert seen == {
        "root": root,
        "source": "main.pdf",
        "references": {"ref1": "ref1.dxf"},
        "settings": settings,
        "expected": 200,
        "thread_id": job_id,
        "checkpointer": storage.checkpoint,
    }
    assert root.is_dir()
    assert repository.job["status"] == "completed"
    assert repository.job["index"] == {"version": "version-7", "objects": ["topology.json"]}
    assert len(storage.publish_calls) == 1
    assert repository.finish_calls[-1][1] == "completed"
    assert repository.finish_calls[-1][3] == repository.job["index"]
    assert repository.finish_calls[-1][2]["version"] == "version-7"

    assert storage.save_calls
    assert all(call["lock_value"] for call in storage.save_calls)
    assert all(call["attempt"] == repository.claim_attempts[-1] for call in storage.save_calls)
    assert storage.closed == 1
    assert redis_client.closed
    assert worker.lock_key(job_id) not in redis_client.values

    cached = json.loads(redis_client.values[worker.cache_key(job_id, repository.claim_attempts[-1])])
    assert cached["status"] == "validating"
    assert cached["job_id"] == job_id

    assert events.index("restore") < events.index("checkpointer") < events.index("runtime")
    assert max(index for index, item in enumerate(events) if item == "save") < events.index("publish")
    assert events.index("publish") < events.index("finish") < events.index("close")


def test_incomplete_review_saves_work_without_publishing(tmp_path):
    job_id = "job-incomplete"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)
    problems = [{"type": "missing_page", "page": 14}]

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        progress("correcting", {"gaps": len(problems)})
        return SimpleNamespace(problems=problems, delivery=None)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "incomplete", "problem_count": 1}
    assert repository.job["status"] == "incomplete"
    assert repository.job["index"] is None
    assert not storage.publish_calls
    assert repository.finish_calls[-1][1] == "incomplete"
    assert repository.finish_calls[-1][2] == {"problems": problems}
    assert repository.finish_calls[-1][3] is None
    assert storage.save_calls
    assert storage.closed == 1


def test_progress_saves_on_meaningful_data_not_repeated_empty_updates(tmp_path):
    job_id = "job-progress-throttle"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[int] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        for _ in range(3):
            progress("running", {})
        observed.append(len(storage.save_calls))
        progress("running", {"coverage": 1.0})
        observed.append(len(storage.save_calls))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert observed == [0, 1]
    assert len(storage.save_calls) == 2


def test_progress_forces_workspace_save_for_workspace_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("PV_WORK_SAVE_INTERVAL_SECONDS", "3600")
    job_id = "job-revision-save"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[int] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        progress("running", {"workspace_revision": 1})
        observed.append(len(storage.save_calls))
        progress("running", {"workspace_revision": 1})
        observed.append(len(storage.save_calls))
        progress("running", {"workspace_revision": 2})
        observed.append(len(storage.save_calls))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert observed == [1, 2, 3]
    revisions = [
        data["workspace_revision"]
        for _, _, data in repository.progress_calls
        if "workspace_revision" in data
    ]
    assert revisions == [1, 1, 2]


def test_settings_failure_is_sanitized_before_celery_logging():
    class ValidationError(Exception):
        def errors(self):
            return [{"loc": ("api_tokens",), "type": "json_invalid", "input": "secret-token"}]

    def invalid_settings():
        raise ValidationError("api_tokens=secret-token")

    dependencies = worker.WorkerDependencies(
        settings_factory=invalid_settings,
        repository_factory=lambda _: pytest.fail("repository must not be created"),
        storage_factory=lambda _: pytest.fail("storage must not be created"),
        runtime=lambda *args: pytest.fail("runtime must not run"),
        redis_factory=lambda _: pytest.fail("redis must not be created"),
    )

    with pytest.raises(worker.JobExecutionError) as caught:
        worker.execute_job("job-settings", dependencies=dependencies)
    assert "api_tokens: json_invalid" in str(caught.value)
    assert "secret-token" not in str(caught.value)


def test_lost_lock_stops_before_progress_save_or_publish(tmp_path):
    job_id = "job-lock-lost"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        redis_client.values[worker.lock_key(job_id)] = "another-worker"
        progress("running", {"late": True})
        raise AssertionError("progress callback should stop after lock loss")

    with pytest.raises(worker.RetryableJobError, match="lock was lost"):
        worker.execute_job(
            job_id,
            can_retry=True,
            dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
        )

    assert repository.progress_calls[-1][1:] == ("running", {})
    assert not storage.save_calls
    assert not storage.publish_calls
    assert not repository.finish_calls
    assert redis_client.values[worker.lock_key(job_id)] == "another-worker"
    assert storage.closed == 1
    assert redis_client.closed


def test_cancel_during_run_is_not_overwritten_or_published(tmp_path):
    job_id = "job-cancel"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        repository.cancel(job_id, "alice")
        progress("running", {"late": True})
        raise AssertionError("progress callback should stop after cancellation")

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "cancelled"}
    assert repository.job["status"] == "cancelled"
    assert repository.job["index"] is None
    assert not storage.save_calls
    assert not storage.publish_calls
    assert not repository.finish_calls


def test_superseded_attempt_cannot_save_progress_or_finish(tmp_path):
    job_id = "job-stale-attempt"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        repository.current_attempt = "new-attempt"
        progress("running", {"from": "old-attempt"})
        raise AssertionError("stale attempt should stop")

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "running"}
    assert repository.progress_attempts[-1][1:] == ("running", {"from": "old-attempt"})
    assert repository.claim_attempts[-1] != repository.current_attempt
    assert not storage.save_calls
    assert not storage.publish_calls
    assert not repository.finish_attempts


def test_cancel_after_storage_write_blocks_mysql_index(tmp_path):
    job_id = "job-publish-race"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(
        redis_client,
        repository,
        events,
        on_publish=lambda _job_id, _delivery: repository.cancel(job_id, "alice"),
    )
    delivery = SimpleNamespace(version="version-race", status="completed", decision="ok")

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "cancelled"}
    assert len(storage.publish_calls) == 1
    assert repository.finish_attempts
    assert not repository.finish_calls
    assert repository.job["status"] == "cancelled"
    assert repository.job["index"] is None


def test_transient_failure_is_sanitized_and_resumes_on_fixed_root(tmp_path):
    job_id = "job-retry"
    settings = Settings(work_root=tmp_path / "work")
    repository = FakeRepository(make_job(job_id))
    first_redis = FakeRedis()
    first_events: list[str] = []
    first_storage = FakeStorage(first_redis, repository, first_events)
    first_root = None

    async def fail_runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        nonlocal first_root
        first_root = root
        progress("running", {"checkpoint": "saved"})
        raise RuntimeError(
            "upstream redis://worker:minio-super-secret@cache failed "
            "token=token-super-secret sandbox=sandbox-super-secret "
            "langfuse=langfuse-super-secret"
        )

    with pytest.raises(worker.RetryableJobError) as caught:
        worker.execute_job(
            job_id,
            can_retry=True,
            dependencies=make_dependencies(
                settings, first_redis, repository, first_storage, fail_runtime
            ),
        )

    message = str(caught.value)
    assert "minio-super-secret" not in message
    assert "token-super-secret" not in message
    assert "sandbox-super-secret" not in message
    assert "langfuse-super-secret" not in message
    assert "redis://***@cache" in message
    assert "token=***" in message
    assert repository.finish_attempts == []
    assert first_storage.save_calls
    assert worker.lock_key(job_id) not in first_redis.values
    assert first_redis.closed

    second_redis = FakeRedis()
    second_events: list[str] = []
    second_storage = FakeStorage(second_redis, repository, second_events)
    delivery = SimpleNamespace(version="version-resumed", status="completed", decision="resume")
    second_root = None

    async def resume_runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        nonlocal second_root
        second_root = root
        progress("running", {"resumed": True})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(
            settings, second_redis, repository, second_storage, resume_runtime
        ),
    )

    assert result["status"] == "completed"
    assert first_root == second_root == (tmp_path / "work" / job_id).resolve()
    assert len(repository.claim_attempts) == 2
    assert repository.claim_attempts[0] != repository.claim_attempts[1]
    assert repository.job["status"] == "completed"


def test_final_attempt_records_sanitized_failure(tmp_path):
    job_id = "job-final-failure"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        raise RuntimeError("password=minio-super-secret")

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "failed"
    assert "minio-super-secret" not in result["error"]
    assert "password=***" in result["error"]
    assert repository.job["status"] == "failed"
    assert repository.finish_calls[-1][1] == "failed"
    assert not storage.publish_calls


def test_final_storage_factory_failure_marks_claimed_job_failed(tmp_path):
    job_id = "job-storage-init-final"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))

    def fail_storage(_settings):
        raise RuntimeError("storage password=minio-super-secret unavailable")

    dependencies = worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _: repository,
        storage_factory=fail_storage,
        runtime=lambda *args: pytest.fail("runtime must not run"),
        redis_factory=lambda _: redis_client,
    )

    result = worker.execute_job(job_id, can_retry=False, dependencies=dependencies)

    assert result["status"] == "failed"
    assert "minio-super-secret" not in result["error"]
    assert "password=***" in result["error"]
    assert repository.job["status"] == "failed"
    assert repository.finish_calls[-1][0] == repository.claim_attempts[-1]
    assert repository.finish_calls[-1][1:] == ("failed", {"error": result["error"]}, None)
    assert worker.lock_key(job_id) not in redis_client.values
    assert redis_client.closed


def test_final_lease_loss_marks_failed_only_when_attempt_still_current(tmp_path):
    job_id = "job-final-lease-loss"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        redis_client.values[worker.lock_key(job_id)] = "replacement-lock"
        raise worker.LeaseLost("The job lock was lost")

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "failed"
    assert "lock was lost" in result["error"]
    assert repository.job["status"] == "failed"
    assert repository.finish_calls[-1][0] == repository.claim_attempts[-1]
    assert repository.finish_calls[-1][1] == "failed"
    assert redis_client.values[worker.lock_key(job_id)] == "replacement-lock"


@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [("cancelled", "cancelled"), ("superseded", "running")],
)
def test_final_lease_loss_respects_cancelled_or_superseded_attempt(
    tmp_path, outcome, expected_status
):
    job_id = f"job-final-lease-{outcome}"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        redis_client.values[worker.lock_key(job_id)] = "replacement-lock"
        if outcome == "cancelled":
            repository.cancel(job_id, "alice")
        else:
            repository.current_attempt = "newer-attempt"
        raise worker.LeaseLost("The job lock was lost")

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": expected_status}
    assert repository.job["status"] == expected_status
    assert not repository.finish_calls
    if outcome == "cancelled":
        assert not repository.finish_attempts
    else:
        assert repository.finish_attempts[-1][0] == repository.claim_attempts[-1]


def test_execute_job_with_real_repository_attempt_guards(tmp_path):
    pytest.importorskip("sqlalchemy")
    from pv_service.database import Repository

    job_id = "job-real-repository"
    settings = Settings(work_root=tmp_path / "work")
    repository = Repository(SimpleNamespace(database_url=f"sqlite:///{tmp_path / 'jobs.db'}"))
    repository.create(
        "alice",
        "station-143",
        job_id,
        {"main.pdf": "a" * 64, "ref1.dxf": "b" * 64},
        2,
    )
    redis_client = FakeRedis()
    storage = FakeStorage(redis_client, repository)
    delivery = SimpleNamespace(version="version-real", status="completed", decision="ok")

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        progress("running", {"coverage": "complete"})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    stored = repository.get(job_id, owner="alice")
    assert stored is not None
    assert result["status"] == "completed"
    assert stored["status"] == "completed"
    assert stored["index"] == {"version": "version-real", "objects": ["topology.json"]}
    assert stored["attempt"] == storage.save_calls[0]["attempt"]
    assert storage.save_calls[-1]["lock_value"]


def test_corrupt_input_fails_without_retry(tmp_path):
    job_id = "job-corrupt"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository, restore_error=ValueError("input hash mismatch"))
    called = False

    async def runtime(*args):
        nonlocal called
        called = True
        raise AssertionError("runtime must not start for corrupt inputs")

    result = worker.execute_job(
        job_id,
        can_retry=True,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert not called
    assert result["status"] == "failed"
    assert repository.finish_calls[-1][1] == "failed"


def test_lease_compare_delete_never_removes_new_owner():
    client = FakeRedis()
    lease = worker.RedisJobLease(client, "job-lock", token="old-owner", ttl_seconds=60)
    second = worker.RedisJobLease(client, "job-lock", token="second", ttl_seconds=60)
    assert lease.acquire()
    assert not second.acquire()
    lease.ensure_owned()
    client.values[worker.lock_key("job-lock")] = "new-owner"
    with pytest.raises(worker.LeaseLost):
        lease.ensure_owned()
    lease.release()
    assert client.values[worker.lock_key("job-lock")] == "new-owner"


def test_celery_task_retries_with_sanitized_error(monkeypatch):
    task = worker.extract_booklet
    assert task.name == worker.TASK_NAME
    monkeypatch.setenv("PV_JOB_MAX_RETRIES", "2")
    monkeypatch.setenv("PV_JOB_RETRY_BASE_SECONDS", "1")
    seen = {}

    def fail_execute(job_id, *, can_retry):
        seen["can_retry"] = can_retry
        raise worker.RetryableJobError(worker.JobExecutionError("upstream unavailable"))

    def fake_retry(*, exc, countdown, max_retries):
        seen["retry"] = (str(exc), countdown, max_retries)
        return {"scheduled": True}

    monkeypatch.setattr(worker, "execute_job", fail_execute)
    monkeypatch.setattr(task, "retry", fake_retry)
    task.push_request(retries=1)
    try:
        result = task.run("job-retry")
    finally:
        task.pop_request()

    assert result == {"scheduled": True}
    assert seen == {
        "can_retry": True,
        "retry": ("upstream unavailable", 2, 2),
    }

    task.push_request(retries=2)
    try:
        with pytest.raises(worker.JobExecutionError, match="upstream unavailable"):
            task.run("job-retry")
    finally:
        task.pop_request()


def test_compose_declares_services_and_never_packages_env():
    root = Path(__file__).resolve().parents[1]
    compose = (root / "compose.yaml").read_text(encoding="utf-8")
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8").splitlines()

    for service in ("mysql", "redis", "mongodb", "minio", "api", "worker"):
        assert re.search(rf"^  {service}:\s*$", compose, re.MULTILINE), service
    assert re.search(r"^  opensandbox:\s*$", compose, re.MULTILINE) is None
    assert "PV_SANDBOX_DOMAIN" in compose
    assert "COPY ." not in dockerfile
    assert 'PYTHONPATH="/app"' in dockerfile
    assert ".env" in dockerignore
    assert ".env.*" in dockerignore

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI is unavailable")
    probe = subprocess.run(
        [docker, "compose", "version"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("Docker Compose plugin is unavailable")
    checked = subprocess.run(
        [docker, "compose", "-f", "compose.yaml", "config", "--quiet"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr


@pytest.mark.skipif(not os.environ.get("PV_TEST_REDIS_URL"), reason="real Redis URL not configured")
def test_real_redis_lease_and_cache_keys():
    from redis import Redis

    client = Redis.from_url(os.environ["PV_TEST_REDIS_URL"], decode_responses=True)
    job_id = f"pytest-{os.getpid()}"
    attempt = "real-attempt"
    lease = worker.RedisJobLease(client, job_id, ttl_seconds=5)
    competitor = worker.RedisJobLease(client, job_id, ttl_seconds=5)
    try:
        assert lease.acquire()
        assert not competitor.acquire()
        lease.ensure_owned()
        worker._cache_progress(client, job_id, attempt, "running", {"regions": 3})
        cached = json.loads(client.get(worker.cache_key(job_id, attempt)))
        assert cached["status"] == "running"
        assert cached["data"] == {"regions": 3}
        assert client.ttl(worker.cache_key(job_id, attempt)) > 0
        client.set(worker.lock_key(job_id), "replacement", ex=30)
        with pytest.raises(worker.LeaseLost):
            lease.ensure_owned()
        lease.release()
        assert client.get(worker.lock_key(job_id)) == "replacement"
    finally:
        client.delete(worker.lock_key(job_id))
        client.delete(worker.cache_key(job_id, attempt))
        client.close()
