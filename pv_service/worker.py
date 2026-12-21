"""Celery execution boundary for recoverable booklet extraction jobs."""

from __future__ import annotations

import asyncio
import atexit
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from celery import Celery, signals
from pydantic_settings import BaseSettings, SettingsConfigDict
from redis import Redis


TASK_NAME = "pv_service.worker.extract_booklet"
WORKING_STATUSES = frozenset({"recovering", "running", "validating", "correcting"})
TERMINAL_STATUSES = frozenset({
    "completed",
    "completed_with_unresolved",
    "incomplete",
    "failed",
    "cancelled",
})

_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
_MAIN_SOURCE = re.compile(r"main\.[A-Za-z0-9][A-Za-z0-9._-]*")
_REFERENCE_SOURCE = re.compile(r"ref([1-9][0-9]*)\.[A-Za-z0-9][A-Za-z0-9._-]*")
_COMPACT_PROGRESS_KEYS = ("coverage", "open_issues", "topology_summary")
_STATION_PROGRESS_KEYS = ("booklets", "station_phase", "booklet_id")
_URL_CREDENTIALS = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_NAMED_SECRET = re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*)[^\s,;]+")
_TASK_ID = re.compile(r"[0-9a-f]{32}")

logger = logging.getLogger(__name__)

_EXTEND_LOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_LOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class JobControlError(Exception):
    """The worker no longer has authority to continue the current attempt."""


class LeaseLost(JobControlError):
    """The Redis job lock expired, moved, or could not be verified."""


class AttemptLost(JobControlError):
    """MySQL rejected a write from the current attempt, for example after cancellation."""


class PermanentJobError(Exception):
    """A deterministic input error that another attempt cannot repair."""


class JobExecutionError(RuntimeError):
    """A sanitized retryable exception safe to place in broker logs and job data."""


class RetryableJobError(Exception):
    """Signals the Celery task to retry after local resources have been closed."""

    def __init__(self, error: JobExecutionError) -> None:
        super().__init__(str(error))
        self.error = error


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, value)


def _env_float(name: str, default: float, *, minimum: float = 0.01) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, value)


class _CelerySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PV_", env_file=".env", extra="ignore")

    redis_url: str = "redis://127.0.0.1:6379/0"
    celery_queue: str = "pv.extract"


def _redis_url() -> str:
    return _CelerySettings().redis_url


def _build_celery() -> Celery:
    settings = _CelerySettings()
    queue = settings.celery_queue or "pv.extract"
    redis_url = settings.redis_url
    app = Celery("pv_service", broker=redis_url, backend=redis_url)
    app.conf.update(
        task_default_queue=queue,
        task_routes={TASK_NAME: {"queue": queue}},
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        task_track_started=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        broker_connection_retry_on_startup=True,
        result_expires=86400,
        worker_redirect_stdouts=False,
    )
    return app


celery_app = _build_celery()


def lock_key(job_id: str) -> str:
    return f"pv:lock:job:{job_id}"


def cache_key(job_id: str, attempt: str) -> str:
    return f"pv:cache:job:{job_id}:{attempt}"


class RedisJobLease:
    """A compare-and-expire Redis lock whose loss is observable before every write."""

    def __init__(
        self,
        client: Any,
        job_id: str,
        *,
        token: str | None = None,
        ttl_seconds: float | None = None,
    ) -> None:
        self.client = client
        self.job_id = job_id
        self.key = lock_key(job_id)
        self.token = token or uuid4().hex
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else _env_float(
            "PV_JOB_LOCK_TTL_SECONDS", 300.0
        )
        self.ttl_ms = max(1, int(round(self.ttl_seconds * 1000)))
        self._acquired = False
        self._lost = threading.Event()
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None
        self._expires_at = 0.0

    def acquire(self) -> bool:
        if self._acquired:
            return not self._lost.is_set()
        acquired = bool(self.client.set(self.key, self.token, nx=True, px=self.ttl_ms))
        if not acquired:
            return False
        self._acquired = True
        self._expires_at = time.monotonic() + self.ttl_seconds
        self._watcher = threading.Thread(
            target=self._renew_loop,
            name=f"pv-lock-{self.job_id}",
            daemon=True,
        )
        self._watcher.start()
        return True

    def _extend(self) -> bool:
        return int(self.client.eval(_EXTEND_LOCK, 1, self.key, self.token, self.ttl_ms) or 0) == 1

    def _renew_loop(self) -> None:
        interval = max(0.02, min(self.ttl_seconds / 3.0, 30.0))
        while not self._stop.wait(interval):
            try:
                if not self._extend():
                    self._lost.set()
                    return
                self._expires_at = time.monotonic() + self.ttl_seconds
            except Exception:
                # A transient Redis error does not prove expiry while the old TTL is live.
                if time.monotonic() >= self._expires_at:
                    self._lost.set()
                    return

    def ensure_owned(self) -> None:
        if not self._acquired or self._lost.is_set():
            raise LeaseLost("The job lock is not owned")
        try:
            extended = self._extend()
        except Exception:
            self._lost.set()
            raise LeaseLost("The job lock could not be verified") from None
        if not extended:
            self._lost.set()
            raise LeaseLost("The job lock was lost")
        self._expires_at = time.monotonic() + self.ttl_seconds

    def release(self) -> None:
        self._stop.set()
        watcher = self._watcher
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(timeout=1.0)
        self._watcher = None
        if not self._acquired:
            return
        self._acquired = False
        try:
            self.client.eval(_RELEASE_LOCK, 1, self.key, self.token)
        except Exception:
            pass


def _validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid job id")
    return job_id


def _booklet_sources(
    inputs: Mapping[str, Any], *, station_job: Mapping[str, Any] | None = None,
    expected_job_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    if not isinstance(inputs, Mapping) or not inputs:
        raise PermanentJobError("Job inputs are missing")
    if station_job is not None:
        from pv_topology.contracts import validate_station_job

        try:
            station_job = validate_station_job(station_job, expected_job_id=expected_job_id)
        except ValueError as exc:
            raise PermanentJobError(str(exc)) from exc
        if len(station_job["booklets"]) != 1:
            raise PermanentJobError(
                "Multiple booklets require the station executor; the booklet worker accepts one booklet"
            )
        booklet = station_job["booklets"][0]
        source = booklet["source"]
        references = {
            f"ref{index}": name for index, name in enumerate(booklet["references"], start=1)
        }
        expected_names = {source, *references.values()}
        if set(inputs) != expected_names:
            raise PermanentJobError("Station job files do not match stored task inputs")
        return source, references

    names = list(inputs)
    if not all(isinstance(name, str) for name in names):
        raise PermanentJobError("Job input names must be strings")
    primary = [name for name in names if _MAIN_SOURCE.fullmatch(name)]
    if len(primary) != 1:
        raise PermanentJobError("Job must contain exactly one main drawing")

    references: list[tuple[int, str, str]] = []
    used: set[str] = set()
    for name in names:
        if name == primary[0]:
            continue
        match = _REFERENCE_SOURCE.fullmatch(name)
        if not match:
            raise PermanentJobError(f"Unsupported input name: {name!r}")
        number = int(match.group(1))
        role = f"ref{number}"
        if role in used:
            raise PermanentJobError(f"Duplicate reference role: {role}")
        used.add(role)
        references.append((number, role, name))

    references.sort(key=lambda item: item[0])
    return primary[0], {role: name for _, role, name in references}


def _job_root(settings: Any, job_id: str, *, create: bool = True) -> Path:
    base = Path(settings.work_root).expanduser().resolve()
    candidate = base / job_id
    if create:
        candidate.mkdir(parents=True, exist_ok=True)
    root = candidate.resolve()
    if root != candidate or root.parent != base:
        raise PermanentJobError("Job workspace escaped the configured work root")
    return root


def _secret_values(settings: Any) -> list[str]:
    values: list[str] = []
    for attribute in (
        "minio_secret_key",
        "vlm_api_key",
        "sandbox_key",
        "langfuse_secret_key",
    ):
        secret = getattr(settings, attribute, None)
        if secret is None:
            continue
        if hasattr(secret, "get_secret_value"):
            secret = secret.get_secret_value()
        if secret:
            values.append(str(secret))
    tokens = getattr(settings, "api_tokens", None)
    if isinstance(tokens, Mapping):
        values.extend(str(token) for token in tokens.values() if token)
    return sorted({value for value in values if value}, key=len, reverse=True)


def _safe_error(error: BaseException, settings: Any = None) -> str:
    validation_errors = getattr(error, "errors", None)
    if type(error).__name__ == "ValidationError" and callable(validation_errors):
        try:
            entries = validation_errors()
            details = []
            for entry in entries[:20]:
                location = ".".join(str(part) for part in entry.get("loc", ()))
                details.append(f"{location}: {entry.get('type', 'invalid')}")
            message = "; ".join(details) or "settings validation failed"
        except Exception:
            message = "settings validation failed"
    else:
        message = str(error)
    for secret in _secret_values(settings):
        message = message.replace(secret, "***")
    message = _URL_CREDENTIALS.sub(r"\1***@", message)
    message = _NAMED_SECRET.sub(r"\1***", message)
    message = " ".join(message.split())
    return f"{type(error).__name__}: {message[:500]}" if message else type(error).__name__


def _cache_progress(client: Any, job_id: str, attempt: str, status: str, data: dict[str, Any]) -> None:
    try:
        payload = json.dumps(
            {"job_id": job_id, "attempt": attempt, "status": status, "data": data},
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        client.set(
            cache_key(job_id, attempt),
            payload,
            ex=max(1, int(round(_env_float("PV_JOB_CACHE_TTL_SECONDS", 300.0)))),
        )
    except Exception:
        # Redis is the cache and queue transport; MySQL remains authoritative.
        pass


def _job_created_epoch(job: Mapping[str, Any]) -> float:
    value = job.get("created_at")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, datetime):
        created = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            created = datetime.fromisoformat(text)
        except ValueError:
            created = None
    else:
        created = None
    if created is None:
        return time.time()
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created.astimezone(timezone.utc).timestamp()


def _task_timeout_seconds(settings: Any) -> float:
    value = getattr(settings, "task_timeout_seconds", 3600)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 3600.0
    return float(value)


def _compact_progress(progress: Any, preview: Any) -> dict[str, Any]:
    if (
        not isinstance(progress, Mapping)
        or not isinstance(preview, Mapping)
        or preview.get("available") is not True
    ):
        return {}
    return {
        key: deepcopy(progress[key])
        for key in _COMPACT_PROGRESS_KEYS
        if key in progress
    }


class _ProgressPublisher:
    def __init__(
        self,
        *,
        repository: Any,
        storage: Any,
        lease: RedisJobLease,
        recovery_writer: Callable[[str], None],
        redis_client: Any,
        job_id: str,
        attempt: str,
        root: Path,
        preview: Mapping[str, Any] | None = None,
        progress: Mapping[str, Any] | None = None,
    ) -> None:
        self.repository = repository
        self.storage = storage
        self.recovery_writer = recovery_writer
        self.lease = lease
        self.redis_client = redis_client
        self.job_id = job_id
        self.attempt = attempt
        self.root = root
        self._preview = deepcopy(dict(preview)) if isinstance(preview, Mapping) else None
        self._compact_progress = _compact_progress(progress, self._preview)
        self._station = {key: deepcopy(progress[key]) for key in _STATION_PROGRESS_KEYS if progress and key in progress}
        self.last_status: str | None = None
        self._last_saved_status: str | None = None
        self._last_saved_data: dict[str, Any] | None = None
        self._last_saved_at = time.monotonic()
        self._save_interval = _env_float("PV_WORK_SAVE_INTERVAL_SECONDS", 15.0, minimum=0.1)

    def _should_save(self, status: str, payload: dict[str, Any]) -> bool:
        if "workspace_revision" in payload:
            return True
        if "booklets" in payload:
            return payload["phase"] in {"completed", "failed"}
        if "phase" in payload and not ("checkpoint" in payload or "coverage" in payload):
            return time.monotonic() - self._last_saved_at >= self._save_interval
        if status in {"recovering", "validating", "correcting"} and status != self._last_saved_status:
            return True
        if payload and payload != self._last_saved_data:
            return True
        return time.monotonic() - self._last_saved_at >= self._save_interval

    def _emit_progress(
        self,
        status: str,
        payload: Mapping[str, Any],
        *,
        preview: Mapping[str, Any] | None = None,
        compact: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if "booklets" in payload:
            self._station = {
                "booklets": deepcopy(payload["booklets"]),
                "station_phase": payload["phase"],
                "booklet_id": payload.get("booklet_id"),
            }
        data = {**self._station, **payload}
        state = self._preview if preview is None else preview
        if isinstance(state, Mapping) and state.get("available") is True:
            retained = self._compact_progress if compact is None else compact
            for key in _COMPACT_PROGRESS_KEYS:
                if key not in data and key in retained:
                    data[key] = deepcopy(retained[key])
        if state is not None:
            data["preview"] = deepcopy(dict(state))
        self.lease.ensure_owned()
        if not self.repository.progress(self.job_id, self.attempt, status, data):
            raise AttemptLost("The current attempt was cancelled or superseded")
        self.last_status = status
        _cache_progress(self.redis_client, self.job_id, self.attempt, status, data)
        return data

    def _remember_compact(self, payload: Mapping[str, Any]) -> None:
        if not isinstance(self._preview, Mapping) or self._preview.get("available") is not True:
            return
        for key in _COMPACT_PROGRESS_KEYS:
            if key in payload:
                self._compact_progress[key] = deepcopy(payload[key])

    def _record_saved(self, status: str, payload: Mapping[str, Any]) -> None:
        self._last_saved_status = status
        self._last_saved_data = deepcopy(dict(payload))
        self._last_saved_at = time.monotonic()

    def _save_work(self, *, preview_task_id: str | None = None, booklet_id: str | None = None) -> Any:
        scope = {"preview_booklet_id": booklet_id} if booklet_id is not None else {}
        return self.storage.save_work(
            self.job_id, self.root, preview_task_id=preview_task_id, recovery_writer=self.recovery_writer,
            **scope,
        )

    def _invalidate_preview(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        previous = self._preview or {}
        state: dict[str, Any] = {
            "available": False,
            "invalidated_at": now,
            "attempt": self.attempt,
        }
        first = previous.get("first_available_at")
        if isinstance(first, str) and first:
            state["first_available_at"] = first
        first_version = previous.get("first_version")
        if isinstance(first_version, str) and first_version:
            state["first_version"] = first_version
        self._preview = state
        self._compact_progress = {}

    def mark(self, status: str, data: Mapping[str, Any] | None = None, *, save: bool) -> None:
        if status not in WORKING_STATUSES:
            raise ValueError(f"Worker cannot publish status {status!r}")
        payload = dict(data or {})
        self._emit_progress(status, payload)
        self._remember_compact(payload)
        if save:
            self.lease.ensure_owned()
            self._save_work()
            self.lease.ensure_owned()
            self._record_saved(status, payload)

    def __call__(self, status: str, data: dict[str, Any]) -> None:
        if status not in WORKING_STATUSES:
            raise ValueError(f"Worker cannot publish status {status!r}")
        payload = dict(data or {})
        preview_task_id = payload.pop("preview_task_id", None)
        invalidated = payload.pop("preview_invalidated", False) is True
        if preview_task_id is not None and not isinstance(preview_task_id, str):
            raise ValueError("preview_task_id must be a string")

        if invalidated:
            save_work = self._should_save(status, payload)
            self._invalidate_preview()
            cleaned_payload = {
                key: value
                for key, value in payload.items()
                if key not in _COMPACT_PROGRESS_KEYS
            }
            self._emit_progress(status, cleaned_payload)
            if save_work:
                self.lease.ensure_owned()
                self._save_work()
                self.lease.ensure_owned()
                self._record_saved(status, payload)
            return

        if preview_task_id is None:
            self.mark(status, payload, save=self._should_save(status, payload))
            return

        # Guard cancellation and stale attempts without publishing details of an unsaved version.
        guard_payload = {
            key: value
            for key, value in payload.items()
            if key not in _COMPACT_PROGRESS_KEYS
        }
        self._emit_progress(status, guard_payload)
        self.lease.ensure_owned()
        index = self._save_work(preview_task_id=preview_task_id, booklet_id=payload.get("booklet_id"))
        self.lease.ensure_owned()
        if not isinstance(index, Mapping) or not index:
            raise RuntimeError("Storage returned an invalid preview index")
        now = datetime.now(timezone.utc).isoformat()
        previous = self._preview or {}
        first = previous.get("first_available_at", now)
        index_version = index["version"]
        first_version = previous.get("first_version", index_version)
        preview_state = {
            "available": True,
            "first_available_at": first,
            "available_at": now,
            "attempt": self.attempt,
            "task_id": preview_task_id,
            "version": index_version,
            "index": dict(index),
        }
        if isinstance(first_version, str) and first_version:
            preview_state["first_version"] = first_version
        compact = _compact_progress(payload, preview_state)
        # Commit the version pointer in SQL only while this attempt is still current.
        self._emit_progress(status, payload, preview=preview_state, compact=compact)
        self._preview = preview_state
        self._compact_progress = compact
        self._record_saved(status, payload)

    def persist(self, data: Mapping[str, Any] | None = None) -> None:
        self.mark(self.last_status or "running", data, save=True)

    def finish_data(self, data: Mapping[str, Any]) -> dict[str, Any]:
        payload = {**self._station, **data}
        if self._preview is not None:
            payload["preview"] = deepcopy(self._preview)
            for key, value in _compact_progress(self._compact_progress, self._preview).items():
                payload.setdefault(key, value)
        return payload


def _run_runtime(runtime: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    result = runtime(*args, **kwargs)
    if not inspect.isawaitable(result):
        return result
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(result)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(copy_context().run, asyncio.run, result).result()


def _summary(job_id: str, job: Mapping[str, Any] | None) -> dict[str, Any]:
    if job is None:
        return {"job_id": job_id, "status": "missing"}
    return {"job_id": job_id, "status": job.get("status", "unknown")}


def _job_summary(repository: Any, job_id: str) -> dict[str, Any]:
    try:
        return _summary(job_id, repository.get(job_id))
    except Exception:
        return {"job_id": job_id, "status": "unknown"}


def _stored_progress(repository: Any, job_id: str) -> dict[str, Any]:
    current = repository.get(job_id)
    progress = current.get("progress") if isinstance(current, Mapping) else None
    preview = progress.get("preview") if isinstance(progress, Mapping) else None
    station = {key: progress[key] for key in _STATION_PROGRESS_KEYS if progress and key in progress}
    if isinstance(preview, Mapping):
        return {
            **station,
            "preview": deepcopy(dict(preview)),
            **_compact_progress(progress, preview),
        }
    return station


def _finish_failed(
    *,
    repository: Any,
    job_id: str,
    attempt: str,
    safe_error: str,
    settings: Any,
    can_retry: bool,
) -> dict[str, Any]:
    """Close the current attempt as failed without overwriting a newer decision."""
    try:
        data = {"error": safe_error, "cleanup_pending": True, **_stored_progress(repository, job_id)}
        accepted = repository.finish(job_id, attempt, "failed", data, index=None)
    except Exception as exc:
        error = JobExecutionError(_safe_error(exc, settings))
        if can_retry:
            raise RetryableJobError(error) from None
        raise error from None
    if not accepted:
        return _job_summary(repository, job_id)
    return {"job_id": job_id, "status": "failed", "error": safe_error}


def _runtime_settings(settings: Any, job_started_at: float) -> Any:
    from .settings import ServiceSettings

    if isinstance(settings, ServiceSettings):
        return settings.model_copy(update={"job_started_at": job_started_at})
    return settings


def _timeout_problem(started_at: float, timeout_seconds: float, deadline: float) -> dict[str, Any]:
    return {
        "type": "task_timeout",
        "reason": "deadline_exceeded",
        "timeout_seconds": timeout_seconds,
        "started_at": datetime.fromtimestamp(started_at, tz=timezone.utc).isoformat(),
        "deadline_at": datetime.fromtimestamp(deadline, tz=timezone.utc).isoformat(),
        "detail": "Task exceeded its configured deadline. Any published preview is still available.",
    }


def _with_timeout_problem(problems: list[Any], timeout: dict[str, Any]) -> list[Any]:
    if any(isinstance(item, Mapping) and item.get("type") == "task_timeout" for item in problems):
        return list(problems)
    return [*problems, timeout]


def _finish_incomplete(
    publisher: _ProgressPublisher,
    problems: list[Any],
    *,
    save: bool,
) -> dict[str, Any]:
    if save:
        publisher.persist({"problems": problems, "problem_count": len(problems)})
    publisher.lease.ensure_owned()
    accepted = publisher.repository.finish(
        publisher.job_id,
        publisher.attempt,
        "incomplete",
        publisher.finish_data({"problems": problems, "cleanup_pending": True}),
        index=None,
    )
    if not accepted:
        return _job_summary(publisher.repository, publisher.job_id)
    return {"job_id": publisher.job_id, "status": "incomplete", "problem_count": len(problems)}


def _cleanup_terminal(storage, repository, lease, settings, job):
    import shutil

    job_id = job["id"]
    index = job.get("index")
    root = _job_root(settings, job_id, create=False)
    lease.ensure_owned()
    if index is not None:
        storage.cleanup_delivery(job_id, index)
    else:
        preview = job["progress"].get("preview") or {}
        storage.cleanup_unpublished(job_id, preview.get("index") if preview.get("available") else None)
    lease.ensure_owned()
    if root.is_dir():
        shutil.rmtree(root)
    lease.ensure_owned()
    repository.cleanup_complete(job_id, index["version"] if index else None)


def _run_claimed(
    *,
    job: Mapping[str, Any],
    settings: Any,
    repository: Any,
    storage: Any,
    lease: RedisJobLease,
    redis_client: Any,
    runtime: Callable[..., Any],
    job_id: str,
    attempt: str,
    can_retry: bool,
) -> dict[str, Any]:
    inputs = job.get("inputs")
    root = _job_root(settings, job_id)
    progress = job.get("progress") if isinstance(job.get("progress"), Mapping) else {}
    preview = progress.get("preview") if isinstance(progress.get("preview"), Mapping) else None
    previous = repository.recovery_point(job_id)

    def commit_point(digest):
        nonlocal previous
        lease.ensure_owned()
        if not repository.commit_recovery(job_id, attempt, previous, digest):
            raise AttemptLost("Recovery point no longer belongs to this attempt")
        previous = digest

    publisher = _ProgressPublisher(
        recovery_writer=commit_point,
        repository=repository,
        storage=storage,
        lease=lease,
        redis_client=redis_client,
        job_id=job_id,
        attempt=attempt,
        root=root,
        preview=preview,
        progress=progress,
    )
    started_at = _job_created_epoch(job)
    timeout_seconds = _task_timeout_seconds(settings)
    deadline = started_at + timeout_seconds

    def expired() -> bool:
        return time.time() >= deadline

    def timeout() -> dict[str, Any]:
        return _timeout_problem(started_at, timeout_seconds, deadline)

    publisher.mark("recovering", {"resumed": bool(job.get("progress"))}, save=False)
    if expired():
        return _finish_incomplete(publisher, [timeout()], save=False)
    try:
        input_document = storage.restore(job_id, inputs, root, recovery_digest=previous)
    except ValueError as exc:
        raise PermanentJobError(_safe_error(exc, settings)) from None
    station_job = input_document.get("station_job") if isinstance(input_document, Mapping) else None
    if station_job is not None:
        from pv_topology.contracts import validate_station_job

        try:
            station_job = validate_station_job(station_job, expected_job_id=job_id)
        except ValueError as exc:
            raise PermanentJobError(str(exc)) from exc
    if station_job is None or len(station_job["booklets"]) == 1:
        source, references = _booklet_sources(inputs, station_job=station_job, expected_job_id=job_id)
    else:
        source, references = None, {}
    if expired():
        return _finish_incomplete(publisher, [timeout()], save=True)
    publisher.mark("running", {}, save=False)

    runtime_settings = _runtime_settings(settings, started_at)

    def call_budget(previous, **reservation):
        lease.ensure_owned()
        calls = repository.call_budget(job_id, attempt, previous, **reservation)
        if calls is None:
            raise AttemptLost("Attempt no longer owns the call budget")
        return calls

    from pv_agent.budget import CALL_LEDGER

    checkpointer = storage.checkpointer()
    token = CALL_LEDGER.set(call_budget)
    try:
        if station_job is not None and len(station_job["booklets"]) > 1:
            from pv_agent.station_runtime import run_station

            review = _run_runtime(
                run_station,
                root,
                station_job,
                runtime_settings,
                job.get("expected"),
                job_id,
                checkpointer,
                publisher,
                booklet_runtime=runtime,
                freeze_after_delivery=False,
            )
        else:
            review = _run_runtime(
                runtime,
                root,
                source,
                references,
                runtime_settings,
                job.get("expected"),
                job_id,
                checkpointer,
                publisher,
            )
    except TimeoutError:
        if expired():
            return _finish_incomplete(publisher, [timeout()], save=True)
        raise
    finally:
        CALL_LEDGER.reset(token)
    if expired():
        review_problems = list(getattr(review, "problems", None) or []) if review is not None else []
        return _finish_incomplete(publisher, _with_timeout_problem(review_problems, timeout()), save=True)
    if review is None:
        raise PermanentJobError("The runtime returned no review")
    problems = list(getattr(review, "problems", None) or [])
    delivery = getattr(review, "delivery", None)

    if delivery is None:
        return _finish_incomplete(publisher, problems, save=True)

    status = getattr(delivery, "status", None)
    version = getattr(delivery, "version", None)
    if status not in {"completed", "completed_with_unresolved"} or not version:
        raise PermanentJobError("The runtime returned an invalid delivery version")

    publisher.mark("validating", {"problem_count": len(problems)}, save=True)
    if expired():
        return _finish_incomplete(publisher, _with_timeout_problem(problems, timeout()), save=False)
    lease.ensure_owned()
    index = storage.publish(job_id, delivery)
    if (index["schema_version"], index["status"], index["version"]) != ("2.0", status, version):
        raise RuntimeError("Publication index differs from the accepted delivery")
    if expired():
        return _finish_incomplete(publisher, _with_timeout_problem(problems, timeout()), save=False)
    lease.ensure_owned()
    final = publisher.finish_data({})
    preview = final.get("preview", {})
    progress = {key: final[key] for key in _STATION_PROGRESS_KEYS if key in final}
    progress.update(version=version, cleanup_pending=True,
                    preview={"available": False, **{k: preview[k] for k in
                             ("first_available_at", "first_version") if k in preview}})
    accepted = repository.finish(
        job_id,
        attempt,
        status,
        progress,
        index=index,
    )
    if not accepted:
        return _job_summary(repository, job_id)
    return {"job_id": job_id, "status": status, "version": version}


def _run_claimed_guarded(
    *,
    job: Mapping[str, Any],
    settings: Any,
    repository: Any,
    storage: Any,
    lease: RedisJobLease,
    redis_client: Any,
    runtime: Callable[..., Any],
    job_id: str,
    attempt: str,
    can_retry: bool,
) -> dict[str, Any]:
    try:
        return _run_claimed(
            job=job,
            settings=settings,
            repository=repository,
            storage=storage,
            lease=lease,
            redis_client=redis_client,
            runtime=runtime,
            job_id=job_id,
            attempt=attempt,
            can_retry=can_retry,
        )
    except RetryableJobError:
        raise
    except AttemptLost:
        return _job_summary(repository, job_id)
    except LeaseLost:
        current = _job_summary(repository, job_id)
        if current.get("status") in TERMINAL_STATUSES:
            return current
        if can_retry:
            raise RetryableJobError(JobExecutionError("job lock was lost")) from None
        return _finish_failed(
            repository=repository,
            job_id=job_id,
            attempt=attempt,
            safe_error=_safe_error(LeaseLost("The job lock was lost"), settings),
            settings=settings,
            can_retry=False,
        )
    except (PermanentJobError, TypeError, KeyError, ValueError) as exc:
        safe_error = _safe_error(exc, settings)
        return _finish_failed(
            repository=repository,
            job_id=job_id,
            attempt=attempt,
            safe_error=safe_error,
            settings=settings,
            can_retry=can_retry,
        )
    except Exception as exc:
        safe_error = _safe_error(exc, settings)
        current = _job_summary(repository, job_id)
        if current.get("status") in TERMINAL_STATUSES:
            return current
        if can_retry:
            raise RetryableJobError(JobExecutionError(safe_error)) from None
        return _finish_failed(
            repository=repository,
            job_id=job_id,
            attempt=attempt,
            safe_error=safe_error,
            settings=settings,
            can_retry=False,
        )


@dataclass(frozen=True)
class WorkerDependencies:
    settings_factory: Callable[[], Any]
    repository_factory: Callable[[Any], Any]
    storage_factory: Callable[[Any], Any]
    runtime: Callable[..., Any]
    redis_factory: Callable[[str], Any]


def _load_settings() -> Any:
    from pv_service.settings import ServiceSettings

    return ServiceSettings()


_repository_lock = threading.Lock()
_repository = None
_repository_pid = None


@signals.worker_process_shutdown.connect
@signals.worker_shutdown.connect
@atexit.register
def _close_repository(**kwargs: Any) -> None:
    global _repository
    with _repository_lock:
        if _repository is not None:
            if _repository_pid == os.getpid():
                _repository.close()
            _repository = None


def _load_repository(settings: Any) -> Any:
    """Keep the SQL pool local to a worker process, including celery prefork workers."""
    global _repository, _repository_pid
    from pv_service.database import Repository

    with _repository_lock:
        pid = os.getpid()
        if _repository is not None and pid != _repository_pid:
            _repository.engine.dispose(close=False)
            _repository = None
        if _repository is not None and _repository.database_url != str(settings.database_url):
            _repository.close()
            _repository = None
        if _repository is None:
            _repository = Repository(settings)
            _repository_pid = pid
        return _repository


def _load_storage(settings: Any) -> Any:
    from pv_service.storage import Storage

    return Storage(settings)


def _load_runtime(*args: Any, **kwargs: Any) -> Any:
    from pv_agent.runtime import run_booklet

    kwargs.setdefault("freeze_after_delivery", False)
    return run_booklet(*args, **kwargs)


def _redis_client(url: str) -> Any:
    return Redis.from_url(url, decode_responses=True)


DEFAULT_DEPENDENCIES = WorkerDependencies(
    settings_factory=_load_settings,
    repository_factory=_load_repository,
    storage_factory=_load_storage,
    runtime=_load_runtime,
    redis_factory=_redis_client,
)


def execute_job(
    job_id: str,
    *,
    can_retry: bool = True,
    dependencies: WorkerDependencies | None = None,
) -> dict[str, Any]:
    """Execute one job attempt while holding the Redis lock through all writes."""
    _validate_job_id(job_id)
    deps = dependencies or DEFAULT_DEPENDENCIES
    storage = None
    lease = None
    redis_client = None
    try:
        try:
            settings = deps.settings_factory()
        except Exception as exc:
            raise JobExecutionError(_safe_error(exc)) from None

        try:
            redis_client = deps.redis_factory(settings.redis_url)
            repository = deps.repository_factory(settings)
            lease = RedisJobLease(
                redis_client,
                job_id,
                ttl_seconds=_env_float("PV_JOB_LOCK_TTL_SECONDS", 300.0),
            )
            attempt = uuid4().hex
            if not lease.acquire():
                raise RetryableJobError(JobExecutionError("job lock is busy"))
            job = repository.claim(job_id, attempt)
            if job is None:
                current = repository.get(job_id)
                if (current and current["status"] in TERMINAL_STATUSES
                        and (current.get("progress") or {}).get("cleanup_pending")):
                    storage = deps.storage_factory(settings)
                    _cleanup_terminal(storage, repository, lease, settings, current)
                return _summary(job_id, current)
        except RetryableJobError:
            raise
        except Exception as exc:
            safe_error = _safe_error(exc, settings)
            raise RetryableJobError(JobExecutionError(safe_error)) from None

        try:
            storage = deps.storage_factory(settings)
        except Exception as exc:
            safe_error = _safe_error(exc, settings)
            if can_retry:
                raise RetryableJobError(JobExecutionError(safe_error)) from None
            return _finish_failed(
                repository=repository,
                job_id=job_id,
                attempt=attempt,
                safe_error=safe_error,
                settings=settings,
                can_retry=False,
            )

        result = _run_claimed_guarded(
            job=job,
            settings=settings,
            repository=repository,
            storage=storage,
            lease=lease,
            redis_client=redis_client,
            runtime=deps.runtime,
            job_id=job_id,
            attempt=attempt,
            can_retry=can_retry,
        )
        if result["status"] in TERMINAL_STATUSES:
            try:
                current = repository.get(job_id)
                if current["progress"].get("cleanup_pending"):
                    _cleanup_terminal(storage, repository, lease, settings, current)
            except LeaseLost:
                if can_retry:
                    raise RetryableJobError(JobExecutionError("job lock lost before cleanup")) from None
            except Exception as exc:
                raise RetryableJobError(JobExecutionError(_safe_error(exc, settings))) from None
        return result
    finally:
        if storage is not None:
            try:
                storage.close()
            except Exception:
                pass
        if lease is not None:
            lease.release()
        if redis_client is not None:
            try:
                redis_client.close()
            except Exception:
                pass


def _max_retries() -> int:
    return _env_int("PV_JOB_MAX_RETRIES", 3, minimum=0)


def _retry_delay(retries: int) -> int:
    base = _env_float("PV_JOB_RETRY_BASE_SECONDS", 2.0, minimum=0.1)
    return max(1, int(round(min(base * (2 ** retries), 60.0))))


@celery_app.task(
    bind=True,
    name=TASK_NAME,
    acks_late=True,
    reject_on_worker_lost=True,
)
def extract_booklet(self: Any, job_id: str) -> dict[str, Any]:
    """Run or resume one booklet job. API routes enqueue this task with ``delay(job_id)``."""
    retries = int(getattr(self.request, "retries", 0) or 0)
    max_retries = _max_retries()
    try:
        return execute_job(job_id, can_retry=retries < max_retries)
    except RetryableJobError as exc:
        if retries < max_retries:
            return self.retry(
                exc=exc.error,
                countdown=_retry_delay(retries),
                max_retries=max_retries,
            )
        raise exc.error from None


__all__ = [
    "AttemptLost",
    "DEFAULT_DEPENDENCIES",
    "JobControlError",
    "JobExecutionError",
    "LeaseLost",
    "RedisJobLease",
    "RetryableJobError",
    "TASK_NAME",
    "WorkerDependencies",
    "cache_key",
    "celery_app",
    "execute_job",
    "extract_booklet",
    "lock_key",
]
