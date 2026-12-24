"""Worker, retry, ownership, and deployment regression tests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

pytest.importorskip("celery")
pytest.importorskip("redis")

from pv_service import worker
from pv_service.settings import ServiceSettings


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

    def pttl(self, name):
        return self.ttls.get(name, -2)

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
    def recovery_point(self, job_id):
        return None

    def commit_recovery(self, job_id, attempt, previous, digest, *, publication=None):
        if publication is not None:
            self.job["progress"]["publication"] = publication
        return True

    def cleanup_complete(self, job_id, version):
        self.job["progress"].pop("cleanup_pending")

    def __init__(self, job: dict | None, events: list[str] | None = None) -> None:
        self.job = deepcopy(job)
        self.events = events if events is not None else []
        self.current_attempt: str | None = None
        self.claim_attempts: list[str] = []
        self.progress_attempts: list[tuple[str, str, dict]] = []
        self.progress_calls: list[tuple[str, str, dict]] = []
        self.finish_attempts: list[tuple[str, str, dict, dict | None]] = []
        self.finish_calls: list[tuple[str, str, dict, dict | None]] = []
        self.deferred_cleanups: list[str] = []

    def claim(self, job_id, attempt):
        if self.job is None or self.job["status"] in worker.TERMINAL_STATUSES:
            return None
        self.current_attempt = attempt
        self.claim_attempts.append(attempt)
        self.job["status"] = "running"
        self.job["attempt"] = attempt
        return deepcopy(self.job)

    def get(self, job_id, owner=None):
        return deepcopy(self.job)

    def cancel(self, job_id, owner):
        changed, _was_claimed = self.cancel_with_claim_state(job_id, owner)
        return changed

    def cancel_with_claim_state(self, job_id, owner):
        if self.job is None or self.job.get("owner") != owner: return False, False
        if self.job["status"] in worker.TERMINAL_STATUSES: return False, self.job.get("attempt") is not None
        was_claimed = self.job.get("attempt") is not None
        self.job["status"] = "cancelled"
        if was_claimed:
            self.job["progress"] = {**self.job.get("progress", {}), "cleanup_pending": True}
        self.job["attempt"] = None
        return True, was_claimed

    def abort_enqueue(self, job_id, owner, reason="enqueue_failed"):
        if self.job is None or self.job.get("owner") != owner: return False
        if self.job["status"] != "queued" or self.job.get("attempt") is not None: return False
        self.job["status"] = "failed"
        self.job["progress"] = {"error": reason, "cleanup_pending": True}
        return True

    def abort_unclaimed(self, job_id, reason="worker_claim_failed"):
        if self.job is None or self.job["status"] != "queued" or self.job.get("attempt") is not None:
            return False
        self.job["status"] = "failed"
        self.job["progress"] = {"error": reason, "cleanup_pending": True}
        return True

    def pending_cleanups(self, limit=20):
        if self.job is None or self.job["status"] not in worker.TERMINAL_STATUSES:
            return []
        if not (self.job.get("progress") or {}).get("cleanup_pending"):
            return []
        return [deepcopy(self.job)][:limit]

    def defer_cleanup(self, job_id):
        self.deferred_cleanups.append(job_id)
        return True

    def call_budget(self, job_id, attempt, previous, *, role=None, counter=None):
        if self.job is None or self.job.get("attempt") != attempt or self.job["status"] in worker.TERMINAL_STATUSES:
            return None
        calls = deepcopy(dict(previous))
        if role is not None:
            calls[role][counter] += 1
        return calls

    def call_budget_batch(self, job_id, attempt, previous, increments):
        if self.job is None or self.job.get("attempt") != attempt or self.job["status"] in worker.TERMINAL_STATUSES:
            return None
        calls = deepcopy(dict(previous))
        for role, counters in increments.items():
            if role not in calls:
                calls[role] = {}
            for counter, count in counters.items():
                calls[role][counter] = calls[role].get(counter, 0) + count
        return calls

    def progress(self, job_id, attempt, status, data):
        self.progress_attempts.append((attempt, status, deepcopy(data)))
        if (
            self.job is None
            or self.current_attempt != attempt
            or self.job["status"] in worker.TERMINAL_STATUSES
        ):
            return False
        self.job["status"] = status
        self.job["progress"] = deepcopy(data)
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
        self.job["progress"] = deepcopy(data)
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
        on_restore=None,
        on_publish=None,
    ) -> None:
        self.redis = redis_client
        self.repository = repository
        self.events = events if events is not None else []
        self.restore_error = restore_error
        self.on_restore = on_restore
        self.on_publish = on_publish
        self.restore_calls: list[tuple[str, dict, Path]] = []
        self.save_calls: list[dict] = []
        self.publish_calls: list[tuple[str, object]] = []
        self.deleted_inputs: list[str] = []
        self.closed = 0

    def restore(self, job_id, inputs, root, *, recovery_digest):
        self.events.append("restore")
        self.restore_calls.append((job_id, deepcopy(inputs), root))
        if self.on_restore is not None:
            self.on_restore(job_id, root)
        if self.restore_error is not None:
            raise self.restore_error

    def save_work(self, job_id, root, *, preview_task_id=None, recovery_writer):
        self.events.append("save")
        lock_value = self.redis.values.get(worker.lock_key(job_id))
        attempt = getattr(self.repository, "current_attempt", None)
        if attempt is None:
            current = self.repository.get(job_id)
            attempt = current.get("attempt") if current else None
        call = {
            "job_id": job_id,
            "root": root,
            "lock_value": lock_value,
            "attempt": attempt,
        }
        if preview_task_id is not None:
            call["preview_task_id"] = preview_task_id
        recovery_writer("a" * 64)
        self.save_calls.append(call)
        if preview_task_id is None:
            return None
        number = sum("preview_task_id" in item for item in self.save_calls)
        return {"schema_version": "2.0", "job_id": job_id, "preview": True,
                "version": f"preview-{number}", "sha256": "a" * 64}

    def cleanup_delivery(self, job_id, index):
        assert self.repository.get(job_id)["index"] == index

    def cleanup_unpublished(self, job_id, preview):
        assert self.repository.get(job_id)["index"] is None
        self.delete_inputs(job_id)

    def delete_inputs(self, job_id):
        self.deleted_inputs.append(job_id)

    def cleanup_pending_inputs(self, limit=50):
        return {"scanned": 0, "cleaned": [], "failed": []}

    def publish(self, job_id, delivery):
        self.events.append("publish")
        self.publish_calls.append((job_id, delivery))
        if self.on_publish is not None:
            self.on_publish(job_id, delivery)
        return {"version": delivery.version, "status": delivery.status, "schema_version": "2.0"}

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
        "progress": {},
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


def _service_settings(tmp_path, **overrides):
    values = {
        "database_url": f"sqlite:///{tmp_path / 'worker.db'}",
        "redis_url": "redis://fake:6379/0",
        "mongodb_uri": "mongodb://localhost:27017",
        "minio_endpoint": "localhost:9000",
        "minio_access_key": "test-access",
        "minio_secret_key": SecretStr("test-minio-secret"),
        "minio_secure": False,
        "minio_bucket": "pv-results",
        "work_root": tmp_path / "work",
        "api_tokens": {"alice": "alice-token"},
    }
    values.update(overrides)
    return ServiceSettings(_env_file=None, **values)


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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        events.append("runtime")
        seen.update({
            "root": root,
            "source": source,
            "references": references,
            "settings": agent_settings,
            "expected": expected,
            "thread_id": thread_id,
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
    }
    assert seen["settings"] is settings
    assert not root.exists()
    assert repository.job["status"] == "completed"
    assert repository.job["index"]["version"] == "version-7"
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

    assert events.index("restore") < events.index("runtime")
    assert max(index for index, item in enumerate(events) if item == "save") < events.index("publish")
    assert events.index("publish") < events.index("finish") < events.index("close")


def test_facts_delivery_supplies_acceptance_without_legacy_artifacts(tmp_path):
    job_id = "job-facts"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)
    reported = {
        "required_fields": 3, "reviewed_fields": 3, "confirmed_fields": 2,
        "inferred_fields": 0, "unresolved_fields": 1, "missing_fields": 0,
        "review_complete": True, "affected_strings": 0, "open_issues": 1,
        "missing": [], "missing_group_count": 0,
    }
    delivery = SimpleNamespace(
        version="version-facts", status="completed_with_unresolved", facts_delivery=True,
        provenance={"review_id": "r", "baseline": "b"}, acceptance=lambda: dict(reported),
    )

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"stage": "investigate"})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "completed_with_unresolved", "version": "version-facts"}
    assert repository.finish_calls[-1][2]["acceptance"] == reported
    assert len(storage.publish_calls) == 1


def test_incomplete_review_saves_work_without_publishing(tmp_path):
    job_id = "job-incomplete"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    events: list[str] = []
    repository = FakeRepository(make_job(job_id), events)
    storage = FakeStorage(redis_client, repository, events)
    problems = [{"type": "missing_page", "page": 14}]

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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
    assert repository.finish_calls[-1][2] == {"problems": problems, "cleanup_pending": True}
    assert repository.finish_calls[-1][3] is None
    assert storage.save_calls
    assert storage.closed == 1


def test_recoverable_incomplete_retries_in_workspace_with_fresh_round_budget(tmp_path, monkeypatch):
    job_id = "job-recoverable"
    settings = _service_settings(
        tmp_path,
        recovery_max_attempts=1,
        recovery_delay_seconds=0,
        task_timeout_seconds=120.0,
    )
    job = make_job(job_id)
    job["created_at"] = 1000.0
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    seen = []
    delivery = SimpleNamespace(version="version-recovered", status="completed", decision="done")
    acceptance_calls = []
    report = {
        "required_fields": 2,
        "reviewed_fields": 1,
        "confirmed_fields": 1,
        "inferred_fields": 0,
        "unresolved_fields": 0,
        "missing_fields": 1,
        "review_complete": False,
        "affected_strings": 1,
        "open_issues": 0,
    }

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        seen.append({
            "root": root,
            "round": agent_settings.recovery_round,
            "started": agent_settings.job_started_at,
        })
        if len(seen) == 1:
            clock["now"] = 1010.0
            return SimpleNamespace(
                problems=[{"type": "incomplete", "reason": "delivery_not_requested"}],
                delivery=None,
            )
        return SimpleNamespace(problems=[], delivery=delivery)

    def acceptance(root):
        acceptance_calls.append(root)
        return report

    monkeypatch.setattr(worker, "_acceptance_report", acceptance)
    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    root = (tmp_path / "work" / job_id).resolve()
    assert result == {"job_id": job_id, "status": "completed", "version": "version-recovered"}
    assert [item["round"] for item in seen] == [0, 1]
    assert [item["started"] for item in seen] == [1000.0, 1010.0]
    assert [item["root"] for item in seen] == [root, root]
    assert len(acceptance_calls) == 2
    recovering = [
        data for _attempt, status, data in repository.progress_calls
        if status == "recovering" and "recovery" in data
    ]
    assert len(recovering) == 1
    assert recovering[0]["recovery"]["attempts"] == 1
    assert recovering[0]["acceptance"]["missing_fields"] == 1
    assert storage.publish_calls == [(job_id, delivery)]
    assert repository.job["status"] == "completed"
    final = repository.finish_calls[-1][2]
    assert final["acceptance"] == report
    assert final["recovery"]["state"] == "recovered"
    assert final["recovery"]["attempts"] == 1


def test_recovery_stops_after_bounded_attempts_and_reports_exhaustion(tmp_path, monkeypatch):
    job_id = "job-recovery-exhausted"
    settings = _service_settings(
        tmp_path,
        recovery_max_attempts=1,
        recovery_delay_seconds=0,
        task_timeout_seconds=120.0,
    )
    job = make_job(job_id)
    job["created_at"] = 1000.0
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    seen = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        seen.append(agent_settings.recovery_round)
        return SimpleNamespace(
            problems=[{"type": "incomplete", "reason": "delivery_not_requested"}],
            delivery=None,
        )

    report = {
        "required_fields": 2,
        "confirmed_fields": 1,
        "missing_fields": 1,
        "affected_strings": 1,
        "recoverable": True,
    }
    monkeypatch.setattr(worker, "_acceptance_report", lambda _root: report)
    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "incomplete", "problem_count": 1}
    assert seen == [0, 1]
    assert not storage.publish_calls
    final = repository.finish_calls[-1][2]
    assert final["acceptance"] == report
    assert final["recovery"]["attempts"] == 1
    assert final["recovery"]["max_attempts"] == 1
    assert final["recovery"]["state"] == "exhausted"


def test_retryable_model_failure_delays_and_recovers_without_acceptance(tmp_path, monkeypatch):
    job_id = "job-retryable-model"
    settings = _service_settings(
        tmp_path,
        recovery_max_attempts=1,
        recovery_delay_seconds=7.0,
        task_timeout_seconds=120.0,
    )
    job = make_job(job_id)
    job["created_at"] = 1000.0
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    sleeps = []
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: sleeps.append(seconds))
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    seen = []
    delivery = SimpleNamespace(version="version-recovered", status="completed", decision="done")

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        seen.append((agent_settings.recovery_round, agent_settings.job_started_at))
        if len(seen) == 1:
            clock["now"] = 1010.0
            return SimpleNamespace(
                problems=[{"type": "model_timeout", "retryable": True}],
                delivery=None,
            )
        return SimpleNamespace(problems=[], delivery=delivery)

    monkeypatch.setattr(worker, "_acceptance_report", lambda _root: None)
    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "completed", "version": "version-recovered"}
    assert seen == [(0, 1000.0), (1, 1010.0)]
    assert sleeps == [7.0]


@pytest.mark.parametrize("problem", [
    {"type": "model_authentication_failed", "retryable": False, "reason": "non_retryable", "status_code": 401},
    {"type": "model_access_denied", "retryable": False, "reason": "non_retryable", "status_code": 403},
])
def test_non_retryable_model_failure_does_not_trigger_recovery(problem):
    assert not worker._recoverable_incomplete(
        [problem], {"missing_fields": 30, "open_issues": 0},
    )


def test_rate_limit_and_gateway_failures_remain_recoverable():
    assert worker._recoverable_incomplete(
        [{"type": "model_rate_limited", "retryable": True, "status_code": 429}], None,
    )
    assert worker._recoverable_incomplete(
        [{"type": "model_service_unavailable", "retryable": True, "status_code": 502}], None,
    )


def test_authentication_failure_ends_without_consuming_recovery(tmp_path, monkeypatch):
    job_id = "job-auth-failure"
    settings = _service_settings(
        tmp_path,
        recovery_max_attempts=1,
        recovery_delay_seconds=0,
        task_timeout_seconds=120.0,
    )
    job = make_job(job_id)
    job["created_at"] = 1000.0
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    calls = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        calls.append(agent_settings.recovery_round)
        return SimpleNamespace(
            problems=[{
                "type": "model_authentication_failed", "retryable": False,
                "reason": "non_retryable", "status_code": 401,
            }],
            delivery=None,
        )

    report = {
        "required_fields": 2, "reviewed_fields": 1, "confirmed_fields": 1,
        "inferred_fields": 0, "unresolved_fields": 0, "missing_fields": 1,
        "review_complete": False,
    }
    monkeypatch.setattr(worker, "_acceptance_report", lambda _root: report)
    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "incomplete"
    assert calls == [0]
    assert repository.finish_calls[-1][2]["acceptance"] == report
    assert "recovery" not in repository.finish_calls[-1][2]


def test_progress_exposes_live_acceptance_and_final_success_summary(tmp_path, monkeypatch):
    job_id = "job-live-acceptance"
    settings = _service_settings(tmp_path, task_timeout_seconds=120.0)
    job = make_job(job_id)
    job["created_at"] = 1000.0
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    report = {
        "required_fields": 5, "reviewed_fields": 4, "confirmed_fields": 2,
        "inferred_fields": 1, "unresolved_fields": 1, "missing_fields": 1,
        "review_complete": False, "affected_strings": 1, "open_issues": 2,
    }
    delivery = SimpleNamespace(version="version-live", status="completed", decision="done")
    task_id = "a" * 32
    monkeypatch.setattr(worker, "ACCEPTANCE_REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(worker, "_acceptance_report", lambda _root: report)

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {
            "workspace_revision": 1, "preview_task_id": task_id,
            "coverage": {"total": 5, "classified": 5}, "open_issues": 2,
        })
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result == {"job_id": job_id, "status": "completed", "version": "version-live"}
    live = [
        data for _attempt, status, data in repository.progress_calls
        if status == "running" and "acceptance" in data
    ]
    assert live and live[0]["acceptance"] == report
    assert repository.finish_calls[-1][2]["acceptance"] == report


@pytest.mark.parametrize("outcome", ["incomplete", "timeout", "completed"])
def test_terminal_progress_preserves_compact_fields_for_valid_preview(tmp_path, monkeypatch, outcome):
    job_id = f"job-terminal-compact-{outcome}"
    task_id = "6" * 32
    settings = _service_settings(tmp_path, task_timeout_seconds=120.0)
    job = make_job(job_id)
    job["created_at"] = 1000.0
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    compact = {
        "coverage": {"total": 4, "classified": 4},
        "open_issues": [{"issue_id": "I1", "status": "open"}],
        "topology_summary": {"module_count": 3, "string_count": 2},
    }
    delivery = SimpleNamespace(version="version-terminal", status="completed", decision="done")

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id, **compact})
        if outcome == "timeout":
            clock["now"] = 1120.0
            return SimpleNamespace(problems=[], delivery=delivery)
        if outcome == "incomplete":
            return SimpleNamespace(problems=[{"type": "incomplete"}], delivery=None)
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == ("completed" if outcome == "completed" else "incomplete")
    final = repository.job["progress"]
    if outcome == "completed":
        assert final["preview"]["available"] is False
        assert "index" not in final["preview"]
        assert repository.finish_calls[-1][2]["cleanup_pending"]
    else:
        assert final["preview"]["available"] is True
        assert {key: final[key] for key in compact} == compact
        assert repository.finish_calls[-1][2] == {**final, "cleanup_pending": True}
    if outcome == "timeout":
        assert any(item.get("type") == "task_timeout" for item in final["problems"])


def test_progress_saves_on_meaningful_data_not_repeated_empty_updates(tmp_path):
    job_id = "job-progress-throttle"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[int] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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


def test_progress_keeps_compact_details_for_valid_preview_until_invalidation(tmp_path):
    job_id = "job-progress-preview"
    task_id = "9" * 32
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[dict] = []
    compact = {
        "coverage": {"total": 4, "classified": 3},
        "open_issues": [{"issue_id": "I1", "status": "open"}],
        "topology_summary": {"module_count": 3, "string_count": 2},
    }

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress(
            "running",
            {
                "workspace_revision": 1,
                "preview_task_id": task_id,
                **deepcopy(compact),
                "region_results": {"P1-R1": {"status": "done"}},
            },
        )
        observed.append(deepcopy(repository.job["progress"]))
        progress("running", {})
        observed.append(deepcopy(repository.job["progress"]))
        progress("correcting", {"gaps": [{"type": "coverage"}]})
        observed.append(deepcopy(repository.job["progress"]))
        progress("running", {"workspace_revision": 2, "preview_invalidated": True})
        observed.append(deepcopy(repository.job["progress"]))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    captured, empty_update, correcting, invalidated = observed
    assert captured["preview"]["available"] is True
    first_available_at = captured["preview"]["first_available_at"]
    first_version = captured["preview"]["first_version"]
    assert first_version == "preview-1"
    assert {key: empty_update[key] for key in compact} == compact
    assert "region_results" not in empty_update
    assert {key: correcting[key] for key in compact} == compact
    assert correcting["gaps"] == [{"type": "coverage"}]
    assert invalidated["preview"]["available"] is False
    assert invalidated["preview"]["first_available_at"] == first_available_at
    assert invalidated["preview"]["first_version"] == first_version
    assert not any(key in invalidated for key in compact)


def test_new_preview_version_rebuilds_compact_progress_without_old_fields(tmp_path):
    job_id = "job-progress-new-version"
    task_id = "7" * 32
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[dict] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress(
            "running",
            {
                "workspace_revision": 1,
                "preview_task_id": task_id,
                "coverage": {"total": 4, "classified": 3},
                "open_issues": [{"issue_id": "I1"}],
                "topology_summary": {"module_count": 3},
            },
        )
        progress("running", {})
        observed.append(deepcopy(repository.job["progress"]))
        progress(
            "running",
            {
                "workspace_revision": 2,
                "preview_task_id": task_id,
                "coverage": {"total": 5, "classified": 5},
            },
        )
        observed.append(deepcopy(repository.job["progress"]))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    empty_update, new_version = observed
    assert empty_update["coverage"] == {"total": 4, "classified": 3}
    assert empty_update["open_issues"] == [{"issue_id": "I1"}]
    assert empty_update["topology_summary"] == {"module_count": 3}
    assert new_version["preview"]["version"] == "preview-2"
    assert new_version["preview"]["first_version"] == "preview-1"
    assert new_version["coverage"] == {"total": 5, "classified": 5}
    assert "open_issues" not in new_version
    assert "topology_summary" not in new_version


def test_progress_retains_valid_preview_details_on_retry_not_invalidated_state(tmp_path):
    job_id = "job-progress-retry"
    task_id = "8" * 32
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    compact = {
        "coverage": {"total": 4, "classified": 3},
        "open_issues": [{"issue_id": "I1"}],
        "topology_summary": {"module_count": 3},
    }

    async def capture_then_fail(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id, **compact})
        raise RuntimeError("transient failure")

    with pytest.raises(worker.RetryableJobError):
        worker.execute_job(
            job_id,
            can_retry=True,
            dependencies=make_dependencies(settings, redis_client, repository, storage, capture_then_fail),
        )
    first_preview = deepcopy(repository.job["progress"]["preview"])
    assert first_preview["first_version"] == "preview-1"

    observed: dict = {}
    delivery = SimpleNamespace(version="version-retry", status="completed", decision="done")

    async def resume(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {})
        observed.update(deepcopy(repository.job["progress"]))
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(settings, redis_client, repository, storage, resume),
    )

    assert result["status"] == "completed"
    assert {key: observed[key] for key in compact} == compact
    assert observed["preview"]["available"] is True
    assert observed["preview"]["first_version"] == first_preview["first_version"]
    assert observed["preview"]["first_available_at"] == first_preview["first_available_at"]
    assert repository.job["progress"]["preview"]["available"] is False

    invalid_job = make_job("job-progress-invalid-preview")
    invalid_job["progress"] = {
        **compact,
        "preview": {"available": False, "attempt": "older-attempt"},
    }
    invalid_repo = FakeRepository(invalid_job)
    invalid_redis = FakeRedis()
    invalid_storage = FakeStorage(invalid_redis, invalid_repo)
    invalid_observed: dict = {}

    async def update_invalid(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {})
        invalid_observed.update(deepcopy(invalid_repo.job["progress"]))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        "job-progress-invalid-preview",
        dependencies=make_dependencies(settings, invalid_redis, invalid_repo, invalid_storage, update_invalid),
    )

    assert invalid_observed["preview"]["available"] is False
    assert not any(key in invalid_observed for key in compact)


def test_progress_throttles_revision_only_workspace_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("PV_WORK_SAVE_INTERVAL_SECONDS", "3600")
    job_id = "job-revision-save"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[int] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1})
        observed.append(len(storage.save_calls))
        progress("running", {"workspace_revision": 1})
        observed.append(len(storage.save_calls))
        progress("running", {"workspace_revision": 2})
        observed.append(len(storage.save_calls))
        progress("running", {"workspace_revision": 2, "coverage": 1.0})
        observed.append(len(storage.save_calls))
        progress("running", {"workspace_revision": 2})
        observed.append(len(storage.save_calls))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert observed == [0, 0, 0, 1, 1]
    revisions = [
        data["workspace_revision"]
        for _, _, data in repository.progress_calls
        if "workspace_revision" in data
    ]
    assert revisions == [1, 1, 2, 2, 2]
    # The terminal incomplete path still persists the final workspace.
    assert len(storage.save_calls) == 2


def test_progress_saves_dirty_workspace_after_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("PV_WORK_SAVE_INTERVAL_SECONDS", "0.1")
    job_id = "job-revision-interval"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[int] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        import asyncio

        progress("running", {"workspace_revision": 1})
        observed.append(len(storage.save_calls))
        await asyncio.sleep(0.12)
        progress("running", {"workspace_revision": 2})
        observed.append(len(storage.save_calls))
        return SimpleNamespace(problems=[], delivery=None)

    worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert observed == [0, 1]
    revisions = [
        data["workspace_revision"]
        for _, _, data in repository.progress_calls
        if "workspace_revision" in data
    ]
    assert revisions == [1, 2]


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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def fail_runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def resume_runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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


def test_final_failure_preserves_compact_only_for_available_preview(tmp_path):
    job_id = "job-final-failure-preview"
    task_id = "5" * 32
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    compact = {
        "coverage": {"total": 2, "classified": 2},
        "open_issues": [{"issue_id": "I2"}],
        "topology_summary": {"module_count": 2},
    }

    async def fail_with_valid_preview(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id, **compact})
        raise RuntimeError("final failure")

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(settings, redis_client, repository, storage, fail_with_valid_preview),
    )
    assert result["status"] == "failed"
    valid_final = repository.job["progress"]
    assert valid_final["preview"]["available"] is True
    assert {key: valid_final[key] for key in compact} == compact

    retry_id = "job-retry-failure-invalid-preview"
    retry_repo = FakeRepository(make_job(retry_id))
    retry_redis = FakeRedis()
    retry_storage = FakeStorage(retry_redis, retry_repo)

    async def invalidate_then_fail(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id, **compact})
        progress("running", {"workspace_revision": 2, "preview_invalidated": True})
        raise RuntimeError("retryable failure")

    with pytest.raises(worker.RetryableJobError):
        worker.execute_job(
            retry_id,
            can_retry=True,
            dependencies=make_dependencies(settings, retry_redis, retry_repo, retry_storage, invalidate_then_fail),
        )

    async def fail_after_retry(root, source, references, agent_settings, expected, thread_id, progress):
        raise RuntimeError("final failure")

    retry_result = worker.execute_job(
        retry_id,
        can_retry=False,
        dependencies=make_dependencies(settings, retry_redis, retry_repo, retry_storage, fail_after_retry),
    )
    assert retry_result["status"] == "failed"
    invalid_final = retry_repo.job["progress"]
    assert invalid_final["preview"]["available"] is False
    assert not any(key in invalid_final for key in compact)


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
    assert repository.finish_calls[-1][1:] == ("failed", {"error": result["error"], "cleanup_pending": True}, None)
    assert worker.lock_key(job_id) not in redis_client.values
    assert redis_client.closed


def test_final_lease_loss_marks_failed_only_when_attempt_still_current(tmp_path):
    job_id = "job-final-lease-loss"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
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
    assert stored["index"]["version"] == "version-real"
    assert stored["attempt"] == storage.save_calls[0]["attempt"]
    assert storage.save_calls[-1]["lock_value"]


def test_preview_capture_uses_runtime_settings_copy_and_preserves_pointer(tmp_path):
    job_id = "job-preview"
    task_id = "a" * 32
    created_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    settings = _service_settings(tmp_path)
    settings = settings.model_copy(update={"task_timeout_seconds": 3600.0})
    job = make_job(job_id)
    job["created_at"] = created_at
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    seen: dict[str, object] = {}
    delivery = SimpleNamespace(version="version-preview", status="completed", decision="done")

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        seen["settings"] = agent_settings
        progress(
            "running",
            {"workspace_revision": 1, "preview_task_id": task_id},
        )
        seen["captured"] = deepcopy(repository.job["progress"]["preview"])
        progress("running", {"phase": "after-preview"})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "completed"
    assert seen["settings"] is not settings
    assert seen["settings"].job_started_at == pytest.approx(
        datetime.fromisoformat(created_at).timestamp()
    )
    assert settings.job_started_at is None
    assert storage.save_calls[0]["preview_task_id"] == task_id
    assert storage.save_calls[0]["attempt"] == repository.job["attempt"]
    captured = seen["captured"]
    assert captured["available"] is True
    assert captured["first_available_at"]
    assert captured["first_version"] == "preview-1"
    assert captured["index"]["version"] == "preview-1"
    final = repository.job["progress"]["preview"]
    assert final["available"] is False
    assert final["first_available_at"] == captured["first_available_at"]
    assert final["first_version"] == captured["first_version"]
    assert "index" not in final
    assert "preview_task_id" not in repository.job["progress"]
    assert "preview_invalidated" not in repository.job["progress"]


def test_preview_invalidation_and_recapture_preserve_first_available_time(tmp_path):
    job_id = "job-preview-invalidate"
    task_id = "b" * 32
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    observed: list[dict] = []

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id})
        observed.append(deepcopy(repository.job["progress"]["preview"]))
        progress("running", {"workspace_revision": 2, "preview_invalidated": True})
        observed.append(deepcopy(repository.job["progress"]["preview"]))
        progress("running", {"workspace_revision": 3, "preview_task_id": task_id})
        observed.append(deepcopy(repository.job["progress"]["preview"]))
        return SimpleNamespace(problems=[], delivery=None)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "incomplete"
    first, invalidated, recaptured = observed
    assert first["available"] is True
    first_available_at = first["first_available_at"]
    first_version = first["first_version"]
    assert first_version == "preview-1"
    assert invalidated["available"] is False
    assert invalidated["first_available_at"] == first_available_at
    assert invalidated["first_version"] == first_version
    assert "index" not in invalidated
    assert recaptured["available"] is True
    assert recaptured["first_available_at"] == first_available_at
    assert recaptured["first_version"] == first_version
    assert recaptured["version"] == "preview-2"
    assert repository.job["progress"]["preview"]["first_available_at"] == first_available_at
    assert repository.job["progress"]["preview"]["first_version"] == first_version


@pytest.mark.parametrize("mode", ["cancelled", "superseded", "superseded_during_save"])
def test_preview_pointer_requires_current_attempt(tmp_path, mode):
    job_id = f"job-preview-{mode}"
    task_id = "c" * 32
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)
    saved = storage.save_work

    def save_then_cancel(job, root, **kwargs):
        result = saved(job, root, **kwargs)
        if kwargs.get("preview_task_id"):
            if mode == "cancelled":
                repository.cancel(job, "alice")
            elif mode == "superseded_during_save":
                repository.current_attempt = "newer-attempt"
        return result

    storage.save_work = save_then_cancel

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        if mode == "superseded":
            repository.current_attempt = "newer-attempt"
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id})
        raise AssertionError("preview pointer must not commit after cancellation or replacement")

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == ("cancelled" if mode == "cancelled" else "running")
    assert "preview" not in repository.job["progress"]
    assert repository.job["index"] is None
    assert not repository.finish_calls
    if mode == "superseded":
        assert not storage.save_calls
    else:
        assert len(storage.save_calls) == 1


def test_retry_claim_and_terminal_failure_preserve_preview(tmp_path):
    job_id = "job-preview-retry"
    task_id = "d" * 32
    settings = Settings(work_root=tmp_path / "work")
    repository = FakeRepository(make_job(job_id))
    first_redis = FakeRedis()
    first_storage = FakeStorage(first_redis, repository)

    async def fail_after_preview(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id})
        raise RuntimeError("transient failure")

    with pytest.raises(worker.RetryableJobError):
        worker.execute_job(
            job_id,
            can_retry=True,
            dependencies=make_dependencies(
                settings, first_redis, repository, first_storage, fail_after_preview
            ),
        )

    first_preview = deepcopy(repository.job["progress"]["preview"])
    assert first_preview["available"] is True
    assert first_preview["first_version"] == "preview-1"

    second_redis = FakeRedis()
    second_storage = FakeStorage(second_redis, repository)
    delivery = SimpleNamespace(version="version-retry", status="completed", decision="resumed")

    async def finish_after_retry(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"phase": "resume"})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        can_retry=False,
        dependencies=make_dependencies(
            settings, second_redis, repository, second_storage, finish_after_retry
        ),
    )

    assert result["status"] == "completed"
    assert repository.job["progress"]["preview"]["available"] is False
    assert repository.job["progress"]["preview"]["first_version"] == "preview-1"
    assert second_storage.save_calls and not any(
        "preview_task_id" in call for call in second_storage.save_calls
    )

    failed_id = "job-preview-final-failed"
    failed_repo = FakeRepository(make_job(failed_id))
    failed_redis = FakeRedis()
    failed_storage = FakeStorage(failed_redis, failed_repo)

    async def capture_then_fail(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id})
        raise RuntimeError("final failure")

    failed = worker.execute_job(
        failed_id,
        can_retry=False,
        dependencies=make_dependencies(
            settings, failed_redis, failed_repo, failed_storage, capture_then_fail
        ),
    )

    assert failed["status"] == "failed"
    assert failed_repo.job["progress"]["preview"]["available"] is True
    assert failed_repo.job["progress"]["preview"]["first_version"] == "preview-1"


def test_timeout_before_and_after_restore_marks_incomplete_and_keeps_preview(tmp_path, monkeypatch):
    preview = {
        "available": True,
        "first_available_at": "2026-01-01T00:00:00+00:00",
        "version": "preview-old",
        "index": {"version": "preview-old"},
    }
    expired_job = make_job("job-expired-before-restore")
    expired_job["created_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=120)
    ).isoformat()
    expired_job["progress"] = {"preview": deepcopy(preview)}
    expired_settings = _service_settings(tmp_path, task_timeout_seconds=60.0)
    expired_redis = FakeRedis()
    expired_repo = FakeRepository(expired_job)
    expired_storage = FakeStorage(expired_redis, expired_repo)
    called = False

    async def must_not_run(*args):
        nonlocal called
        called = True
        raise AssertionError("runtime must not run after deadline")

    result = worker.execute_job(
        "job-expired-before-restore",
        dependencies=make_dependencies(
            expired_settings, expired_redis, expired_repo, expired_storage, must_not_run
        ),
    )
    assert result["status"] == "incomplete"
    assert not called
    assert not expired_storage.restore_calls
    assert expired_repo.job["progress"]["preview"] == preview
    assert expired_repo.job["progress"]["problems"][0]["type"] == "task_timeout"

    restored_job = make_job("job-expired-after-restore")
    restored_job["created_at"] = 1000.0
    restored_job["progress"] = {"preview": deepcopy(preview)}
    restored_settings = _service_settings(tmp_path, task_timeout_seconds=120.0)
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    restored_redis = FakeRedis()
    restored_repo = FakeRepository(restored_job)

    def expire_during_restore(job_id, root):
        clock["now"] = 1200.0

    restored_storage = FakeStorage(
        restored_redis, restored_repo, on_restore=expire_during_restore
    )
    result = worker.execute_job(
        "job-expired-after-restore",
        dependencies=make_dependencies(
            restored_settings, restored_redis, restored_repo, restored_storage, must_not_run
        ),
    )
    assert result["status"] == "incomplete"
    assert len(restored_storage.restore_calls) == 1
    assert not called
    assert restored_repo.job["progress"]["preview"] == preview
    assert restored_repo.job["progress"]["problems"][0]["type"] == "task_timeout"


@pytest.mark.parametrize("outcome", [
    "accepted", "lost_worker", "lost_publisher", "corrupt", "wrong_version", "late", "expired_publication",
])
def test_publication_recovers_only_a_timely_verified_receipt(tmp_path, monkeypatch, outcome):
    from pv_agent import gateway as agent
    from pv_topology.contracts.confirmations import relation_confirmation_requirements
    from test_agent_automatic_delivery import booklet

    settings = _service_settings(tmp_path, booklet_runtime="pi", task_timeout_seconds=120, recovery_max_attempts=0)
    job = dict(make_job(expected=None), created_at=1000.0, inputs={"main.pdf": "sha-main"})
    if outcome == "lost_publisher":
        job.update(created_at=800.0, progress={"recovery": {
            "attempts": 1, "started_at": datetime.fromtimestamp(1000, tz=timezone.utc).isoformat(),
        }})
    client = FakeRedis()
    repo = FakeRepository(job)
    storage = FakeStorage(client, repo)
    now = [1100.0]
    monkeypatch.setattr(worker.time, "time", lambda: now[0])
    monkeypatch.setattr(agent, "time", lambda: now[0])
    versions = []

    async def runtime(root, source, references, config, expected, thread_id, progress):
        assert not versions, "publication must not restart the agent"
        root.mkdir(parents=True, exist_ok=True)
        booklet(root / source)
        async with agent.client_for(root) as tools:
            gateway = agent.Gateway(root, tools, config, expected, progress)
            gateway.enable_model_confirmation()
            await gateway.bind(source, references)
            await gateway.extract_automatically()
            refs = []
            for uid in sorted(gateway.units):
                view = await gateway.invoke("lead", "view_unit", {"unit_id": uid}, gateway.units)
                refs.append(json.loads(view[0]["text"])["source_ref"])
            rows = relation_confirmation_requirements(
                gateway.store.read_artifact(gateway.task, "topology"),
                gateway.store.read_artifact(gateway.task, "units"),
            )
            decisions = [dict(target_object=r["target_object"], field=r["field"], status="confirmed",
                              evidence_class="direct", reason="fixture") for r in rows]
            await gateway.confirm_booklet(unit_ids=sorted(gateway.units), region_ids=[], source_refs=refs,
                                          observation="fixture", decisions=decisions)
            now[0] = 1120.0 if outcome == "late" else 1119.9
            response = await gateway.request_delivery("fixture")
            assert "accepted" in response, response
            versions.append(response["accepted"])
            if outcome == "corrupt":
                (root / source).write_bytes(b"changed")
            now[0] = 1240.0 if outcome == "expired_publication" else 1121.0
            if outcome in ("lost_worker", "wrong_version"):
                raise SystemExit
            raise TimeoutError

    deps = make_dependencies(settings, client, repo, storage, runtime)
    if outcome == "lost_publisher":
        def interrupt(*args):
            raise SystemExit

        with monkeypatch.context() as patch:
            patch.setattr(storage, "publish", interrupt)
            with pytest.raises(SystemExit):
                worker.execute_job(job["id"], dependencies=deps)
    if outcome in ("lost_worker", "wrong_version"):
        with pytest.raises(SystemExit):
            worker.execute_job(job["id"], dependencies=deps)
        if outcome == "wrong_version":
            repo.job["progress"]["publication"]["version"] = "0" * 64
    result = worker.execute_job(job["id"], dependencies=deps)
    if outcome in ("accepted", "lost_worker", "lost_publisher"):
        assert result["status"] == "completed", repo.job["progress"]
        assert result["version"] == versions[0] == repo.job["index"]["version"]
        assert len(storage.publish_calls) == 1
    else:
        assert result["status"] == "incomplete"
        assert not storage.publish_calls
        if outcome == "corrupt":
            assert repo.job["progress"]["problems"][0]["type"] == "source_changed"


@pytest.mark.parametrize("outcome", ["returned", "timeout_error"])
def test_runtime_deadline_expiry_marks_incomplete_without_publishing(tmp_path, monkeypatch, outcome):
    job_id = f"job-deadline-{outcome}"
    task_id = "e" * 32
    settings = _service_settings(tmp_path, task_timeout_seconds=120.0)
    job = make_job(job_id)
    job["created_at"] = 1000.0
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    storage = FakeStorage(redis_client, repository)
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    seen: dict[str, object] = {}
    delivery = SimpleNamespace(version="version-too-late", status="completed", decision="done")

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        seen["settings"] = agent_settings
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id})
        clock["now"] = 1200.0
        if outcome == "timeout_error":
            raise TimeoutError("runtime deadline reached")
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "incomplete"
    assert seen["settings"].job_started_at == 1000.0
    assert repository.job["status"] == "incomplete"
    assert repository.job["index"] is None
    assert not storage.publish_calls
    assert repository.job["progress"]["preview"]["available"] is True
    timeout_problems = [
        item for item in repository.job["progress"]["problems"] if item.get("type") == "task_timeout"
    ]
    assert len(timeout_problems) == 1


@pytest.mark.parametrize("stage", ["before_publish", "after_publish"])
def test_publish_deadline_checks_stop_before_final_index(tmp_path, monkeypatch, stage):
    job_id = f"job-publish-deadline-{stage}"
    task_id = "f" * 32
    settings = _service_settings(tmp_path, task_timeout_seconds=120.0)
    job = make_job(job_id)
    job["created_at"] = 1000.0
    redis_client = FakeRedis()
    repository = FakeRepository(job)
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    delivery = SimpleNamespace(version="version-deadline", status="completed", decision="done")

    def on_publish(job_id, _delivery):
        if stage == "after_publish":
            clock["now"] = 1200.0

    storage = FakeStorage(redis_client, repository, on_publish=on_publish)
    if stage == "before_publish":
        original_save = storage.save_work

        def expire_on_validating_save(job, root, **kwargs):
            result = original_save(job, root, **kwargs)
            if kwargs.get("preview_task_id") is None:
                clock["now"] = 1200.0
            return result

        storage.save_work = expire_on_validating_save

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        progress("running", {"workspace_revision": 1, "preview_task_id": task_id})
        return SimpleNamespace(problems=[], delivery=delivery)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "incomplete"
    assert repository.job["status"] == "incomplete"
    assert repository.job["index"] is None
    assert len(storage.publish_calls) == (1 if stage == "after_publish" else 0)
    assert repository.job["progress"]["preview"]["available"] is True
    assert any(
        item.get("type") == "task_timeout"
        for item in repository.job["progress"]["problems"]
    )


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


def test_sweep_pending_cleanups_retries_terminal_cleanup_and_deletes_inputs(tmp_path):
    job_id = "job-cleanup-sweep"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    job = make_job(job_id)
    job["status"] = "failed"
    job["progress"] = {"error": "runtime failure", "cleanup_pending": True}
    repository = FakeRepository(job)
    repository.pending_cleanups = lambda limit=20: (
        [repository.get(job_id)] if repository.job["progress"].get("cleanup_pending") else []
    )
    storage = FakeStorage(redis_client, repository)

    result = worker.sweep_pending_cleanups(
        dependencies=make_dependencies(settings, redis_client, repository, storage, None),
        limit=5,
    )

    assert result["cleaned"] == [job_id]
    assert result["failed"] == []
    assert storage.deleted_inputs == [job_id]
    assert not repository.job["progress"].get("cleanup_pending")


def test_sweep_pending_cleanups_removes_orphan_inputs_without_jobs(tmp_path):
    from test_preview_storage import _memory_storage
    from test_service_storage import register_inputs

    storage = _memory_storage()
    job_id = "job-orphan-input"
    register_inputs(storage, job_id, {"main.pdf": b"drawing"})
    original_remove = storage._minio.remove_object
    failure = {"active": True}

    def flaky_remove(bucket, key):
        if failure["active"]:
            raise RuntimeError("object store unavailable")
        return original_remove(bucket, key)

    storage._minio.remove_object = flaky_remove
    with pytest.raises(RuntimeError, match="object store unavailable"):
        storage.delete_inputs(job_id)
    failure["active"] = False
    repository = SimpleNamespace(pending_cleanups=lambda limit=20: [])
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    dependencies = worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _: repository,
        storage_factory=lambda _: storage,
        runtime=None,
        redis_factory=lambda _: redis_client,
    )

    result = worker.sweep_pending_cleanups(dependencies=dependencies, limit=10)

    assert result["cleaned"] == [job_id]
    assert result["failed"] == []
    assert storage._find_one(storage._inputs, {"_id": job_id}) is None
    assert not any(key[1].startswith(f"jobs/{job_id}/") for key in storage._minio.objects)


def test_unpublished_terminal_cleanup_deletes_inputs(tmp_path):
    job_id = "job-failed-cleanup"
    settings = Settings(work_root=tmp_path / "work")
    redis_client = FakeRedis()
    repository = FakeRepository(make_job(job_id))
    storage = FakeStorage(redis_client, repository)

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        return SimpleNamespace(problems=[], delivery=None)

    result = worker.execute_job(
        job_id,
        dependencies=make_dependencies(settings, redis_client, repository, storage, runtime),
    )

    assert result["status"] == "incomplete"
    assert storage.deleted_inputs == [job_id]


def test_exhausted_claim_failure_marks_queued_job_failed_for_cleanup(tmp_path):
    from pv_service.database import Repository

    job_id = "job-claim-exhausted"
    settings = _service_settings(tmp_path)
    repository = Repository(settings)
    repository.create("alice", "site-a", job_id, {"main.pdf": "a" * 64}, None)

    def fail_claim(target, attempt):
        raise TimeoutError("claim transaction timed out")

    repository.claim = fail_claim
    redis_client = FakeRedis()
    storage = FakeStorage(redis_client, repository)
    dependencies = make_dependencies(settings, redis_client, repository, storage, None)

    with pytest.raises(worker.RetryableJobError):
        worker.execute_job(job_id, can_retry=False, dependencies=dependencies)

    job = repository.get(job_id, owner="alice")
    assert job["status"] == "failed"
    assert job["attempt"] is None
    assert job["progress"] == {"error": "worker_claim_failed", "cleanup_pending": True}

    sweep_redis = FakeRedis()
    sweep_storage = FakeStorage(sweep_redis, repository)
    sweep = worker.sweep_pending_cleanups(
        dependencies=make_dependencies(settings, sweep_redis, repository, sweep_storage, None),
        limit=5,
    )
    assert job_id in sweep["cleaned"]
    assert sweep_storage.deleted_inputs == [job_id]
    assert not repository.get(job_id, owner="alice")["progress"].get("cleanup_pending")


def test_backup_directory_failure_keeps_cleanup_pending_and_retries(tmp_path, monkeypatch):
    job_id = "job-backup-failure"
    settings = Settings(work_root=tmp_path / "work")
    job = make_job(job_id)
    job["status"] = "failed"
    job["progress"] = {"error": "runtime failure", "cleanup_pending": True}
    repository = FakeRepository(job)
    repository.pending_cleanups = lambda limit=20: (
        [repository.get(job_id)] if repository.job["progress"].get("cleanup_pending") else []
    )
    root = settings.work_root / job_id
    root.mkdir(parents=True)
    (root / "partial").write_text("x", encoding="utf-8")
    old = settings.work_root / f".{job_id}.old-1"
    restore = settings.work_root / f".{job_id}.restore-2"
    for path in (old, restore):
        path.mkdir()
        (path / "leftover").write_text("x", encoding="utf-8")
    real_rmtree = shutil.rmtree
    failures = {"active": True}

    def flaky_rmtree(path, *args, **kwargs):
        if failures["active"] and Path(path).name.startswith(f".{job_id}."):
            raise PermissionError("backup directory is not removable")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(worker.shutil, "rmtree", flaky_rmtree)
    first_redis = FakeRedis()
    first_storage = FakeStorage(first_redis, repository)
    first = worker.sweep_pending_cleanups(
        dependencies=make_dependencies(settings, first_redis, repository, first_storage, None),
        limit=5,
    )
    assert first["failed"]
    assert old.is_dir() and restore.is_dir()
    assert repository.job["progress"].get("cleanup_pending") is True

    failures["active"] = False
    second_redis = FakeRedis()
    second_storage = FakeStorage(second_redis, repository)
    second = worker.sweep_pending_cleanups(
        dependencies=make_dependencies(settings, second_redis, repository, second_storage, None),
        limit=5,
    )
    assert second["cleaned"] == [job_id]
    assert not old.exists() and not restore.exists() and not root.exists()
    assert not repository.job["progress"].get("cleanup_pending")


def test_failing_cleanup_candidates_rotate_without_starving_later_jobs(tmp_path):
    from datetime import datetime, timezone

    from sqlalchemy import update
    from sqlalchemy.orm import Session

    from pv_service.database import Job, Repository

    settings = _service_settings(tmp_path)
    repository = Repository(settings)
    job_ids = [f"job-cleanup-{index}" for index in range(6)]
    for job_id in job_ids:
        repository.create("alice", "site-a", job_id, {"main.pdf": "a" * 64}, None)
        repository.claim(job_id, "attempt")
        repository.finish(job_id, "attempt", "failed", {"error": "x", "cleanup_pending": True})
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with Session(repository.engine) as session, session.begin():
        for index, job_id in enumerate(job_ids):
            session.execute(
                update(Job).where(Job.id == job_id)
                .values(updated_at=base + timedelta(seconds=index))
            )
    failing = set(job_ids[:5])

    class SelectiveStorage(FakeStorage):
        def cleanup_unpublished(self, job_id, preview):
            if job_id in failing:
                raise RuntimeError("object store unavailable")
            super().cleanup_unpublished(job_id, preview)

    def dependencies(redis_client):
        return worker.WorkerDependencies(
            settings_factory=lambda: settings,
            repository_factory=lambda _: repository,
            storage_factory=lambda _: SelectiveStorage(redis_client, repository),
            runtime=None,
            redis_factory=lambda _: redis_client,
        )

    first_redis = FakeRedis()
    first = worker.sweep_pending_cleanups(dependencies=dependencies(first_redis), limit=3)
    assert first["cleaned"] == []
    assert len(first["failed"]) == 3
    assert repository.get(job_ids[5])["progress"].get("cleanup_pending") is True

    second_redis = FakeRedis()
    second = worker.sweep_pending_cleanups(dependencies=dependencies(second_redis), limit=3)
    assert second["cleaned"] == [job_ids[5]]
    assert not repository.get(job_ids[5])["progress"].get("cleanup_pending")
    assert all(repository.get(job_id)["progress"].get("cleanup_pending") for job_id in failing)


@pytest.mark.parametrize("task", [worker.extract_booklet, worker.associate_plant])
@pytest.mark.parametrize(("remaining_ms", "delay"), [(298001, 299), (-2, 1)])
def test_busy_lease_defers_without_exhausting_execution_retries(
    tmp_path, monkeypatch, task, remaining_ms, delay,
):
    job = make_job()
    repository = FakeRepository(job)
    client = FakeRedis()
    key = worker.lock_key(job["id"])
    client.set(key, "owner", px=remaining_ms)
    deps = make_dependencies(Settings(work_root=tmp_path), client, repository, None, None)
    monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", deps)
    monkeypatch.setenv("PV_JOB_MAX_RETRIES", "3")
    scheduled = []
    monkeypatch.setattr(task, "apply_async", lambda **kwargs: scheduled.append(kwargs))
    task.push_request(retries=3)
    try:
        result = task.run(job["id"])
    finally:
        task.pop_request()
    assert repository.job == job
    assert not repository.claim_attempts
    assert client.get(key) == "owner"
    assert result["status"] == "waiting_lease"
    assert scheduled == [dict(args=[job["id"]], countdown=delay, retries=3)]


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


def test_celery_defaults_match_service_redis_and_disable_stdout_redirect(tmp_path, monkeypatch):
    monkeypatch.delenv("PV_REDIS_URL", raising=False)
    (tmp_path / ".env").write_text(
        "\n".join(
            (
                f"PV_DATABASE_URL=sqlite:///{tmp_path / 'worker.db'}",
                "PV_REDIS_URL=redis://cache.internal:6380/7",
                "PV_CELERY_QUEUE=eval.extract",
                "PV_MONGODB_URI=mongodb://127.0.0.1:27017",
                "PV_MINIO_ENDPOINT=127.0.0.1:9000",
                "PV_MINIO_ACCESS_KEY=test-access",
                "PV_MINIO_SECRET_KEY=test-secret",
                "PV_MINIO_SECURE=false",
                "PV_MINIO_BUCKET=pv-results",
                f"PV_WORK_ROOT={tmp_path / 'work'}",
                "PV_API_TOKENS={}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    settings = ServiceSettings()
    app = worker._build_celery()

    assert settings.redis_url == "redis://cache.internal:6380/7"
    assert app.conf.broker_url == settings.redis_url
    assert app.conf.result_backend == settings.redis_url
    assert app.conf.task_default_queue == "eval.extract"
    assert app.conf.task_routes == {worker.TASK_NAME: {"queue": "eval.extract"}}
    assert app.conf.worker_redirect_stdouts is False
    assert worker.celery_app.conf.worker_redirect_stdouts is False


def test_compose_declares_services_and_never_packages_env():
    root = Path(__file__).resolve().parents[1]
    compose = (root / "compose.yaml").read_text(encoding="utf-8")
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8").splitlines()

    for service in ("mysql", "redis", "mongodb", "minio", "api", "worker", "beat"):
        assert re.search(rf"^  {service}:\s*$", compose, re.MULTILINE), service
    assert re.search(r"^  beat:", compose, re.MULTILINE)
    assert re.search(r'command:.*"beat"', compose)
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


def test_service_default_runtime_defers_freeze_until_publish(monkeypatch):
    import pv_agent.runtime as runtime_module

    calls = []

    def fake_run_station_agent(*args, **kwargs):
        calls.append((args, kwargs))
        return "review"

    monkeypatch.setattr(runtime_module, "run_station_agent", fake_run_station_agent)
    assert worker._load_runtime("root", "main.pdf") == "review"
    assert calls == [(("root", "main.pdf"), {"freeze_after_delivery": False})]


def test_worker_requires_pi_and_uses_the_booklet_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("PV_BOOKLET_RUNTIME", raising=False)
    settings = _service_settings(tmp_path)
    monkeypatch.setenv("PV_BOOKLET_RUNTIME", "deepagents")
    with pytest.raises(ValueError, match="booklet_runtime"):
        _service_settings(tmp_path)
    monkeypatch.delenv("PV_BOOKLET_RUNTIME")
    redis_client = FakeRedis()
    events = []
    repository = FakeRepository(make_job("pi-booklet"), events)
    storage = FakeStorage(redis_client, repository, events)

    async def runtime(root, source, references, agent_settings, expected, thread_id, progress):
        assert agent_settings.booklet_runtime == "pi"
        return SimpleNamespace(problems=[], delivery=SimpleNamespace(
            version="pi-version", status="completed", decision="test"))

    result = worker.execute_job("pi-booklet", dependencies=make_dependencies(
        settings, redis_client, repository, storage, runtime))
    assert result["status"] == "completed"
    assert repository.job["index"]["version"] == "pi-version"
