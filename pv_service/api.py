"""HTTP boundary for authenticated booklet extraction jobs."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import json
import logging
import mimetypes
from pathlib import Path
import secrets
import threading
import tempfile
from typing import Any, Literal
from urllib.parse import quote
import uuid

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .boundary import API_BOUNDARY_ERRORS
from .association import AssociationIdempotencyConflict, DrawingPlantMismatch, canonical_plant_id
from .errors import JobIdempotencyConflict
from .protocols import CleanupRepository


logger = logging.getLogger(__name__)


ALLOWED_SUFFIXES = frozenset({".pdf", ".dxf", ".dwg"})
TERMINAL_STATUSES = frozenset({"completed", "completed_with_unresolved", "incomplete", "failed", "cancelled"})


class ComponentLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["image", "defect"]
    version: str = Field(min_length=1, max_length=255)
    reference_id: str = Field(min_length=1, max_length=255)
    evidence: dict[str, Any] = Field(default_factory=dict)


@dataclass
class _Services:
    settings: Any | None = None
    api_tokens: Mapping[str, Any] | None = None
    repository: Any | None = None
    storage: Any | None = None
    enqueue: Callable[[str], Any] | None = None
    association_enqueue: Callable[[str], Any] | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def _require_settings(self) -> Any:
        if self.settings is not None:
            return self.settings
        with self._lock:
            if self.settings is None:
                try:
                    from .settings import ServiceSettings

                    self.settings = ServiceSettings()
                except API_BOUNDARY_ERRORS as exc:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="Service configuration is unavailable",
                    ) from exc
        return self.settings

    def tokens(self) -> Mapping[str, Any]:
        if self.api_tokens is not None:
            return self.api_tokens
        settings = self._require_settings()
        tokens = getattr(settings, "api_tokens", None)
        if not isinstance(tokens, Mapping):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service authentication is unavailable",
            )
        return tokens

    def repository_instance(self) -> Any:
        if self.repository is not None:
            return self.repository
        with self._lock:
            if self.repository is None:
                settings = self._require_settings()
                try:
                    from .database import Repository

                    self.repository = Repository(settings)
                except API_BOUNDARY_ERRORS as exc:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="Task service is unavailable",
                    ) from exc
        return self.repository

    def storage_instance(self) -> Any:
        if self.storage is not None:
            return self.storage
        with self._lock:
            if self.storage is None:
                settings = self._require_settings()
                try:
                    from .storage import Storage

                    self.storage = Storage(settings)
                except API_BOUNDARY_ERRORS as exc:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="File storage is unavailable",
                    ) from exc
        return self.storage

    def enqueue_callable(self) -> Callable[[str], Any]:
        if self.enqueue is not None:
            return self.enqueue

        def enqueue(job_id: str) -> Any:
            try:
                from .worker import extract_booklet

                return extract_booklet.delay(job_id)
            except HTTPException:
                raise
            except API_BOUNDARY_ERRORS as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Task queue is unavailable",
                ) from exc

        return enqueue

    def association_enqueue_callable(self) -> Callable[[str], Any]:
        if self.association_enqueue is not None:
            return self.association_enqueue
        if self.enqueue is not None:
            return self.enqueue

        def enqueue(run_id: str) -> Any:
            try:
                from .worker import associate_plant

                return associate_plant.delay(run_id)
            except HTTPException:
                raise
            except API_BOUNDARY_ERRORS as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Association queue is unavailable",
                ) from exc

        return enqueue


def _services(request: Request) -> _Services:
    services = getattr(request.app.state, "services", None)
    if not isinstance(services, _Services):
        services = _Services()
        request.app.state.services = services
    return services


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing bearer token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _current_user(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, separator, credential = header.partition(" ")
    token = credential.strip()
    if not separator or scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    tokens = _services(request).tokens()
    for username, expected in tokens.items():
        expected_token = expected.get_secret_value() if hasattr(expected, "get_secret_value") else str(expected)
        if expected_token and secrets.compare_digest(token, expected_token):
            _require_contract(request)
            return str(username)
    raise _unauthorized()


def _owned_job(request: Request, owner: str, job_id: str) -> dict[str, Any]:
    job = _services(request).repository_instance().get(job_id, owner=owner)
    if job is None or job.get("owner") != owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return job


def _published_index(job: Mapping[str, Any]) -> dict[str, Any]:
    index = job.get("index")
    if not isinstance(index, Mapping) or not index:
        current = job.get("status", "unknown")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": "Result is not published", "status": current},
        )
    return dict(index)


def _preview_info(
    job: Mapping[str, Any],
) -> tuple[bool, str | None, str | None, dict[str, Any] | None]:
    progress = job.get("progress")
    preview = progress.get("preview") if isinstance(progress, Mapping) else None
    if not isinstance(preview, Mapping):
        return False, None, None, None
    available = preview.get("available") is True
    first = preview.get("first_available_at")
    first_available_at = first if isinstance(first, str) and first else None
    first_version = preview.get("first_version")
    preview_first_version = first_version if isinstance(first_version, str) and first_version else None
    index = preview.get("index") if available and isinstance(preview.get("index"), Mapping) else None
    return available, first_available_at, preview_first_version, dict(index) if index else None


def _require_contract(request: Request) -> None:
    from email.message import Message

    versions = set()
    versioned = False
    for media in request.headers.get("accept", "").split(","):
        item = Message()
        item["Content-Type"] = media
        if item.get_content_type() == "application/json" and item.get_param("version"):
            versioned = True
            if item.get_param("q") not in {"0", "0.0", "0.00", "0.000"}:
                versions.add(item.get_param("version"))
    if versioned and "2.0" not in versions:
        raise HTTPException(status_code=406, detail="Unsupported topology contract version")


def _job_view(job: Mapping[str, Any]) -> dict[str, Any]:
    available, first_available_at, first_version, index = _preview_info(job)
    progress = job["progress"]
    published = job.get("index") or {}
    snapshot = published or index or {}
    phase = job["status"] if job["status"] in {"recovering", "validating", "correcting"} else progress.get("phase")
    execution = "running" if job["status"] in {"recovering", "validating", "correcting"} else job["status"]
    live_raw = progress.get("coverage")
    snapshot_raw = snapshot.get("coverage")
    live_coverage: Mapping[str, Any] = live_raw if isinstance(live_raw, Mapping) else {}
    snapshot_coverage: Mapping[str, Any] = snapshot_raw if isinstance(snapshot_raw, Mapping) else {}
    booklet_progress = progress.get("booklets") if isinstance(progress.get("booklets"), Mapping) else {}
    completed_booklets = sum(
        value.get("status") == "completed"
        for value in booklet_progress.values()
        if isinstance(value, Mapping)
    )
    failed_booklets = sum(
        value.get("status") == "failed"
        for value in booklet_progress.values()
        if isinstance(value, Mapping)
    )
    view = {
        "job_id": job["id"], "version": published.get("version"),
        **({"plant_id": job["plant_id"]} if "plant_id" in job else {}),
        "execution_status": execution, "phase": phase,
        "manifest_sha256": published.get("sha256"),
        "preview_manifest_sha256": index.get("sha256") if index else None,
        **{k: job[k] for k in ("project", "status", "expected", "created_at", "updated_at")},
        "preview_available": available,
        "preview_first_available_at": first_available_at,
        "preview_first_version": first_version,
        "preview_version": index["version"] if index else None,
        "preview_booklet_id": index.get("booklet_id") if index else None,
        "progress": {
            "total_units": live_coverage.get(
                "total", snapshot_coverage.get("total_units", progress.get("total_units", 0)),
            ),
            "classified_units": live_coverage.get(
                "classified", snapshot_coverage.get("classified_units", progress.get("classified_units", 0)),
            ),
            "open_issues": progress.get("open_issues", snapshot.get("open_issues", 0)),
            "detail": progress.get("error") if execution == "failed" else progress.get("detail"),
            "total_booklets": len(booklet_progress),
            "completed_booklets": completed_booklets,
            "failed_booklets": failed_booklets,
            "current_booklet": progress.get("booklet_id"),
            "station_phase": progress.get("station_phase", progress.get("phase")),
            "booklets": booklet_progress,
        },
    }
    if progress.get("acceptance") is not None:
        view["acceptance"] = progress["acceptance"]
    if progress.get("recovery") is not None:
        view["recovery"] = progress["recovery"]
    if isinstance(progress.get("problems"), list):
        view["problems"] = _public_problems(progress["problems"])
    return view


def _job_response(job: Mapping[str, Any], *, replayed: bool = False) -> JSONResponse:
    headers = {"Location": f"/jobs/{job['id']}"}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=jsonable_encoder(_job_view(job)),
        headers=headers,
    )


def _public_problems(problems: list[Any], *, limit: int = 20, detail_limit: int = 500) -> list[dict[str, Any]]:
    result = []
    for item in problems[:limit]:
        if not isinstance(item, Mapping):
            continue
        entry = {key: item[key] for key in ("type", "reason", "retryable", "status_code") if key in item}
        detail = item.get("detail")
        if isinstance(detail, str) and detail:
            entry["detail"] = detail[:detail_limit]
        result.append(entry)
    return result


def _preview_index(job: Mapping[str, Any]) -> dict[str, Any]:
    available, _first, _first_version, index = _preview_info(job)
    if not available or index is None:
        current = job.get("status", "unknown")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": "Preview is not available", "status": current},
        )
    return dict(index)


def _is_association_job(job: Mapping[str, Any]) -> bool:
    inputs = job.get("inputs")
    return isinstance(inputs, Mapping) and inputs.get("kind") == "association"


def _idempotency_key(request: Request) -> str | None:
    raw = request.headers.get("idempotency-key")
    if raw is None:
        return None
    key = raw.strip()
    if not key or len(key) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key must be non-empty and at most 255 characters",
        )
    return key


def _request_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_digests(files: Mapping[str, Path]) -> dict[str, str]:
    result = {}
    for name, path in files.items():
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        result[name] = digest.hexdigest()
    return result


def _association_view(job: Mapping[str, Any]) -> dict[str, Any]:
    raw_inputs = job.get("inputs")
    raw_progress = job.get("progress")
    raw_index = job.get("index")
    inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
    progress = dict(raw_progress) if isinstance(raw_progress, Mapping) else {}
    index = dict(raw_index) if isinstance(raw_index, Mapping) else {}
    raw_status = str(job.get("status", "queued"))
    status_value = "waiting_inputs" if raw_status in {"queued", "waiting_inputs"} else raw_status
    phase = status_value if status_value in TERMINAL_STATUSES else progress.get("phase", status_value)
    return {
        "run_id": job["id"],
        "job_id": job["id"],
        "plant_id": inputs.get("plant_id"),
        "status": status_value,
        "phase": phase,
        "drawing_job_id": inputs.get("drawing_job_id"),
        "drawing_version": progress.get("drawing_version") or index.get("drawing_version"),
        "device_version": progress.get("device_version") or index.get("device_version"),
        "mapping_id": index.get("mapping_id") or progress.get("mapping_id"),
        **({"drawing_revision": progress["drawing_revision"]} if "drawing_revision" in progress else {}),
        **({"experiment": progress["experiment"]} if "experiment" in progress else {}),
        "issues": progress.get("issues"),
        "error": progress.get("error"),
        "previous_mapping_id": progress.get("previous_mapping_id") or inputs.get("previous_mapping_id"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }


async def _station_manifest_booklets(
    manifest: UploadFile,
    *,
    settings: Any,
    project: str,
    expected: int | None,
) -> list[dict[str, Any]]:
    raw_manifest = await _read_upload(manifest, "station manifest", max_bytes=settings.max_upload_bytes)
    try:
        parsed = json.loads(raw_manifest)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest is invalid JSON") from exc
    if not isinstance(parsed, Mapping) or set(parsed) != {"booklets"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest must contain booklets")
    try:
        from pv_topology.contracts import validate_station_job

        return list(validate_station_job({
            "schema_version": 1,
            "job_id": uuid.uuid4().hex,
            "project": project,
            "expected": expected,
            "booklets": parsed["booklets"],
        })["booklets"])
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest is invalid") from exc


async def _spool_station_files(
    drawings: list[UploadFile],
    booklet_specs: list[dict[str, Any]],
    *,
    settings: Any,
    directory: Path,
) -> tuple[dict[str, Path], dict[str, str]]:
    expected_names = {item["source"] for item in booklet_specs}
    expected_names.update(name for item in booklet_specs for name in item["references"])
    files: dict[str, Path] = {}
    filenames: dict[str, str] = {}
    for upload in drawings:
        filename = Path(upload.filename or "").name
        if filename in files:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Duplicate station file name")
        suffix = _file_suffix(upload, f"station file {filename or 'unknown'}")
        files[filename] = await _spool_upload(
            upload, f"station file {filename}", max_bytes=settings.max_upload_bytes, directory=directory
        )
        filenames[filename] = filename
        if not filename.endswith(suffix):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid station file name")
    if set(files) != expected_names:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest files do not match uploads")
    return files, filenames


def _file_suffix(upload: UploadFile, label: str) -> str:
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must be a PDF, DXF, or DWG file",
        )
    return suffix


async def _spool_upload(upload: UploadFile, label: str, *, max_bytes: int, directory: Path) -> Path:
    path = directory / (secrets.token_hex(16) + ".upload")
    total = 0
    with path.open("wb") as stream:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"{label} exceeds the {max_bytes}-byte limit",
                )
            stream.write(chunk)
    if total == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} is empty",
        )
    return path


async def _read_upload(upload: UploadFile, label: str, *, max_bytes: int) -> bytes:
    with tempfile.TemporaryDirectory(prefix="pv-upload-") as directory:
        path = await _spool_upload(upload, label, max_bytes=max_bytes, directory=Path(directory))
        return path.read_bytes()


def _download_metadata(job_id: str, index: Mapping[str, Any]) -> tuple[str, str]:
    fallback = f"{job_id}-result.bin"
    raw_name = index.get("filename")
    filename = Path(str(raw_name)).name if raw_name else fallback
    filename = "".join(ch for ch in filename if ch.isprintable() and ch not in '\\"/').strip()
    if not filename or filename in {".", ".."}:
        filename = fallback
    declared_type = index.get("content_type")
    media_type = declared_type if isinstance(declared_type, str) and "/" in declared_type else None
    if media_type is None:
        media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    ascii_name = filename.encode("ascii", "ignore").decode() or fallback
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
    return media_type, disposition


def _result_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Published result is unavailable",
    )


def _preview_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Preview is unavailable",
    )


@boundary_adapter
async def _discard_inputs(storage: Any, job_id: str) -> None:
    try:
        await run_in_threadpool(storage.delete_inputs, job_id)
    except API_BOUNDARY_ERRORS as error:
        logger.warning("Could not delete inputs for %s: %s", job_id, type(error).__name__)


async def _store_uploaded_inputs(
    *,
    file_store: Any,
    job_id: str,
    project: str,
    expected: int | None,
    files: Mapping[str, Path],
    filenames: dict[str, str],
    booklets: list[dict[str, Any]],
) -> dict[str, str]:
    try:
        from datetime import datetime, timezone
        from pv_topology.contracts import build_station_job

        contract = {
            "schema_version": "2.0",
            "project": project,
            "expected": expected,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "filenames": filenames,
            "station_job": build_station_job(job_id, project, expected, booklets),
        }
        hashes = await run_in_threadpool(file_store.put_input_files, job_id, files, contract=contract)
    except HTTPException:
        await _discard_inputs(file_store, job_id)
        raise
    except ValueError as exc:
        await _discard_inputs(file_store, job_id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid input files") from exc
    except API_BOUNDARY_ERRORS as exc:
        await _discard_inputs(file_store, job_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Input storage is unavailable",
        ) from exc
    if not isinstance(hashes, Mapping) or set(hashes) != set(files) or not all(
        isinstance(value, str) for value in hashes.values()
    ):
        await _discard_inputs(file_store, job_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Input storage returned an invalid index",
        )
    return dict(hashes)


async def _persist_uploaded_job(
    request: Request,
    *,
    operation: str,
    plant_id: str | None,
    project: str,
    expected: int | None,
    files: Mapping[str, Path],
    filenames: dict[str, str],
    booklets: list[dict[str, Any]],
    owner: str,
) -> JSONResponse:
    services = _services(request)
    repo = await run_in_threadpool(services.repository_instance)
    if plant_id is not None and not plant_id.strip():
        raise HTTPException(status_code=422, detail="Plant ID is invalid")
    idempotency_key = _idempotency_key(request)
    request_digest = None
    if idempotency_key is not None:
        request_digest = _request_digest({
            "operation": operation,
            "project": project,
            "expected": expected,
            "plant_id": plant_id,
            "filenames": filenames,
            "files": await run_in_threadpool(_file_digests, files),
            "booklets": booklets,
        })
        existing = await run_in_threadpool(repo.get_job_request, owner, operation, idempotency_key)
        if existing is not None:
            if existing["request_digest"] != request_digest:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key was already used for a different request",
                )
            job = await run_in_threadpool(repo.get, existing["job_id"], owner=owner)
            if job is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
            return _job_response(job, replayed=True)
    file_store = await run_in_threadpool(services.storage_instance)
    job_id = uuid.uuid4().hex
    hashes = await _store_uploaded_inputs(
        file_store=file_store,
        job_id=job_id,
        project=project,
        expected=expected,
        files=files,
        filenames=filenames,
        booklets=booklets,
    )

    try:
        stored_job_id, created = await run_in_threadpool(
            repo.create,
            owner,
            project,
            job_id,
            hashes,
            expected,
            plant_id=plant_id,
            operation=operation,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
        )
    except JobIdempotencyConflict as exc:
        await _discard_inputs(file_store, job_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used for a different request",
        ) from exc
    except API_BOUNDARY_ERRORS:
        await _discard_inputs(file_store, job_id)
        raise
    if not created:
        await _discard_inputs(file_store, job_id)
        job = await run_in_threadpool(repo.get, stored_job_id, owner=owner)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        return _job_response(job, replayed=True)
    try:
        await run_in_threadpool(services.enqueue_callable(), job_id)
    except HTTPException as exc:
        aborted = await _abort_enqueue(repo, job_id, owner)
        if aborted:
            await _discard_inputs(file_store, job_id)
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"message": "Job was saved but could not be queued", "job_id": job_id},
            ) from exc
        raise
    except API_BOUNDARY_ERRORS as exc:
        aborted = await _abort_enqueue(repo, job_id, owner)
        if aborted:
            await _discard_inputs(file_store, job_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "Job was saved but could not be queued", "job_id": job_id},
        ) from exc

    job = await run_in_threadpool(repo.get, job_id, owner=owner)
    if job is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Job could not be read")
    return _job_response(job)


@boundary_adapter
async def _abort_enqueue(repo: CleanupRepository, job_id: str, owner: str) -> bool:
    try:
        return bool(await run_in_threadpool(repo.abort_enqueue, job_id, owner, "enqueue_failed"))
    except AttributeError:
        raise
    except API_BOUNDARY_ERRORS as error:
        logger.warning("Could not abort enqueue for %s: %s", job_id, type(error).__name__)
        return False


async def _persist_association_job(
    request: Request,
    *,
    owner: str,
    plant_id: str,
    project: str,
    drawing_job_id: str,
    own_drawing_job: bool,
    previous_mapping_id: str | None = None,
    operation: str = "create",
    idempotency_key: str | None = None,
    request_digest: str | None = None,
    drawing_job: Mapping[str, Any] | None = None,
) -> JSONResponse:
    services = _services(request)
    repo = await run_in_threadpool(services.repository_instance)
    run_id = uuid.uuid4().hex
    inputs: dict[str, Any] = {
        "kind": "association",
        "plant_id": plant_id,
        "drawing_job_id": drawing_job_id,
        "own_drawing_job": own_drawing_job,
    }
    if previous_mapping_id:
        inputs["previous_mapping_id"] = previous_mapping_id
    try:
        stored_run_id, created = await run_in_threadpool(
            repo.create_association_run,
            owner,
            project,
            run_id,
            inputs,
            drawing_job=drawing_job,
            idempotency_key=idempotency_key,
            plant_id=plant_id,
            operation=operation,
            request_digest=request_digest,
        )
    except DrawingPlantMismatch as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AssociationIdempotencyConflict as exc:
        if drawing_job is not None:
            await _discard_inputs(services.storage_instance(), drawing_job_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used for a different request",
        ) from exc
    except API_BOUNDARY_ERRORS:
        if drawing_job is not None:
            await _discard_inputs(services.storage_instance(), drawing_job_id)
        raise
    if not created:
        if drawing_job is not None:
            await _discard_inputs(services.storage_instance(), drawing_job_id)
        job = await run_in_threadpool(repo.get, stored_run_id, owner=owner)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Association run not found")
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=jsonable_encoder(_association_view(job)),
            headers={
                "Location": f"/associations/{stored_run_id}",
                "Idempotency-Replayed": "true",
            },
        )

    if drawing_job is not None:
        try:
            await run_in_threadpool(services.enqueue_callable(), drawing_job_id)
        except HTTPException as exc:
            await _abort_enqueue(repo, drawing_job_id, owner)
            await _abort_enqueue(repo, run_id, owner)
            await _discard_inputs(services.storage_instance(), drawing_job_id)
            if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "message": "Drawing job was saved but could not be queued",
                        "run_id": run_id,
                        "drawing_job_id": drawing_job_id,
                    },
                ) from exc
            raise
        except API_BOUNDARY_ERRORS as exc:
            await _abort_enqueue(repo, drawing_job_id, owner)
            await _abort_enqueue(repo, run_id, owner)
            await _discard_inputs(services.storage_instance(), drawing_job_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "message": "Drawing job was saved but could not be queued",
                    "run_id": run_id,
                    "drawing_job_id": drawing_job_id,
                },
            ) from exc

    try:
        await run_in_threadpool(services.association_enqueue_callable(), run_id)
    except HTTPException as exc:
        aborted = await _abort_enqueue(repo, run_id, owner)
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            detail: dict[str, Any] = {
                "message": "Association run was saved but could not be queued",
                "run_id": run_id,
                "drawing_job_id": drawing_job_id,
            }
            if aborted:
                detail["queued"] = False
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc
        raise
    except API_BOUNDARY_ERRORS as exc:
        await _abort_enqueue(repo, run_id, owner)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "Association run was saved but could not be queued",
                "run_id": run_id,
                "drawing_job_id": drawing_job_id,
            },
        ) from exc
    job = await run_in_threadpool(repo.get, run_id, owner=owner)
    if job is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Association run could not be read")
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=jsonable_encoder(_association_view(job)),
        headers={"Location": f"/associations/{run_id}"},
    )


def create_app(
    settings: Any | None = None,
    *,
    repository: Any | None = None,
    storage: Any | None = None,
    enqueue: Callable[[str], Any] | None = None,
    association_enqueue: Callable[[str], Any] | None = None,
    api_tokens: Mapping[str, Any] | None = None,
) -> FastAPI:
    services = _Services(
        settings=settings,
        api_tokens=api_tokens,
        repository=repository,
        storage=storage,
        enqueue=enqueue,
        association_enqueue=association_enqueue,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            try:
                if storage is None and services.storage is not None:
                    owned_storage, services.storage = services.storage, None
                    await run_in_threadpool(owned_storage.close)
            finally:
                if repository is None and services.repository is not None:
                    owned_repository, services.repository = services.repository, None
                    await run_in_threadpool(owned_repository.close)

    app = FastAPI(title="PV String Topology Service", version="0.1.0", lifespan=lifespan)
    app.state.services = services

    @app.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
    async def create_job(
        request: Request,
        project: str = Form(..., min_length=1, max_length=255),
        source: UploadFile = File(...),
        references: list[UploadFile] | None = File(default=None),
        expected: int | None = Form(default=None, ge=0),
        plant_id: str | None = Form(default=None, max_length=128),
        owner: str = Depends(_current_user),
    ) -> JSONResponse:
        services = _services(request)
        settings = services._require_settings()
        project_name = project.strip()
        if not project_name:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Project is required")
        reference_files = list(references or [])
        if len(reference_files) > settings.max_references:
            raise HTTPException(
                status_code=413,
                detail=f"Too many reference files: maximum is {settings.max_references}",
            )

        with tempfile.TemporaryDirectory(prefix="pv-upload-") as directory:
            upload_dir = Path(directory)
            files: dict[str, Path] = {}
            source_suffix = _file_suffix(source, "source")
            files[f"main{source_suffix}"] = await _spool_upload(
                source, "source", max_bytes=settings.max_upload_bytes, directory=upload_dir
            )
            for position, reference in enumerate(reference_files, start=1):
                label = f"reference {position}"
                suffix = _file_suffix(reference, label)
                files[f"ref{position}{suffix}"] = await _spool_upload(
                    reference, label, max_bytes=settings.max_upload_bytes, directory=upload_dir
                )
            return await _persist_uploaded_job(
                request,
                operation="create_job",
                plant_id=plant_id,
                project=project_name,
                expected=expected,
                files=files,
                filenames={name: Path(upload.filename or name).name
                           for name, upload in zip(files, [source, *reference_files])},
                booklets=[{
                    "booklet_id": "booklet-1",
                    "source": f"main{source_suffix}",
                    "references": [f"ref{index}{Path(upload.filename or '').suffix.lower()}"
                                   for index, upload in enumerate(reference_files, start=1)],
                }],
                owner=owner,
            )

    @app.post("/station-jobs", status_code=status.HTTP_202_ACCEPTED)
    async def create_station_job(
        request: Request,
        project: str = Form(..., min_length=1, max_length=255),
        manifest: UploadFile = File(...),
        drawings: list[UploadFile] | None = File(default=None),
        expected: int | None = Form(default=None, ge=0),
        plant_id: str | None = Form(default=None, max_length=128),
        owner: str = Depends(_current_user),
    ) -> JSONResponse:
        services = _services(request)
        settings = services._require_settings()
        project_name = project.strip()
        if not project_name:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Project is required")
        booklet_specs = await _station_manifest_booklets(
            manifest, settings=settings, project=project_name, expected=expected
        )
        drawing_files = list(drawings or [])
        if len(drawing_files) > settings.max_station_files:
            raise HTTPException(
                status_code=413,
                detail=f"Too many station files: maximum is {settings.max_station_files}",
            )
        with tempfile.TemporaryDirectory(prefix="pv-upload-") as directory:
            upload_dir = Path(directory)
            files, filenames = await _spool_station_files(
                drawing_files, booklet_specs, settings=settings, directory=upload_dir
            )
            return await _persist_uploaded_job(
                request,
                operation="create_station_job",
                plant_id=plant_id,
                project=project_name,
                expected=expected,
                files=files,
                filenames=filenames,
                booklets=booklet_specs,
                owner=owner,
            )

    @app.post("/plants/{plant_id}/associations", status_code=status.HTTP_202_ACCEPTED)
    async def create_association(
        plant_id: str,
        request: Request,
        project: str | None = Form(default=None),
        drawings: list[UploadFile] | None = File(default=None),
        manifest: UploadFile | None = File(default=None),
        drawing_job_id: str | None = Form(default=None),
        expected: int | None = Form(default=None, ge=0),
        owner: str = Depends(_current_user),
    ) -> JSONResponse:
        services = _services(request)
        settings = services._require_settings()
        idempotency_key = _idempotency_key(request)
        plant = canonical_plant_id(plant_id)
        drawing_job_id = drawing_job_id or request.query_params.get("drawing_job_id")
        if not plant or len(plant) > 128:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Plant ID is invalid")
        requested_project = project.strip() if project is not None else None
        if project is not None and not requested_project:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Project is required")

        if drawing_job_id:
            if drawings or manifest is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Provide either drawing_job_id or drawing uploads",
                )
            drawing_job = _owned_job(request, owner, drawing_job_id)
            if _is_association_job(drawing_job):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drawing job not found")
            index = _published_index(drawing_job)
            if index.get("schema_version") != "2.0" or not index.get("version"):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Drawing job is not a published 2.0 snapshot")
            project_name = requested_project or str(drawing_job["project"])
            drawing_version = str(index["version"])
            digest = _request_digest({
                "plant_id": plant,
                "project": project_name,
                "drawing_job_id": drawing_job_id,
                "drawing_version": drawing_version,
            })
            return await _persist_association_job(
                request,
                owner=owner,
                plant_id=plant,
                project=project_name,
                drawing_job_id=drawing_job_id,
                own_drawing_job=False,
                operation="create",
                idempotency_key=idempotency_key,
                request_digest=digest,
            )

        drawing_files = list(drawings or [])
        if not drawing_files:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Drawing uploads are required")
        if len(drawing_files) > settings.max_station_files:
            raise HTTPException(
                status_code=413,
                detail=f"Too many station files: maximum is {settings.max_station_files}",
            )
        project_name = requested_project or f"plant-{plant}"[:255]
        with tempfile.TemporaryDirectory(prefix="pv-association-") as directory:
            upload_dir = Path(directory)
            if manifest is None:
                if len(drawing_files) != 1:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Multiple drawing uploads require a manifest",
                    )
                upload = drawing_files[0]
                suffix = _file_suffix(upload, "drawing")
                source_name = f"source{suffix}"
                files = {
                    source_name: await _spool_upload(
                        upload, "drawing", max_bytes=settings.max_upload_bytes, directory=upload_dir
                    )
                }
                filenames = {source_name: Path(upload.filename or source_name).name}
                booklet_specs = [{"booklet_id": "booklet-1", "source": source_name, "references": []}]
            else:
                booklet_specs = await _station_manifest_booklets(
                    manifest, settings=settings, project=project_name, expected=expected
                )
                files, filenames = await _spool_station_files(
                    drawing_files, booklet_specs, settings=settings, directory=upload_dir
                )
            digest = _request_digest({
                "plant_id": plant,
                "project": project_name,
                "expected": expected,
                "filenames": filenames,
                "files": _file_digests(files),
                "booklets": booklet_specs,
            })
            repo = await run_in_threadpool(services.repository_instance)
            if idempotency_key is not None:
                existing = await run_in_threadpool(
                    repo.get_association_request, owner, plant, "create", idempotency_key
                )
                if existing is not None:
                    if existing["request_digest"] != digest:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Idempotency-Key was already used for a different request",
                        )
                    job = await run_in_threadpool(repo.get, existing["run_id"], owner=owner)
                    if job is None:
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Association run not found")
                    return JSONResponse(
                        status_code=status.HTTP_202_ACCEPTED,
                        content=jsonable_encoder(_association_view(job)),
                        headers={
                            "Location": f"/associations/{existing['run_id']}",
                            "Idempotency-Replayed": "true",
                        },
                    )
            file_store = await run_in_threadpool(services.storage_instance)
            drawing_job_id = uuid.uuid4().hex
            hashes = await _store_uploaded_inputs(
                file_store=file_store,
                job_id=drawing_job_id,
                project=project_name,
                expected=expected,
                files=files,
                filenames=filenames,
                booklets=booklet_specs,
            )
        return await _persist_association_job(
            request,
            owner=owner,
            plant_id=plant,
            project=project_name,
            drawing_job_id=drawing_job_id,
            own_drawing_job=True,
            operation="create",
            idempotency_key=idempotency_key,
            request_digest=digest,
            drawing_job={
                "id": drawing_job_id,
                "project": project_name,
                "inputs": hashes,
                "expected": expected,
            },
        )

    @app.get("/associations/{run_id}")
    def get_association(
        run_id: str, request: Request, owner: str = Depends(_current_user)
    ) -> dict[str, Any]:
        job = _owned_job(request, owner, run_id)
        if not _is_association_job(job):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Association run not found")
        return _association_view(job)

    @app.post("/associations/{run_id}/rematch", status_code=status.HTTP_202_ACCEPTED)
    async def rematch_association(
        run_id: str, request: Request, owner: str = Depends(_current_user)
    ) -> JSONResponse:
        idempotency_key = _idempotency_key(request)
        source = _owned_job(request, owner, run_id)
        if not _is_association_job(source):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Association run not found")
        inputs = source["inputs"]
        drawing_job_id = str(inputs["drawing_job_id"])
        drawing_job = _owned_job(request, owner, drawing_job_id)
        drawing_index = _published_index(drawing_job)
        raw_progress = source.get("progress")
        raw_index = source.get("index")
        progress = dict(raw_progress) if isinstance(raw_progress, Mapping) else {}
        index = dict(raw_index) if isinstance(raw_index, Mapping) else {}
        previous_mapping_id = index.get("mapping_id") or progress.get("previous_mapping_id")
        plant = canonical_plant_id(str(inputs["plant_id"]))
        project = str(source["project"])
        digest = _request_digest({
            "plant_id": plant,
            "project": project,
            "source_run_id": run_id,
            "drawing_job_id": drawing_job_id,
            "drawing_version": str(drawing_index["version"]),
        })
        return await _persist_association_job(
            request,
            owner=owner,
            plant_id=plant,
            project=project,
            drawing_job_id=drawing_job_id,
            own_drawing_job=False,
            previous_mapping_id=str(previous_mapping_id) if previous_mapping_id else None,
            operation="rematch",
            idempotency_key=idempotency_key,
            request_digest=digest,
        )

    @app.post("/associations/{run_id}/cancel")
    @boundary_adapter
    def cancel_association(
        run_id: str, request: Request, owner: str = Depends(_current_user)
    ) -> dict[str, Any]:
        services = _services(request)
        repo = services.repository_instance()
        job = _owned_job(request, owner, run_id)
        if not _is_association_job(job):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Association run not found")
        if job.get("status") == "cancelled":
            return _association_view(job)
        if job.get("status") in TERMINAL_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Association run is already terminal", "status": job.get("status")},
            )
        changed, _was_claimed = repo.cancel_with_claim_state(run_id, owner)
        raw_inputs = job.get("inputs")
        inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        if changed and inputs.get("own_drawing_job"):
            drawing_job_id = str(inputs.get("drawing_job_id") or "")
            child = repo.get(drawing_job_id, owner=owner) if drawing_job_id else None
            if child is not None and child.get("status") not in TERMINAL_STATUSES:
                child_changed, child_claimed = repo.cancel_with_claim_state(drawing_job_id, owner)
                if child_changed and not child_claimed:
                    try:
                        services.storage_instance().delete_inputs(drawing_job_id)
                    except API_BOUNDARY_ERRORS as error:
                        logger.warning(
                            "Could not delete drawing inputs for cancelled association %s: %s",
                            drawing_job_id,
                            type(error).__name__,
                        )
        current = repo.get(run_id, owner=owner)
        if current is not None and current.get("status") == "cancelled":
            return _association_view(current)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": "Association run could not be cancelled", "status": current.get("status") if current else None},
        )

    @app.get("/mappings/{mapping_id}")
    def get_mapping(
        mapping_id: str, request: Request, owner: str = Depends(_current_user)
    ) -> dict[str, Any]:
        record = _services(request).repository_instance().get_mapping(mapping_id, owner=owner)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping not found")
        return dict(record["payload"])

    def mapping_projection(
        mapping_id: str, request: Request, owner: str, project: Callable[..., dict[str, Any]],
    ) -> dict[str, Any]:
        services = _services(request)
        record = services.repository_instance().get_mapping(mapping_id, owner=owner)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping not found")
        try:
            from .association import read_device_snapshot

            snapshot = services.storage_instance().published_snapshot(
                record["drawing_job_id"], record["drawing_index"]
            )
            devices = read_device_snapshot(record["device_payload"], record["plant_id"])
            return project(record["payload"], snapshot, devices)
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping projection item not found") from exc
        except API_BOUNDARY_ERRORS as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Mapping projection is unavailable") from exc

    @app.get("/mappings/{mapping_id}/topology")
    def get_mapping_topology(
        mapping_id: str, request: Request, owner: str = Depends(_current_user),
    ) -> dict[str, Any]:
        from pv_topology.contracts.electrical_tree import project_topology

        return mapping_projection(mapping_id, request, owner, project_topology)

    @app.get("/mappings/{mapping_id}/devices")
    def get_mapping_devices(
        mapping_id: str,
        request: Request,
        inverter_id: str | None = Query(default=None),
        owner: str = Depends(_current_user),
    ) -> dict[str, Any]:
        from .association import project_mapping

        tree = mapping_projection(mapping_id, request, owner, project_mapping)
        if inverter_id:
            inverters = tree.get("inverters")
            selected: Any
            if isinstance(inverters, Mapping):
                selected = {
                    key: value for key, value in inverters.items()
                    if key == inverter_id or (isinstance(value, Mapping) and value.get("id") == inverter_id)
                }
            elif isinstance(inverters, list):
                selected = [
                    value for value in inverters
                    if isinstance(value, Mapping) and (value.get("id") == inverter_id or value.get("uid") == inverter_id)
                ]
            else:
                selected = None
            if not selected or not isinstance(inverters, (Mapping, list)):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inverter not found in mapping")
            tree = {**tree, "inverters": selected}
        return tree

    @app.get("/mappings/{mapping_id}/space")
    def get_mapping_space(
        mapping_id: str, request: Request, owner: str = Depends(_current_user),
    ) -> dict[str, Any]:
        from pv_topology.contracts.association import project_space

        services = _services(request)
        record = services.repository_instance().get_mapping(mapping_id, owner=owner)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping not found")
        try:
            snapshot = services.storage_instance().published_snapshot(
                record["drawing_job_id"], record["drawing_index"]
            )
            return project_space(record["payload"], snapshot)
        except API_BOUNDARY_ERRORS as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Mapping space unavailable") from exc

    @app.get("/mappings/{mapping_id}/modules/{module_uid}")
    def get_mapping_module(
        mapping_id: str,
        module_uid: str,
        request: Request,
        owner: str = Depends(_current_user),
    ) -> dict[str, Any]:
        services = _services(request)
        record = services.repository_instance().get_mapping(mapping_id, owner=owner)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping not found")
        try:
            from .association import lookup_module_mapping

            snapshot = services.storage_instance().published_snapshot(
                record["drawing_job_id"], record["drawing_index"]
            )
            return lookup_module_mapping(record["payload"], snapshot, module_uid)
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found in mapping") from exc
        except API_BOUNDARY_ERRORS as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Module lookup is unavailable") from exc

    @app.get("/plants/{plant_id}/components/{component_id}")
    def get_plant_component(
        plant_id: str,
        component_id: str,
        request: Request,
        mapping_id: str | None = Query(default=None),
        owner: str = Depends(_current_user),
    ) -> dict[str, Any]:
        services = _services(request)
        repo = services.repository_instance()
        plant = canonical_plant_id(plant_id)
        try:
            from .association import get_component, lookup_module_mapping

            component = get_component(repo, owner, plant, component_id)
        except API_BOUNDARY_ERRORS as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Component registry is unavailable") from exc
        if component is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Component not found")
        if mapping_id is None:
            return dict(component)
        record = repo.get_mapping(mapping_id, owner=owner)
        if record is None or record["plant_id"] != plant:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping not found")
        module_uids = [
            module_uid for module_uid, bound_id in record["component_ids"].items()
            if bound_id == component_id
        ]
        electrical = []
        if module_uids:
            try:
                snapshot = services.storage_instance().published_snapshot(
                    record["drawing_job_id"], record["drawing_index"]
                )
                for module_uid in module_uids:
                    try:
                        electrical.append(lookup_module_mapping(record["payload"], snapshot, module_uid))
                    except KeyError:
                        continue
            except API_BOUNDARY_ERRORS as exc:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Component lookup is unavailable") from exc
        return {**dict(component), "mapping_id": mapping_id, "electrical": electrical}

    @app.post("/plants/{plant_id}/components/{component_id}/links", status_code=status.HTTP_201_CREATED)
    def link_plant_component(
        plant_id: str,
        component_id: str,
        payload: ComponentLinkRequest,
        request: Request,
        owner: str = Depends(_current_user),
    ) -> dict[str, Any]:
        services = _services(request)
        repo = services.repository_instance()
        plant = canonical_plant_id(plant_id)
        try:
            from .association import link_component

            binding = link_component(
                repo, owner, plant, component_id, payload.kind, payload.version,
                payload.reference_id, payload.evidence,
            )
        except ValueError as exc:
            message = str(exc)
            if message == "Unknown station component":
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Component not found") from exc
            if "immutably" in message:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message) from exc
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=message) from exc
        except API_BOUNDARY_ERRORS as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Component registry is unavailable"
            ) from exc
        return dict(binding)

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str, request: Request, owner: str = Depends(_current_user)) -> dict[str, Any]:
        return _job_view(_owned_job(request, owner, job_id))

    @app.post("/jobs/{job_id}/cancel")
    @boundary_adapter
    def cancel_job(job_id: str, request: Request, owner: str = Depends(_current_user)) -> dict[str, Any]:
        services = _services(request)
        repo = services.repository_instance()
        job = _owned_job(request, owner, job_id)
        if job.get("status") == "cancelled":
            return _job_view(job)
        if job.get("status") in TERMINAL_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Job is already terminal", "status": job.get("status")},
            )
        changed, was_claimed = repo.cancel_with_claim_state(job_id, owner)
        current = repo.get(job_id, owner=owner)
        if current is None or current.get("owner") != owner:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        if changed and not was_claimed:
            try:
                services.storage_instance().delete_inputs(job_id)
            except API_BOUNDARY_ERRORS as error:
                logger.warning("Could not delete inputs for cancelled job %s: %s", job_id, type(error).__name__)
        if changed or current.get("status") == "cancelled":
            return _job_view(current)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": "Job could not be cancelled", "status": current.get("status")},
        )

    @app.get("/jobs/{job_id}/results")
    def get_results(
        job_id: str,
        request: Request,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1),
        owner: str = Depends(_current_user),
    ) -> Any:
        job = _owned_job(request, owner, job_id)
        services = _services(request)
        settings = services._require_settings()
        if page_size > settings.max_page_size:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"page_size must be between 1 and {settings.max_page_size}",
            )
        index = _published_index(job)
        try:
            return services.storage_instance().result(job_id, index, page=page, page_size=page_size)
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid result request") from exc
        except API_BOUNDARY_ERRORS as exc:
            raise _result_unavailable() from exc

    @app.get("/jobs/{job_id}/preview")
    def get_preview(
        job_id: str,
        request: Request,
        page: int | None = Query(default=None, ge=1),
        page_size: int | None = Query(default=None, ge=1),
        owner: str = Depends(_current_user),
    ) -> Any:
        job = _owned_job(request, owner, job_id)
        services = _services(request)
        settings = services._require_settings()
        if page_size is not None and page_size > settings.max_page_size:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"page_size must be between 1 and {settings.max_page_size}",
            )
        index = _preview_index(job)
        try:
            return services.storage_instance().preview(
                job_id, index, page=page, page_size=page_size
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid preview request") from exc
        except API_BOUNDARY_ERRORS as exc:
            raise _preview_unavailable() from exc

    @app.get("/jobs/{job_id}/preview/download")
    def download_preview(
        job_id: str, request: Request, owner: str = Depends(_current_user)
    ) -> Response:
        job = _owned_job(request, owner, job_id)
        index = _preview_index(job)
        try:
            data = _services(request).storage_instance().download_preview(job_id, index)
        except HTTPException:
            raise
        except API_BOUNDARY_ERRORS as exc:
            raise _preview_unavailable() from exc
        if not isinstance(data, (bytes, bytearray)):
            raise _preview_unavailable()
        media_type, disposition = _download_metadata(job_id, index)
        return Response(
            content=bytes(data),
            media_type=media_type,
            headers={"Content-Disposition": disposition},
        )

    @app.get("/jobs/{job_id}/download")
    def download_result(job_id: str, request: Request, owner: str = Depends(_current_user)) -> Response:
        job = _owned_job(request, owner, job_id)
        index = _published_index(job)
        try:
            data = _services(request).storage_instance().download(job_id, index)
        except HTTPException:
            raise
        except API_BOUNDARY_ERRORS as exc:
            raise _result_unavailable() from exc
        if not isinstance(data, (bytes, bytearray)):
            raise _result_unavailable()
        media_type, disposition = _download_metadata(job_id, index)
        return Response(
            content=bytes(data),
            media_type=media_type,
            headers={"Content-Disposition": disposition},
        )

    return app


app = create_app()
