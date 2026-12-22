"""HTTP boundary for authenticated booklet extraction jobs."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
import logging
import mimetypes
from pathlib import Path
import secrets
import threading
import tempfile
from typing import Any
from urllib.parse import quote
import uuid

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .boundary import API_BOUNDARY_ERRORS
from .protocols import CleanupRepository


logger = logging.getLogger(__name__)


ALLOWED_SUFFIXES = frozenset({".pdf", ".dxf", ".dwg"})
TERMINAL_STATUSES = frozenset({"completed", "completed_with_unresolved", "incomplete", "failed", "cancelled"})


@dataclass
class _Services:
    settings: Any | None = None
    api_tokens: Mapping[str, Any] | None = None
    repository: Any | None = None
    storage: Any | None = None
    enqueue: Callable[[str], Any] | None = None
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
    coverage = snapshot.get("coverage", {})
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
    return {
        "job_id": job["id"], "version": published.get("version"),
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
            "total_units": coverage.get("total_units", progress.get("total_units", 0)),
            "classified_units": coverage.get("classified_units", progress.get("classified_units", 0)),
            "open_issues": snapshot.get("open_issues", progress.get("open_issues", 0)),
            "detail": progress.get("error") if execution == "failed" else progress.get("detail"),
            "total_booklets": len(booklet_progress),
            "completed_booklets": completed_booklets,
            "failed_booklets": failed_booklets,
            "current_booklet": progress.get("booklet_id"),
            "station_phase": progress.get("station_phase", progress.get("phase")),
            "booklets": booklet_progress,
        },
    }


def _preview_index(job: Mapping[str, Any]) -> dict[str, Any]:
    available, _first, _first_version, index = _preview_info(job)
    if not available or index is None:
        current = job.get("status", "unknown")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": "Preview is not available", "status": current},
        )
    return dict(index)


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


async def _persist_uploaded_job(
    request: Request,
    *,
    project: str,
    expected: int | None,
    files: Mapping[str, Path],
    filenames: dict[str, str],
    booklets: list[dict[str, Any]],
    owner: str,
) -> JSONResponse:
    services = _services(request)
    repo = await run_in_threadpool(services.repository_instance)
    file_store = await run_in_threadpool(services.storage_instance)
    job_id = uuid.uuid4().hex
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

    try:
        await run_in_threadpool(repo.create, owner, project, job_id, dict(hashes), expected)
    except API_BOUNDARY_ERRORS:
        await _discard_inputs(file_store, job_id)
        raise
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
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=jsonable_encoder(_job_view(job)),
        headers={"Location": f"/jobs/{job_id}"},
    )


@boundary_adapter
async def _abort_enqueue(repo: CleanupRepository, job_id: str, owner: str) -> bool:
    try:
        return bool(await run_in_threadpool(repo.abort_enqueue, job_id, owner, "enqueue_failed"))
    except AttributeError:
        raise
    except API_BOUNDARY_ERRORS as error:
        logger.warning("Could not abort enqueue for %s: %s", job_id, type(error).__name__)
        return False


def create_app(
    settings: Any | None = None,
    *,
    repository: Any | None = None,
    storage: Any | None = None,
    enqueue: Callable[[str], Any] | None = None,
    api_tokens: Mapping[str, Any] | None = None,
) -> FastAPI:
    services = _Services(
        settings=settings,
        api_tokens=api_tokens,
        repository=repository,
        storage=storage,
        enqueue=enqueue,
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
        owner: str = Depends(_current_user),
    ) -> JSONResponse:
        services = _services(request)
        settings = services._require_settings()
        project_name = project.strip()
        if not project_name:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Project is required")
        raw_manifest = await _read_upload(manifest, "station manifest", max_bytes=settings.max_upload_bytes)
        try:
            parsed = json.loads(raw_manifest)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest is invalid JSON") from exc
        if not isinstance(parsed, Mapping) or set(parsed) != {"booklets"}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest must contain booklets")
        try:
            from pv_topology.contracts import validate_station_job

            booklet_specs = validate_station_job({
                "schema_version": 1,
                "job_id": uuid.uuid4().hex,
                "project": project_name,
                "expected": expected,
                "booklets": parsed["booklets"],
            })["booklets"]
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest is invalid") from exc
        drawing_files = list(drawings or [])
        if len(drawing_files) > settings.max_station_files:
            raise HTTPException(
                status_code=413,
                detail=f"Too many station files: maximum is {settings.max_station_files}",
            )
        expected_names = {item["source"] for item in booklet_specs}
        expected_names.update(name for item in booklet_specs for name in item["references"])
        with tempfile.TemporaryDirectory(prefix="pv-upload-") as directory:
            upload_dir = Path(directory)
            files: dict[str, Path] = {}
            filenames: dict[str, str] = {}
            for upload in drawing_files:
                filename = Path(upload.filename or "").name
                if filename in files:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Duplicate station file name")
                suffix = _file_suffix(upload, f"station file {filename or 'unknown'}")
                files[filename] = await _spool_upload(
                    upload, f"station file {filename}", max_bytes=settings.max_upload_bytes, directory=upload_dir
                )
                filenames[filename] = filename
                if not filename.endswith(suffix):
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid station file name")
            if set(files) != expected_names:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Station manifest files do not match uploads")
            return await _persist_uploaded_job(
                request,
                project=project_name,
                expected=expected,
                files=files,
                filenames=filenames,
                booklets=booklet_specs,
                owner=owner,
            )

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
