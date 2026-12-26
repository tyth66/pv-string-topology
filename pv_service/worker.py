"""Celery execution boundary for recoverable booklet extraction jobs."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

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
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable, Coroutine, Mapping, cast
from uuid import uuid4

from celery import Celery, signals
from pydantic_settings import BaseSettings, SettingsConfigDict
from redis import Redis

from .boundary import (
    API_BOUNDARY_ERRORS, CLOSE_BOUNDARY_ERRORS, REDIS_BOUNDARY_ERRORS, SERVICE_BOUNDARY_ERRORS,
)
from .errors import AttemptLost, JobControlError, LeaseLost, error_category
from .protocols import CleanupRepository, CleanupStorage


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


class PermanentJobError(Exception):
    """A deterministic input error that another attempt cannot repair."""


class JobExecutionError(RuntimeError):
    """A sanitized retryable exception safe to place in broker logs and job data."""


class RetryableJobError(Exception):
    """Signals the Celery task to retry after local resources have been closed."""

    def __init__(self, error: JobExecutionError) -> None:
        super().__init__(str(error))
        self.error = error


_WORKER_RUNTIME_ERRORS = API_BOUNDARY_ERRORS + (JobControlError, PermanentJobError, RetryableJobError)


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

    @boundary_adapter
    def _renew_loop(self) -> None:
        interval = max(0.02, min(self.ttl_seconds / 3.0, 30.0))
        while not self._stop.wait(interval):
            try:
                if not self._extend():
                    self._lost.set()
                    return
                self._expires_at = time.monotonic() + self.ttl_seconds
            except REDIS_BOUNDARY_ERRORS:
                # A transient Redis error does not prove expiry while the old TTL is live.
                if time.monotonic() >= self._expires_at:
                    self._lost.set()
                    return

    def ensure_owned(self) -> None:
        if not self._acquired or self._lost.is_set():
            raise LeaseLost("The job lock is not owned")
        try:
            extended = self._extend()
        except REDIS_BOUNDARY_ERRORS:
            self._lost.set()
            raise LeaseLost("The job lock could not be verified") from None
        if not extended:
            self._lost.set()
            raise LeaseLost("The job lock was lost")
        self._expires_at = time.monotonic() + self.ttl_seconds

    @boundary_adapter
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
        except REDIS_BOUNDARY_ERRORS as error:
            logger.debug("Could not release job lock %s: %s", self.job_id, type(error).__name__)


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
        from pv_topology.contracts.station_job import station_drawings, validate_station_job

        try:
            station_job = validate_station_job(station_job, expected_job_id=expected_job_id)
        except ValueError as exc:
            raise PermanentJobError(str(exc)) from exc
        booklet = station_drawings(station_job)
        source = booklet["source"]
        station_references = {
            f"ref{index}": name for index, name in enumerate(booklet["references"], start=1)
        }
        expected_names = {source, *station_references.values()}
        if set(inputs) != expected_names:
            raise PermanentJobError("Station job files do not match stored task inputs")
        return source, station_references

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


@boundary_adapter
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
        except (TypeError, ValueError, KeyError, AttributeError, RuntimeError):
            message = "settings validation failed"
    else:
        message = str(error)
    for secret in _secret_values(settings):
        message = message.replace(secret, "***")
    message = _URL_CREDENTIALS.sub(r"\1***@", message)
    message = _NAMED_SECRET.sub(r"\1***", message)
    message = " ".join(message.split())
    return f"{type(error).__name__}: {message[:500]}" if message else type(error).__name__


@boundary_adapter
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
    except REDIS_BOUNDARY_ERRORS as error:
        # Redis is the cache and queue transport; MySQL remains authoritative.
        logger.warning("Could not cache progress for %s: %s", job_id, type(error).__name__)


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


def _recovery_max_attempts(settings: Any) -> int:
    value = getattr(settings, "recovery_max_attempts", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _recovery_delay_seconds(settings: Any) -> float:
    value = getattr(settings, "recovery_delay_seconds", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0.0
    return float(value)


def _epoch_seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if value >= 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).timestamp()
    return None


def _recovery_state(progress: Mapping[str, Any]) -> tuple[int, float | None, dict[str, Any] | None]:
    recovery = progress.get("recovery")
    if not isinstance(recovery, Mapping):
        return 0, None, None
    attempts = recovery.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        return 0, None, None
    return attempts, _epoch_seconds(recovery.get("started_at")), dict(recovery)


_PERMANENT_RECOVERY_PROBLEMS = frozenset({
    "source_changed", "missing_task", "invalid_task", "invalid_input",
})


def _recovery_blocked(problems: list[Any]) -> bool:
    for problem in problems:
        if not isinstance(problem, Mapping):
            continue
        if problem.get("retryable") is False:
            return True
        if problem.get("type") in _PERMANENT_RECOVERY_PROBLEMS:
            return True
    return False


def _recoverable_incomplete(problems: list[Any]) -> bool:
    if _recovery_blocked(problems):
        return False
    return any(
        isinstance(problem, Mapping) and problem.get("retryable") is True
        for problem in problems
    )


def _recovery_reason(problems: list[Any]) -> str:
    for problem in problems:
        if isinstance(problem, Mapping) and problem.get("retryable") is True:
            return str(problem.get("type") or "retryable_failure")
    return "incomplete"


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
        recovery_writer: Callable[[str, dict | None], None],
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
        self._lineage = {
            key: deepcopy(progress[key])
            for key in ("revision", "revision_finding")
            if progress and key in progress
        }
        self.publication = progress.get("publication") if progress else None
        self._context = {
            key: deepcopy(progress[key])
            for key in ("acceptance", "recovery", "problems")
            if progress and key in progress
        }
        self.last_status: str | None = None
        self._last_saved_status: str | None = None
        self._last_saved_data: dict[str, Any] | None = None
        self._last_saved_at = time.monotonic()
        self._dirty = False
        self._last_revision: int | None = None
        self._save_interval = _env_float("PV_WORK_SAVE_INTERVAL_SECONDS", 15.0, minimum=0.1)

    def _should_save(self, status: str, payload: dict[str, Any]) -> bool:
        if "workspace_revision" in payload:
            revision = payload["workspace_revision"]
            if revision != self._last_revision:
                self._last_revision = revision
                self._dirty = True
            if set(payload) - {"workspace_revision", "booklet_id"}:
                return True
            return self._dirty and time.monotonic() - self._last_saved_at >= self._save_interval
        if "booklets" in payload:
            return payload["phase"] in {"completed", "failed"}
        if "phase" in payload and not ("checkpoint" in payload or "coverage" in payload):
            return self._dirty and time.monotonic() - self._last_saved_at >= self._save_interval
        if status == "validating" and status != self._last_saved_status:
            return True
        if payload and payload != self._last_saved_data:
            return True
        return self._dirty and time.monotonic() - self._last_saved_at >= self._save_interval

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
        for key in ("acceptance", "recovery", "problems"):
            if key in payload:
                self._context[key] = deepcopy(payload[key])
        data = {**self._lineage, **self._station, **self._context, **payload}
        if self.publication is not None:
            data["publication"] = self.publication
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
        self._dirty = False
        if "workspace_revision" in payload:
            self._last_revision = payload["workspace_revision"]

    def _save_work(
        self, *, preview_task_id: str | None = None, booklet_id: str | None = None, publication: dict | None = None,
    ) -> Any:
        scope = {"preview_booklet_id": booklet_id} if booklet_id is not None else {}
        return self.storage.save_work(
            self.job_id, self.root, preview_task_id=preview_task_id,
            recovery_writer=lambda digest: self.recovery_writer(digest, publication),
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

    def clear_problems(self) -> None:
        self._context.pop("acceptance", None)
        self._context.pop("problems", None)

    def mark(self, status: str, data: Mapping[str, Any] | None = None, *, save: bool) -> None:
        if status not in WORKING_STATUSES:
            raise ValueError(f"Worker cannot publish status {status!r}")
        payload = dict(data or {})
        publication = payload.pop("publication", None)
        if publication is not None or payload.get("checkpoint") == "pi_turn":
            # Announce a completed turn or publication only after the recovery CAS.
            self.lease.ensure_owned()
            self._save_work(publication=publication)
            self._record_saved(status, payload)
            if publication is not None:
                self.publication = publication
            save = False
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
            self._invalidate_preview()
            cleaned_payload = {
                key: value
                for key, value in payload.items()
                if key not in _COMPACT_PROGRESS_KEYS
            }
            self._emit_progress(status, cleaned_payload)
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
        payload = {**self._lineage, **self._station, **data}
        if self._preview is not None:
            payload["preview"] = deepcopy(self._preview)
            for key, value in _compact_progress(self._compact_progress, self._preview).items():
                payload.setdefault(key, value)
        return payload


def _run_runtime(runtime: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    result = runtime(*args, **kwargs)
    if not inspect.isawaitable(result):
        return result
    awaitable = cast(Coroutine[Any, Any, Any], result)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)

    def run_awaitable() -> Any:
        return asyncio.run(awaitable)

    context = copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(context.run, run_awaitable).result()


def _summary(job_id: str, job: Mapping[str, Any] | None) -> dict[str, Any]:
    if job is None:
        return {"job_id": job_id, "status": "missing"}
    return {"job_id": job_id, "status": job.get("status", "unknown")}


@boundary_adapter
def _job_summary(repository: Any, job_id: str) -> dict[str, Any]:
    try:
        return _summary(job_id, repository.get(job_id))
    except SERVICE_BOUNDARY_ERRORS as error:
        logger.warning("Could not read job summary for %s: %s", job_id, type(error).__name__)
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
    except SERVICE_BOUNDARY_ERRORS as exc:
        error = JobExecutionError(_safe_error(exc, settings))
        if can_retry:
            raise RetryableJobError(error) from None
        raise error from None
    if not accepted:
        return _job_summary(repository, job_id)
    return {"job_id": job_id, "status": "failed", "error": safe_error}


def _runtime_settings(
    settings: Any,
    job_started_at: float,
    *,
    revision_finding: Mapping[str, Any] | None = None,
    recovery_round: int = 0,
) -> Any:
    from .settings import ServiceSettings

    if isinstance(settings, ServiceSettings):
        update: dict[str, Any] = {
            "job_started_at": job_started_at,
            "recovery_round": recovery_round,
        }
        if revision_finding is not None:
            update["revision_finding"] = dict(revision_finding)
        return settings.model_copy(update=update)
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
    recovery: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"problems": problems, "problem_count": len(problems)}
    if recovery is not None:
        payload["recovery"] = dict(recovery)
    if save:
        publisher.persist(payload)
    publisher.lease.ensure_owned()
    data: dict[str, Any] = {"problems": problems, "cleanup_pending": True}
    if recovery is not None:
        data["recovery"] = dict(recovery)
    accepted = publisher.repository.finish(
        publisher.job_id,
        publisher.attempt,
        "incomplete",
        publisher.finish_data(data),
        index=None,
    )
    if not accepted:
        return _job_summary(publisher.repository, publisher.job_id)
    return {"job_id": publisher.job_id, "status": "incomplete", "problem_count": len(problems)}


def _cleanup_terminal(storage: CleanupStorage, repository: CleanupRepository, lease, settings, job):
    job_id = job["id"]
    index = job.get("index")
    if index and index.get("schema_version") == "association-1":
        index = None  # The published mapping lives in SQL, outside the drawing workspace.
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
    base = Path(settings.work_root).expanduser().resolve()
    for prefix in (f".{job_id}.old-", f".{job_id}.restore-"):
        for path in base.glob(prefix + "*"):
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
    lease.ensure_owned()
    repository.cleanup_complete(job_id, index["version"] if index else None)


@boundary_adapter
def _defer_cleanup(repository: CleanupRepository, job_id: str) -> None:
    try:
        repository.defer_cleanup(job_id)
    except AttributeError:
        raise
    except SERVICE_BOUNDARY_ERRORS as exc:
        logger.warning("Could not defer cleanup for %s: %s", job_id, type(exc).__name__)


@boundary_adapter
def _cleanup_pending_inputs(storage: CleanupStorage, *, limit: int = 50) -> dict[str, Any]:
    try:
        report = storage.cleanup_pending_inputs(limit=limit)
    except AttributeError:
        raise
    except SERVICE_BOUNDARY_ERRORS as exc:
        return {"scanned": 0, "cleaned": [], "failed": [{"job_id": None, "error": type(exc).__name__}]}
    if not isinstance(report, Mapping):
        return {"scanned": 0, "cleaned": [], "failed": [{"job_id": None, "error": "invalid report"}]}
    return {
        "scanned": int(report.get("scanned") or 0),
        "cleaned": list(report.get("cleaned") or []),
        "failed": list(report.get("failed") or []),
    }


@boundary_adapter
def _abort_unclaimed(repository: CleanupRepository, job_id: str, settings: Any) -> bool:
    try:
        return bool(repository.abort_unclaimed(job_id, "worker_claim_failed"))
    except AttributeError:
        raise
    except SERVICE_BOUNDARY_ERRORS as exc:
        logger.warning("Could not fail unclaimed job %s: %s", job_id, _safe_error(exc, settings))
        return False


@boundary_adapter
def _cleanup_pending_jobs(
    settings: Any,
    repository: CleanupRepository,
    redis_client: Any,
    dependencies: "WorkerDependencies",
    *,
    limit: int = 20,
    exclude: str | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {"scanned": 0, "cleaned": [], "failed": []}
    try:
        candidates = repository.pending_cleanups(limit=limit + (1 if exclude is not None else 0))
    except AttributeError:
        raise
    except SERVICE_BOUNDARY_ERRORS as exc:
        report["failed"].append({"job_id": None, "error": _safe_error(exc, settings)})
        return report
    report["scanned"] = len(candidates)
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        job_id = candidate.get("id")
        if not isinstance(job_id, str) or job_id == exclude:
            continue
        lease = None
        storage = None
        try:
            lease = RedisJobLease(
                redis_client,
                job_id,
                ttl_seconds=_env_float("PV_JOB_LOCK_TTL_SECONDS", 300.0),
            )
            if not lease.acquire():
                continue
            current = repository.get(job_id)
            if (not isinstance(current, Mapping) or current.get("status") not in TERMINAL_STATUSES
                    or (current.get("progress") or {}).get("cleanup_pending") is not True):
                continue
            storage = dependencies.storage_factory(settings)
            _cleanup_terminal(storage, repository, lease, settings, current)
            updated = repository.get(job_id)
            if (isinstance(updated, Mapping)
                    and not (updated.get("progress") or {}).get("cleanup_pending")):
                report["cleaned"].append(job_id)
            else:
                report["failed"].append({"job_id": job_id, "error": "cleanup_pending"})
                _defer_cleanup(repository, job_id)
        except SERVICE_BOUNDARY_ERRORS as exc:
            report["failed"].append({"job_id": job_id, "error": _safe_error(exc, settings),
                                     "error_category": error_category(exc)})
            _defer_cleanup(repository, job_id)
        finally:
            if storage is not None:
                try:
                    storage.close()
                except CLOSE_BOUNDARY_ERRORS as error:
                    logger.debug("Could not close storage: %s", type(error).__name__)
            if lease is not None:
                lease.release()
    return report


@boundary_adapter
def sweep_pending_cleanups(*, dependencies: "WorkerDependencies" | None = None, limit: int = 20) -> dict[str, Any]:
    """Best-effort compensation pass for terminal jobs whose cleanup previously failed."""
    deps = dependencies or DEFAULT_DEPENDENCIES
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    settings = deps.settings_factory()
    repository = deps.repository_factory(settings)
    redis_client = deps.redis_factory(settings.redis_url)
    try:
        jobs = _cleanup_pending_jobs(settings, repository, redis_client, deps, limit=limit)
        storage = None
        try:
            storage = deps.storage_factory(settings)
            inputs = _cleanup_pending_inputs(storage, limit=limit)
        except AttributeError:
            raise
        except SERVICE_BOUNDARY_ERRORS as exc:
            inputs = {"scanned": 0, "cleaned": [], "failed": [
                {"job_id": None, "error": type(exc).__name__, "error_category": error_category(exc)}
            ]}
        finally:
            if storage is not None:
                try:
                    storage.close()
                except CLOSE_BOUNDARY_ERRORS as error:
                    logger.debug("Could not close storage: %s", type(error).__name__)
        return {
            "scanned": jobs["scanned"] + inputs["scanned"],
            "cleaned": list(dict.fromkeys([*jobs["cleaned"], *inputs["cleaned"]])),
            "failed": [*jobs["failed"], *inputs["failed"]],
            "inputs": inputs,
        }
    finally:
        try:
            redis_client.close()
        except REDIS_BOUNDARY_ERRORS as error:
            logger.debug("Could not close Redis client: %s", type(error).__name__)


class _BatchedCallBudget:
    """Coalesce service call reservations into bounded fenced database batches."""

    _BATCH_SIZE = 8
    _FLUSH_SECONDS = 0.5

    def __init__(self, repository: Any, job_id: str, attempt: str) -> None:
        self.repository = repository
        self.job_id = job_id
        self.attempt = attempt
        self._lock = threading.Lock()
        self._base: dict[str, dict[str, int]] | None = None
        self._pending = {
            "lead": {"model_calls": 0, "tool_calls": 0},
            "subagent": {"model_calls": 0, "tool_calls": 0},
        }
        self._last_flush = time.monotonic()

    def _pending_total(self) -> int:
        return sum(count for counters in self._pending.values() for count in counters.values())

    def _projected(self) -> dict[str, dict[str, int]]:
        if self._base is None:
            raise RuntimeError("Call budget ledger has not been reconciled")
        projected = deepcopy(self._base)
        for role, counters in self._pending.items():
            for counter, count in counters.items():
                projected[role][counter] += count
        return projected

    def _flush_locked(self) -> dict[str, dict[str, int]] | None:
        if self._base is None:
            return None
        if not self._pending_total():
            return deepcopy(self._base)
        calls = self.repository.call_budget_batch(
            self.job_id, self.attempt, self._base, deepcopy(self._pending)
        )
        if calls is None:
            raise AttemptLost("Attempt no longer owns the call budget")
        self._base = deepcopy(calls)
        self._pending = {
            "lead": {"model_calls": 0, "tool_calls": 0},
            "subagent": {"model_calls": 0, "tool_calls": 0},
        }
        self._last_flush = time.monotonic()
        return deepcopy(calls)

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()

    def reserve(self, previous, *, role=None, counter=None):
        """Fence each live Pi operation before execution, including the last call before a crash."""
        with self._lock:
            calls = self.repository.call_budget(self.job_id, self.attempt, previous, role=role, counter=counter)
            if calls is None:
                raise AttemptLost("Attempt no longer owns the call budget")
            self._base = calls
            return calls

    def spent(self) -> dict[str, int]:
        with self._lock:
            return {k: sum(row[k] for row in (self._base or {}).values()) for k in self._pending["lead"]}

    def __call__(
        self,
        previous: dict[str, dict[str, int]],
        *,
        role: str | None = None,
        counter: str | None = None,
    ) -> dict[str, dict[str, int]]:
        with self._lock:
            if role is None:
                self._flush_locked()
                calls = self.repository.call_budget(self.job_id, self.attempt, previous)
                if calls is None:
                    raise AttemptLost("Attempt no longer owns the call budget")
                self._base = deepcopy(calls)
                self._last_flush = time.monotonic()
                return deepcopy(calls)
            if self._base is None:
                self._base = deepcopy(previous)
            if self._projected() != previous:
                raise RuntimeError("Concurrent task budget reservation")
            if role not in self._pending or counter not in self._pending[role]:
                raise ValueError("Unknown call budget reservation")
            self._pending[role][counter] += 1
            if self._pending_total() >= self._BATCH_SIZE or (
                time.monotonic() - self._last_flush >= self._FLUSH_SECONDS
            ):
                flushed = self._flush_locked()
                if flushed is None:
                    raise RuntimeError("Call budget ledger has no base state")
                return flushed
            return self._projected()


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
    association_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    association_investigator: Callable[[Any], Mapping[str, Any] | None] | None = None,
    job_enqueue: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    inputs = job.get("inputs")
    if not isinstance(inputs, Mapping):
        raise PermanentJobError("Job inputs are missing or invalid")
    if inputs.get("kind") == "association":
        from .association import run_association

        return run_association(
            job_id,
            attempt,
            repository=repository,
            storage=storage,
            job=job,
            lease=lease,
            fetch_provider=association_fetcher,
            investigator=association_investigator,
            revision_enqueue=job_enqueue,
        )
    policy = job.get("call_policy")
    if policy is not None:
        settings = settings.model_copy(update=policy)
    root = _job_root(settings, job_id)
    raw_progress = job.get("progress")
    progress: Mapping[str, Any] = raw_progress if isinstance(raw_progress, Mapping) else {}
    raw_preview = progress.get("preview")
    preview = raw_preview if isinstance(raw_preview, Mapping) else None
    previous = repository.recovery_point(job_id)

    call_budget: Any = _BatchedCallBudget(repository, job_id, attempt)

    def commit_point(digest, publication):
        nonlocal previous
        lease.ensure_owned()
        call_budget.flush()
        if not repository.commit_recovery(job_id, attempt, previous, digest, publication=publication):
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
    recovery_used, recovery_started_at, existing_recovery = _recovery_state(progress)
    started_at = (recovery_started_at if recovery_started_at is not None else _job_created_epoch(job))
    timeout_seconds = _task_timeout_seconds(settings)
    deadline = started_at + timeout_seconds
    recovery_max = _recovery_max_attempts(settings)
    final_deadline = _job_created_epoch(job) + timeout_seconds * (1 + recovery_max) if policy else float("inf")
    deadline = min(deadline, final_deadline)
    recovery_delay = _recovery_delay_seconds(settings)

    def publication_start() -> float | None:
        if publisher.publication is None:
            return None
        accepted_at = publisher.publication["accepted_at"]
        if started_at <= accepted_at < deadline and accepted_at <= time.time():
            return accepted_at
        return None

    def expired() -> bool:
        accepted_at = publication_start()
        return time.time() >= (deadline if accepted_at is None else accepted_at + timeout_seconds)

    def timeout() -> dict[str, Any]:
        accepted_at = publication_start()
        if accepted_at is not None:
            return _timeout_problem(accepted_at, timeout_seconds, accepted_at + timeout_seconds)
        return _timeout_problem(started_at, timeout_seconds, deadline)

    publisher.mark("recovering", {"resumed": bool(job.get("progress"))}, save=False)
    if expired():
        return _finish_incomplete(publisher, [timeout()], save=False)
    try:
        input_document = storage.restore(job_id, inputs, root, recovery_digest=previous)
    except ValueError as exc:
        raise PermanentJobError(_safe_error(exc, settings)) from None
    station_job = input_document.get("station_job") if isinstance(input_document, Mapping) else None
    source, references = _booklet_sources(inputs, station_job=station_job, expected_job_id=job_id)
    if expired():
        return _finish_incomplete(publisher, [timeout()], save=True)
    booklets = station_job["booklets"] if station_job else []
    station_progress = {}
    if len(booklets) > 1:
        station_progress = {"phase": "investigate", "booklets": {
            b["booklet_id"]: {"status": "investigating"} for b in booklets
        }}
    publisher.mark("running", station_progress, save=False)

    revision_finding = progress.get("revision_finding")
    parent = None
    if "revision" in progress:
        from .drawing_revision import load_fact_parent

        try:
            parent = load_fact_parent(repository, storage, job)
        except ValueError as exc:
            raise PermanentJobError(str(exc)) from exc

    from pv_agent.budget import CALL_LEDGER

    token = CALL_LEDGER.set(call_budget.reserve if policy else call_budget)
    recovery_state = dict(existing_recovery) if recovery_used and existing_recovery is not None else None
    try:
        while True:
            runtime_settings = _runtime_settings(
                settings,
                started_at,
                revision_finding=dict(revision_finding) if isinstance(revision_finding, Mapping) else None,
                recovery_round=recovery_used,
            )
            if policy and recovery_state:
                runtime_settings._recovery_start_calls = recovery_state["start_calls"]
            if policy and started_at + timeout_seconds > final_deadline:
                runtime_settings = runtime_settings.model_copy(update={
                    "task_timeout_seconds": max(0, final_deadline - started_at)})
            if parent is not None:
                runtime_settings._fact_parent = parent
            review = None
            try:
                if publisher.publication is None:
                    review = _run_runtime(
                        runtime,
                        root,
                        source,
                        references,
                        runtime_settings,
                        job.get("expected"),
                        job_id,
                        publisher,
                    )
            except TimeoutError:
                if time.time() < deadline:
                    raise
            finally:
                call_budget.flush()
            publication = publisher.publication
            problems = list(review.problems) if review is not None else []
            delivery = review.delivery if review is not None else None
            if publication is not None:
                if publication_start() is None or expired():
                    return _finish_incomplete(publisher, [timeout()], save=False)
                if delivery is None or time.time() >= deadline:
                    from pv_agent.delivery import recover_delivery

                    lease.ensure_owned()
                    delivery, problems = recover_delivery(
                        root, publication["task_id"], job.get("expected"), runtime_settings,
                    )
                    if delivery is None:
                        return _finish_incomplete(publisher, problems or [{"type": "missing_accepted"}], save=False)
                if delivery.version != publication["version"]:
                    return _finish_incomplete(publisher, [{"type": "stale_accepted"}], save=False)
            elif expired():
                problems = _with_timeout_problem(problems, timeout())
                delivery = None
            elif review is None:
                raise PermanentJobError("The runtime returned no review")
            if delivery is not None:
                status = getattr(delivery, "status", None)
                version = getattr(delivery, "version", None)
                if status not in {"completed", "completed_with_unresolved"} or not version:
                    raise PermanentJobError("The runtime returned an invalid delivery version")
                publisher.clear_problems()
                publisher.mark("validating", {"problem_count": len(problems)}, save=publication is None)
                if expired():
                    return _finish_incomplete(
                        publisher, _with_timeout_problem(problems, timeout()), save=False
                    )
                lease.ensure_owned()
                index = storage.publish(job_id, delivery)
                if (index["schema_version"], index["status"], index["version"]) != ("2.0", status, version):
                    raise RuntimeError("Publication index differs from the accepted delivery")
                if expired():
                    return _finish_incomplete(
                        publisher, _with_timeout_problem(problems, timeout()), save=False
                    )
                lease.ensure_owned()
                final = publisher.finish_data({})
                preview_state = final.get("preview", {})
                progress = {key: final[key] for key in _STATION_PROGRESS_KEYS if key in final}
                if station_progress:
                    progress.update(station_phase="completed", booklets={
                        b["booklet_id"]: {"status": "completed"} for b in booklets
                    })
                for key in ("revision", "revision_finding"):
                    if key in final:
                        progress[key] = final[key]
                progress.update(version=version, cleanup_pending=True,
                                preview={"available": False, **{k: preview_state[k] for k in
                                         ("first_available_at", "first_version") if k in preview_state}})
                acceptance_method = getattr(delivery, "acceptance", None)
                final_acceptance = acceptance_method() if callable(acceptance_method) else None
                if final_acceptance is not None:
                    progress["acceptance"] = final_acceptance
                if recovery_state is not None:
                    progress["recovery"] = {**recovery_state, "state": "recovered"}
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
            if recovery_used < recovery_max and time.time() < final_deadline and _recoverable_incomplete(problems):
                recovery_used += 1
                started_at = time.time()
                deadline = min(started_at + timeout_seconds, final_deadline)
                reason = _recovery_reason(problems)
                reasons = list(recovery_state.get("reasons", ())) if isinstance(recovery_state, Mapping) else []
                recovery_state = {
                    "attempts": recovery_used,
                    "max_attempts": recovery_max,
                    "state": "retrying",
                    "reason": reason,
                    "reasons": [*reasons, reason],
                    "started_at": datetime.fromtimestamp(started_at, tz=timezone.utc).isoformat(),
                    "previous_attempt": attempt,
                }
                if policy:
                    recovery_state["start_calls"] = call_budget.spent()
                payload: dict[str, Any] = {"problems": problems, "recovery": recovery_state}
                publisher.mark("recovering", payload, save=True)
                if recovery_delay:
                    time.sleep(recovery_delay)
                continue
            if recovery_state is not None:
                recovery_state = {
                    **recovery_state,
                    "state": "exhausted" if recovery_used >= recovery_max else "unavailable",
                }
            return _finish_incomplete(
                publisher,
                problems,
                save=True,
                recovery=recovery_state,
            )
    finally:
        CALL_LEDGER.reset(token)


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
    association_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    association_investigator: Callable[[Any], Mapping[str, Any] | None] | None = None,
    job_enqueue: Callable[[str], Any] | None = None,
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
            association_fetcher=association_fetcher,
            association_investigator=association_investigator,
            job_enqueue=job_enqueue,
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
    association_fetcher: Callable[[str, str], dict[str, Any]] | None = None
    association_investigator: Callable[[Any], Mapping[str, Any] | None] | None = None
    job_enqueue: Callable[[str], Any] | None = None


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
    from pv_agent.runtime import run_station_agent

    kwargs.setdefault("freeze_after_delivery", False)
    return run_station_agent(*args, **kwargs)


def _redis_client(url: str) -> Any:
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=5.0,
        socket_timeout=5.0,
    )


def _enqueue_job(job_id: str) -> Any:
    return extract_booklet.delay(job_id)


def _investigate_association(context):
    from pv_agent.pi_association import review

    return _run_runtime(review, context, _load_settings())


def _association_fetcher(
    deps: WorkerDependencies, settings: Any
) -> Callable[[str, str], dict[str, Any]] | None:
    if deps.association_fetcher is not None:
        return deps.association_fetcher
    device_dir = getattr(settings, "device_dir", None)
    if device_dir is None:
        return None
    from .association import device_directory_provider

    return device_directory_provider(device_dir)


DEFAULT_DEPENDENCIES = WorkerDependencies(
    settings_factory=_load_settings,
    repository_factory=_load_repository,
    storage_factory=_load_storage,
    runtime=_load_runtime,
    redis_factory=_redis_client,
    association_investigator=_investigate_association,
    job_enqueue=_enqueue_job,
)


@boundary_adapter
def execute_job(
    job_id: str,
    *,
    can_retry: bool = True,
    dependencies: WorkerDependencies | None = None,
    _sweep: bool = True,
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

        repository = None
        try:
            redis_client = deps.redis_factory(settings.redis_url)
            repository = deps.repository_factory(settings)
            if _sweep:
                try:
                    _cleanup_pending_jobs(
                        settings, repository, redis_client, deps, limit=20, exclude=job_id
                    )
                except API_BOUNDARY_ERRORS as exc:
                    logger.warning("Pending cleanup sweep failed: %s", _safe_error(exc, settings))
            lease = RedisJobLease(
                redis_client,
                job_id,
                ttl_seconds=_env_float("PV_JOB_LOCK_TTL_SECONDS", 300.0),
            )
            attempt = uuid4().hex
            if not lease.acquire():
                remaining_ms = redis_client.pttl(lease.key)
                if remaining_ms == -1:
                    raise JobExecutionError("job lock has no expiry")
                # A redelivery after worker loss can precede expiry of the old lease.
                return {
                    "job_id": job_id, "status": "waiting_lease",
                    "retry_after": max(1, math.ceil(remaining_ms / 1000)),
                }
            job = repository.claim(job_id, attempt)
            if job is None:
                current = repository.get(job_id)
                if (current and current["status"] in TERMINAL_STATUSES
                        and (current.get("progress") or {}).get("cleanup_pending")):
                    storage = deps.storage_factory(settings)
                    _cleanup_terminal(storage, repository, lease, settings, current)
                return _summary(job_id, current)
        except RetryableJobError:
            if not can_retry and repository is not None:
                _abort_unclaimed(repository, job_id, settings)
            raise
        except _WORKER_RUNTIME_ERRORS as exc:
            safe_error = _safe_error(exc, settings)
            if not can_retry and repository is not None:
                _abort_unclaimed(repository, job_id, settings)
            raise RetryableJobError(JobExecutionError(safe_error)) from None

        try:
            storage = deps.storage_factory(settings)
        except API_BOUNDARY_ERRORS as exc:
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
        if _sweep:
            _cleanup_pending_inputs(storage, limit=20)

        association_fetcher = _association_fetcher(deps, settings)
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
            association_fetcher=association_fetcher,
            association_investigator=deps.association_investigator,
            job_enqueue=deps.job_enqueue,
        )
        if result["status"] in TERMINAL_STATUSES:
            try:
                current = repository.get(job_id)
                if current["progress"].get("cleanup_pending"):
                    _cleanup_terminal(storage, repository, lease, settings, current)
            except LeaseLost:
                if can_retry:
                    raise RetryableJobError(JobExecutionError("job lock lost before cleanup")) from None
            except API_BOUNDARY_ERRORS as exc:
                raise RetryableJobError(JobExecutionError(_safe_error(exc, settings))) from None
        return result
    finally:
        if storage is not None:
            try:
                storage.close()
            except CLOSE_BOUNDARY_ERRORS as error:
                logger.debug("Could not close storage: %s", type(error).__name__)
        if lease is not None:
            lease.release()
        if redis_client is not None:
            try:
                redis_client.close()
            except REDIS_BOUNDARY_ERRORS as error:
                logger.debug("Could not close Redis client: %s", type(error).__name__)


def _max_retries() -> int:
    return _env_int("PV_JOB_MAX_RETRIES", 3, minimum=0)


def _retry_delay(retries: int) -> int:
    base = _env_float("PV_JOB_RETRY_BASE_SECONDS", 2.0, minimum=0.1)
    return max(1, int(round(min(base * (2 ** retries), 60.0))))


def _execute_task(task: Any, job_id: str) -> dict[str, Any]:
    retries = int(getattr(task.request, "retries", 0) or 0)
    max_retries = _max_retries()
    try:
        result = execute_job(job_id, can_retry=retries < max_retries)
    except RetryableJobError as exc:
        if retries < max_retries:
            return task.retry(
                exc=exc.error,
                countdown=_retry_delay(retries),
                max_retries=max_retries,
            )
        raise exc.error from None
    if result["status"] == "waiting_lease" and not task.request.is_eager:
        task.apply_async(args=[job_id], countdown=result["retry_after"], retries=retries)
    return result


@celery_app.task(
    bind=True,
    name=TASK_NAME,
    acks_late=True,
    reject_on_worker_lost=True,
)
def extract_booklet(self: Any, job_id: str) -> dict[str, Any]:
    """Run or resume one booklet job. API routes enqueue this task with ``delay(job_id)``."""
    result = _execute_task(self, job_id)
    if result.get("status") in TERMINAL_STATUSES and not self.request.is_eager:
        deps = DEFAULT_DEPENDENCIES
        try:
            repository = deps.repository_factory(deps.settings_factory())
            for run_id in repository.waiting_associations(job_id):
                associate_plant.delay(run_id)
        except API_BOUNDARY_ERRORS as exc:
            # A failed wake-up must not undo a published drawing. The pending
            # run still has its delayed check and the queue reconciler.
            logger.warning("Association wake-up failed for drawing %s: %s", job_id, type(exc).__name__)
    return result


@celery_app.task(
    bind=True,
    name="pv_service.worker.associate_plant",
    acks_late=True,
    reject_on_worker_lost=True,
)
def associate_plant(self: Any, run_id: str, waiting_for: str | None = None) -> dict[str, Any]:
    """Completion wakes the run. Delayed checks cover lost wake-ups and cancellation."""
    deps = DEFAULT_DEPENDENCIES
    interval = _env_float("PV_ASSOCIATION_POLL_SECONDS", 60.0)
    if waiting_for is not None:
        try:
            repository = deps.repository_factory(deps.settings_factory())
            run = repository.get(run_id)
            if (not run or run["status"] not in {"waiting_inputs", "queued"}
                    or run["inputs"]["drawing_job_id"] != waiting_for):
                return _summary(run_id, run)
            drawing = repository.get(waiting_for)
        except SERVICE_BOUNDARY_ERRORS as exc:
            # Fall through to normal job retry handling when the database is unavailable.
            logger.warning("Association input check failed for %s: %s", run_id, type(exc).__name__)
        else:
            if drawing and drawing["status"] not in TERMINAL_STATUSES:
                self.apply_async(args=[run_id, waiting_for], countdown=interval)
                return {"job_id": run_id, "status": "waiting_inputs", "drawing_job_id": waiting_for}

    result = _execute_task(self, run_id)
    if result["status"] == "waiting_inputs" and not self.request.is_eager:
        drawing_id = result["drawing_job_id"]
        # Completion could have occurred between reading the drawing and persisting the wait.
        try:
            repository = deps.repository_factory(deps.settings_factory())
            if _job_summary(repository, drawing_id)["status"] in TERMINAL_STATUSES:
                interval = 0
        except SERVICE_BOUNDARY_ERRORS as exc:
            logger.warning("Drawing completion check failed for %s: %s", drawing_id, type(exc).__name__)
        self.apply_async(args=[run_id, drawing_id], countdown=interval)
    return result


def _enqueue_stale_job(job: Mapping[str, Any]) -> None:
    if job.get("kind") == "association":
        associate_plant.apply_async(args=[job["id"]])
    else:
        extract_booklet.apply_async(args=[job["id"]])


def reconcile_queued_jobs(
    *,
    dependencies: "WorkerDependencies" | None = None,
    stale_seconds: float | None = None,
    limit: int = 50,
    enqueue: Callable[[Mapping[str, Any]], Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Re-enqueue persisted queued runs whose broker message may be lost."""
    deps = dependencies or DEFAULT_DEPENDENCIES
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    if stale_seconds is None:
        stale_seconds = _env_float("PV_DISPATCH_STALE_SECONDS", 60.0, minimum=1.0)
    if stale_seconds <= 0:
        raise ValueError("stale_seconds must be positive")
    settings = deps.settings_factory()
    repository = deps.repository_factory(settings)
    cutoff = datetime.fromtimestamp((time.time() if now is None else now) - stale_seconds, tz=timezone.utc)
    report: dict[str, Any] = {"scanned": 0, "dispatched": [], "failed": []}
    try:
        rows = repository.stale_queued_jobs(cutoff, limit=limit)
    except API_BOUNDARY_ERRORS as exc:
        error = _safe_error(exc, settings)
        report["failed"].append({"job_id": None, "error": error})
        logger.warning("Queued job reconciliation scan failed: %s", error)
        return report
    if not isinstance(rows, list):
        raise TypeError("repository.stale_queued_jobs must return a list")
    report["scanned"] = len(rows)
    dispatch = enqueue or _enqueue_stale_job
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        try:
            dispatch(dict(row))
            repository.mark_dispatched(row["id"])
        except API_BOUNDARY_ERRORS as exc:
            report["failed"].append({"job_id": row["id"], "error": _safe_error(exc, settings)})
        else:
            report["dispatched"].append(row["id"])
    return report


@celery_app.task(name="pv_service.worker.cleanup_pending_jobs")
def cleanup_pending_jobs_task() -> dict[str, Any]:
    """Retry terminal jobs whose storage/checkpoint cleanup was interrupted."""
    return sweep_pending_cleanups(limit=50)


@celery_app.task(name="pv_service.worker.reconcile_queued_jobs")
def reconcile_queued_jobs_task() -> dict[str, Any]:
    """Re-enqueue queued runs whose broker delivery may have been lost."""
    return reconcile_queued_jobs(limit=50)


celery_app.conf.beat_schedule = {
    "pv-cleanup-pending-jobs": {
        "task": "pv_service.worker.cleanup_pending_jobs",
        "schedule": 60.0,
    },
    "pv-reconcile-queued-jobs": {
        "task": "pv_service.worker.reconcile_queued_jobs",
        "schedule": 60.0,
    },
}


@signals.worker_ready.connect
@boundary_adapter
def _sweep_pending_cleanups_on_worker_ready(**_: Any) -> None:
    try:
        report = sweep_pending_cleanups(limit=50)
    except API_BOUNDARY_ERRORS as exc:
        logger.warning("Pending cleanup sweep failed: %s", _safe_error(exc))
        return
    if report["cleaned"] or report["failed"]:
        logger.info("Pending cleanup sweep: cleaned=%s failed=%s", report["cleaned"], report["failed"])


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
    "associate_plant",
    "cache_key",
    "celery_app",
    "cleanup_pending_jobs_task",
    "execute_job",
    "extract_booklet",
    "lock_key",
    "sweep_pending_cleanups",
]
