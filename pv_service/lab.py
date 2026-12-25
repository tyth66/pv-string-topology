"""Deterministic service-lifecycle labs with fault injection and reviewable evidence."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

import argparse
import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from pv_service import api, worker
from .boundary import API_BOUNDARY_ERRORS
from pv_service.database import Repository

_LAB_WORKER_ERRORS = (
    OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError, ConnectionError,
    worker.JobExecutionError, worker.RetryableJobError, worker.PermanentJobError,
)


@dataclass
class LabSettings:
    database_url: str
    work_root: Path
    redis_url: str = "redis://lab"
    max_upload_bytes: int = 64 * 1024 * 1024
    max_references: int = 16
    api_tokens: dict[str, str] = field(default_factory=lambda: {"lab": "lab-token"})


class LabRedis:
    """Minimal Redis lease/cache client used to keep lab runs in-process."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.closed = False

    def set(self, name: str, value: str, nx: bool = False, px: int | None = None, ex: int | None = None):
        if nx and name in self.values:
            return None
        self.values[name] = value
        return True

    def eval(self, script: str, numkeys: int, key: str, *args: str):
        if "pexpire" in script:
            token, _ttl = args
            if self.values.get(key) != token:
                return 0
            return 1
        if "del" in script:
            if self.values.get(key) != args[0]:
                return 0
            self.values.pop(key, None)
            return 1
        raise ValueError("Unsupported lab Redis script")

    def get(self, name: str):
        return self.values.get(name)

    def close(self) -> None:
        self.closed = True


class LabStorage:
    """Durable input/object model with injectable delete failures and evidence snapshots."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.fail_delete = False
        self.fail_cleanup_unpublished = False
        self.inputs: dict[str, dict[str, Any]] = {}
        self.objects: dict[str, bytes] = {}
        self.deleted_inputs: list[str] = []

    def _store(self, job_id: str, contents: dict[str, bytes]) -> dict[str, str]:
        existing = self.inputs.get(job_id)
        hashes = {}
        after = {}
        for name, data in contents.items():
            digest = hashlib.sha256(data).hexdigest()
            key = f"jobs/{job_id}/inputs/{digest}/{name}"
            hashes[name] = digest
            after[name] = key
            self.objects[key] = data
        if existing is not None and existing["hashes"] != hashes:
            raise ValueError("Inputs for this job are already fixed to different content")
        now = time.time()
        self.inputs[job_id] = {
            "files": after,
            "hashes": hashes,
            "cleanup_pending": bool(existing and existing.get("cleanup_pending")),
            "cleanup_updated_at": existing.get("cleanup_updated_at", now) if existing else now,
        }
        self.events.append(f"storage.store:{job_id}")
        return hashes

    def put_inputs(self, job_id: str, files: dict[str, bytes], *, contract: dict) -> dict[str, str]:
        return self._store(job_id, {name: bytes(data) for name, data in files.items()})

    def put_input_files(self, job_id: str, files: dict[str, Path], *, contract: dict) -> dict[str, str]:
        return self._store(job_id, {name: Path(path).read_bytes() for name, path in files.items()})

    def delete_inputs(self, job_id: str) -> None:
        document = self.inputs.get(job_id)
        if document is None:
            return
        document["cleanup_pending"] = True
        document["cleanup_updated_at"] = time.time()
        if self.fail_delete:
            self.events.append(f"storage.delete_failed:{job_id}")
            raise RuntimeError("injected object deletion failure")
        for key in document["files"].values():
            self.objects.pop(key, None)
        self.inputs.pop(job_id, None)
        self.deleted_inputs.append(job_id)
        self.events.append(f"storage.deleted:{job_id}")

    @boundary_adapter
    def cleanup_pending_inputs(self, limit: int = 50) -> dict[str, Any]:
        pending = sorted(
            ((job_id, doc) for job_id, doc in self.inputs.items() if doc.get("cleanup_pending")),
            key=lambda item: item[1].get("cleanup_updated_at", 0),
        )[:limit]
        report: dict[str, Any] = {"scanned": len(pending), "cleaned": [], "failed": []}
        for job_id, _document in pending:
            try:
                self.delete_inputs(job_id)
            except _LAB_WORKER_ERRORS as error:
                report["failed"].append({"job_id": job_id, "error": type(error).__name__})
            else:
                report["cleaned"].append(job_id)
        return report

    def cleanup_unpublished(self, job_id: str, preview: Any) -> None:
        self.events.append(f"storage.cleanup_unpublished:{job_id}")
        if self.fail_cleanup_unpublished:
            raise RuntimeError("injected unpublished cleanup failure")
        self.delete_inputs(job_id)

    def cleanup_delivery(self, job_id: str, index: dict) -> None:
        self.events.append(f"storage.cleanup_delivery:{job_id}")
        self.delete_inputs(job_id)

    def close(self) -> None:
        self.events.append("storage.close")

    def snapshot(self) -> dict[str, Any]:
        return {
            "inputs": [
                {"job_id": job_id, "files": sorted(doc["files"]),
                 "cleanup_pending": doc.get("cleanup_pending", False)}
                for job_id, doc in sorted(self.inputs.items())
            ],
            "objects": sorted(self.objects),
        }


def _dependencies(settings: LabSettings, repository: Any, storage: LabStorage, redis_client: LabRedis):
    return worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _: repository,
        storage_factory=lambda _: storage,
        runtime=cast(Any, None),
        redis_factory=lambda _: redis_client,
    )


def _job_evidence(repository: Any, job_id: str | None) -> dict[str, Any] | None:
    if job_id is None:
        return None
    job = repository.get(job_id)
    if job is None:
        return None
    return {key: job.get(key) for key in ("id", "status", "attempt", "progress", "index", "inputs")}


def _filesystem(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")) if root.exists() else []


def _request(services: api._Services) -> Any:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services=services)), headers={})


def _upload(services: api._Services, directory: Path, *, owner: str = "lab"):
    source = directory / "main.pdf"
    source.write_bytes(b"%PDF-1.7\nlab booklet\n")
    files = {"main.pdf": source}
    booklets = [{"booklet_id": "booklet-1", "source": "main.pdf", "references": []}]
    return asyncio.run(api._persist_uploaded_job(
        _request(services), operation="create_job", project="lab", plant_id=None, expected=None, files=files,
        filenames={"main.pdf": "main.pdf"}, booklets=booklets, owner=owner,
    ))


def _invariant(name: str, ok: bool, detail: Any) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


@boundary_adapter
def _scenario_enqueue_ack_lost(settings: LabSettings, events: list[str], results: dict[str, Any]) -> list[dict[str, Any]]:
    repository = Repository(settings)
    storage = LabStorage(events)

    def enqueue(job_id: str) -> None:
        events.append(f"enqueue.claim:{job_id}")
        if repository.claim(job_id, "attempt-delivered") is None:
            raise RuntimeError("lab could not claim queued job")
        raise RuntimeError("injected broker ack loss after delivery")

    services = api._Services(settings=settings, storage=storage, repository=repository, enqueue=enqueue)
    http_status: int | None = None
    detail: Any = None
    job_id: str | None = None
    try:
        response = _upload(services, settings.work_root)
        http_status = response.status_code
    except HTTPException as error:
        http_status = error.status_code
        detail = error.detail
        if isinstance(detail, dict):
            job_id = detail.get("job_id")
    except API_BOUNDARY_ERRORS as error:
        http_status = 500
        detail = f"{type(error).__name__}: {error}"
    if job_id is None:
        job_id = next(iter(storage.inputs), None)
    results["http"] = {"status": http_status, "detail": detail}
    results["job_id"] = job_id
    results["job"] = _job_evidence(repository, job_id)
    results["storage"] = storage.snapshot()
    job = results["job"] or {}
    retained = job_id in storage.inputs
    return [
        _invariant("returns 503 after enqueue failure", http_status == 503, http_status),
        _invariant("worker-claimed job remains running", job.get("status") == "running" and job.get("attempt") == "attempt-delivered", job.get("status")),
        _invariant("active inputs and objects are retained", retained and bool(storage.objects), len(storage.objects)),
        _invariant("active job is not marked cleanup_pending", not (job.get("progress") or {}).get("cleanup_pending"), job.get("progress")),
    ]


@boundary_adapter
def _scenario_claim_timeout_exhausted(settings: LabSettings, events: list[str], results: dict[str, Any]) -> list[dict[str, Any]]:
    repository = Repository(settings)
    storage = LabStorage(events)
    job_id = uuid4().hex
    repository.create("lab", "lab", job_id, {"main.pdf": "a" * 64}, None)
    storage.put_inputs(job_id, {"main.pdf": b"%PDF-1.7\nlab\n"}, contract={})
    def timeout_claim(target: str, attempt: str):
        events.append(f"claim.timeout:{target}")
        raise TimeoutError("injected database claim timeout")

    dependencies = _dependencies(settings, repository, storage, LabRedis())
    error_type = None
    with patch.object(repository, "claim", side_effect=timeout_claim):
        try:
            worker.execute_job(job_id, can_retry=False, dependencies=dependencies)
        except _LAB_WORKER_ERRORS as error:
            error_type = type(error).__name__
    after_failure = _job_evidence(repository, job_id)
    job_after_failure = after_failure or {}
    sweep_events_start = len(events)
    sweep = worker.sweep_pending_cleanups(
        dependencies=_dependencies(settings, repository, storage, LabRedis()), limit=5
    )
    final_job = _job_evidence(repository, job_id) or {}
    results["error_type"] = error_type
    results["job_after_failure"] = after_failure
    results["job"] = final_job
    results["job_id"] = job_id
    results["sweep"] = sweep
    results["storage"] = storage.snapshot()
    results["sweep_events"] = events[sweep_events_start:]
    return [
        _invariant("exhausted claim failure raises retryable error", error_type == "RetryableJobError", error_type),
        _invariant("unclaimed queued job is failed with cleanup marker", job_after_failure.get("status") == "failed" and (job_after_failure.get("progress") or {}).get("cleanup_pending") is True, after_failure),
        _invariant("sweep finds and cleans failed job inputs", job_id in sweep.get("cleaned", []) and not storage.inputs and not storage.objects, sweep),
        _invariant("cleanup marker clears after sweep", not (final_job.get("progress") or {}).get("cleanup_pending") and (final_job.get("progress") or {}).get("error") == "worker_claim_failed", final_job.get("progress")),
    ]


def _scenario_backup_remove_denied(settings: LabSettings, events: list[str], results: dict[str, Any]) -> list[dict[str, Any]]:
    repository = Repository(settings)
    storage = LabStorage(events)
    job_id = uuid4().hex
    repository.create("lab", "lab", job_id, {"main.pdf": "b" * 64}, None)
    repository.claim(job_id, "attempt")
    repository.finish(job_id, "attempt", "failed", {"error": "lab failure", "cleanup_pending": True})
    storage.put_inputs(job_id, {"main.pdf": b"%PDF-1.7\nlab\n"}, contract={})
    base = settings.work_root.resolve()
    root = base / job_id
    root.mkdir(parents=True)
    (root / "partial.txt").write_text("x", encoding="utf-8")
    old = base / f".{job_id}.old-1"
    restore = base / f".{job_id}.restore-1"
    for path in (old, restore):
        path.mkdir()
        (path / "leftover.txt").write_text("x", encoding="utf-8")
    original_rmtree = worker.shutil.rmtree

    def deny_backups(path: Any, *args: Any, **kwargs: Any) -> None:
        name = Path(path).name
        if name.startswith(f".{job_id}."):
            events.append(f"rmtree.denied:{name}")
            raise PermissionError("injected backup directory removal failure")
        original_rmtree(path, *args, **kwargs)

    first: dict[str, Any]
    with patch.object(worker.shutil, "rmtree", side_effect=deny_backups):
        first = worker.sweep_pending_cleanups(
            dependencies=_dependencies(settings, repository, storage, LabRedis()), limit=5
        )
    job_after_first = _job_evidence(repository, job_id) or {}
    results["first_sweep"] = first
    results["job_after_failure"] = job_after_first
    results["filesystem_after_failure"] = _filesystem(base)
    backups_present = old.is_dir() and restore.is_dir()
    second = worker.sweep_pending_cleanups(
        dependencies=_dependencies(settings, repository, storage, LabRedis()), limit=5
    )
    final_job = _job_evidence(repository, job_id) or {}
    results["sweep"] = second
    results["job"] = final_job
    results["job_id"] = job_id
    results["storage"] = storage.snapshot()
    results["filesystem"] = _filesystem(base)
    return [
        _invariant("failed backup removal is not reported successful", not first.get("cleaned") and job_after_first.get("progress", {}).get("cleanup_pending") is True, first),
        _invariant("backup directories remain after failed sweep", backups_present, results["filesystem_after_failure"]),
        _invariant("retry after permission recovery cleans job and backups", second.get("cleaned") == [job_id] and not old.exists() and not restore.exists(), second),
        _invariant("final cleanup marker is cleared", not final_job.get("progress", {}).get("cleanup_pending"), final_job.get("progress")),
    ]


@boundary_adapter
def _scenario_orphan_input_cleanup(settings: LabSettings, events: list[str], results: dict[str, Any]) -> list[dict[str, Any]]:
    repository = Repository(settings)
    storage = LabStorage(events)
    storage.fail_delete = True

    def failing_create(*args: Any, **kwargs: Any) -> None:
        events.append("repository.create_failed")
        raise RuntimeError("injected database create failure")

    services = api._Services(settings=settings, storage=storage, repository=repository, enqueue=lambda _job_id: None)
    http_status: int | None = None
    detail: Any = None
    with patch.object(repository, "create", side_effect=failing_create):
        try:
            response = _upload(services, settings.work_root)
            http_status = response.status_code
        except HTTPException as error:
            http_status = error.status_code
            detail = error.detail
        except API_BOUNDARY_ERRORS as error:
            http_status = 500
            detail = f"{type(error).__name__}: {error}"
    job_id = next(iter(storage.inputs), None)
    before_sweep = storage.snapshot()
    storage.fail_delete = False
    sweep = worker.sweep_pending_cleanups(
        dependencies=_dependencies(settings, repository, storage, LabRedis()), limit=5
    )
    results["http"] = {"status": http_status, "detail": detail}
    results["job_id"] = job_id
    results["storage_before_sweep"] = before_sweep
    results["sweep"] = sweep
    results["storage"] = storage.snapshot()
    return [
        _invariant("create failure surfaces as server error", http_status == 500, http_status),
        _invariant("failed deletion leaves durable pending marker", job_id is not None and before_sweep["inputs"][0]["cleanup_pending"] is True, before_sweep),
        _invariant("sweep cleans orphan inputs without a job row", job_id in sweep.get("cleaned", []) and not storage.inputs and not storage.objects, sweep),
    ]


SCENARIOS = {
    "enqueue-ack-lost": _scenario_enqueue_ack_lost,
    "claim-timeout-exhausted": _scenario_claim_timeout_exhausted,
    "backup-remove-denied": _scenario_backup_remove_denied,
    "orphan-input-cleanup": _scenario_orphan_input_cleanup,
}


def reproduce(scenario: str, *, workspace: Path | None = None) -> dict[str, Any]:
    """Run one fault-injection scenario and return its reviewable evidence report."""
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown lab scenario: {scenario}")
    started = time.monotonic()
    temporary = None
    if workspace is None:
        temporary = tempfile.TemporaryDirectory(prefix=f"pv-lab-{scenario}-")
        workspace = Path(temporary.name)
    workspace = Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    work_root = workspace / "work"
    work_root.mkdir()
    events: list[str] = [f"scenario.start:{scenario}"]
    results: dict[str, Any] = {}
    settings = LabSettings(database_url=f"sqlite:///{workspace / 'lab.db'}", work_root=work_root)
    try:
        invariants = SCENARIOS[scenario](settings, events, results)
    finally:
        if temporary is not None:
            temporary.cleanup()
    report = {
        "schema_version": 1,
        "scenario": scenario,
        "ok": all(item["ok"] for item in invariants),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "duration_ms": round((time.monotonic() - started) * 1000, 2),
        "invariants": invariants,
        "events": events,
        **results,
    }
    return report


def reproduce_all(directory: Path, scenarios: list[str] | None = None) -> dict[str, Any]:
    """Run all selected fault scenarios and write one JSON evidence file per scenario."""
    target = Path(directory).resolve()
    target.mkdir(parents=True, exist_ok=True)
    selected = list(scenarios) if scenarios else sorted(SCENARIOS)
    for name in selected:
        if name not in SCENARIOS:
            raise ValueError(f"Unknown lab scenario: {name}")
    entries = {}
    for name in selected:
        report = reproduce(name, workspace=target / name)
        path = target / f"{name}.json"
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        entries[name] = {"ok": report["ok"], "duration_ms": report["duration_ms"], "report": str(path)}
    return {"schema_version": 1, "ok": all(entry["ok"] for entry in entries.values()),
            "directory": str(target), "scenarios": entries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("list", "reproduce", "suite"))
    parser.add_argument("scenario", nargs="?")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("evidence"))
    args = parser.parse_args(argv)
    if args.command == "list":
        print(json.dumps({"scenarios": sorted(SCENARIOS)}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "suite":
        summary = reproduce_all(args.output_dir)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["ok"] else 1
    if not args.scenario:
        parser.error("reproduce requires a scenario")
    try:
        report = reproduce(args.scenario, workspace=args.workspace)
    except ValueError as error:
        parser.error(str(error))
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
