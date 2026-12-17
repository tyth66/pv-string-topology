"""HTTP boundary for authenticated booklet extraction jobs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import mimetypes
from pathlib import Path
import secrets
import threading
from typing import Any
from urllib.parse import quote
import uuid

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool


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
                except Exception as exc:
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
                except Exception as exc:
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
                except Exception as exc:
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
            except Exception as exc:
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


def _v2(request: Request) -> bool:
    from email.message import Message

    versions = set()
    for media in request.headers.get("accept", "").split(","):
        item = Message()
        item["Content-Type"] = media
        if item.get_content_type() == "application/json" and item.get_param("version"):
            if item.get_param("q") not in {"0", "0.0", "0.00", "0.000"}:
                versions.add(item.get_param("version"))
    if versions and not versions.intersection({"1", "1.0", "2.0"}):
        raise HTTPException(status_code=406, detail="Unsupported topology contract version")
    return "2.0" in versions


def _requested_index(request: Request, index: dict) -> dict:
    if _v2(request) and index.get("schema_version") != "2.0":
        raise HTTPException(status_code=409, detail="This job has no contract 2.0 snapshot")
    return index


def _job_view(job: Mapping[str, Any], request: Request | None = None) -> dict[str, Any]:
    response = dict(job)
    available, first_available_at, first_version, index = _preview_info(job)
    response["preview_available"] = available
    response["preview_first_available_at"] = first_available_at
    response["preview_first_version"] = first_version
    response["preview_version"] = index.get("version") if index is not None else None
    if request and _v2(request):
        progress = job["progress"]
        published = job.get("index") or {}
        snapshot = published or index or {}
        coverage = snapshot.get("coverage", {})
        return {
            "job_id": job["id"], "version": published.get("version"),
            **{k: response[k] for k in ("project", "status", "expected", "created_at", "updated_at",
                "preview_available", "preview_first_available_at", "preview_first_version", "preview_version")},
            "progress": {
                "total_units": coverage.get("total_units", progress.get("total_units", 0)),
                "classified_units": coverage.get("classified_units", progress.get("classified_units", 0)),
                "open_issues": snapshot.get("open_issues", progress.get("open_issues", 0)),
                "detail": progress.get("detail"),
            },
        }
    return response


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


async def _read_upload(upload: UploadFile, label: str, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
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
        chunks.append(chunk)
    if not chunks:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} is empty",
        )
    return b"".join(chunks)


def _download_metadata(job_id: str, index: Mapping[str, Any]) -> tuple[str, str]:
    fallback = f"{job_id}-result.bin"
    raw_name = index.get("filename")
    filename = Path(str(raw_name)).name if raw_name else fallback
    filename = "".join(ch for ch in filename if ch.isprintable() and ch not in '\\"/').strip()
    if not filename or filename in {".", ".."}:
        filename = fallback
    declared_type = index.get("content_type") or index.get("media_type")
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


async def _discard_inputs(storage: Any, job_id: str) -> None:
    try:
        await run_in_threadpool(storage.delete_inputs, job_id)
    except Exception:
        return


async def _abort_enqueue(repo: Any, job_id: str, owner: str) -> None:
    abort = getattr(repo, "abort_enqueue", None)
    if not callable(abort):
        return
    try:
        await run_in_threadpool(abort, job_id, owner, "enqueue_failed")
    except Exception:
        return


def create_app(
    settings: Any | None = None,
    *,
    repository: Any | None = None,
    storage: Any | None = None,
    enqueue: Callable[[str], Any] | None = None,
    api_tokens: Mapping[str, Any] | None = None,
) -> FastAPI:
    app = FastAPI(title="PV String Topology Service", version="0.1.0")
    app.state.services = _Services(
        settings=settings,
        api_tokens=api_tokens,
        repository=repository,
        storage=storage,
        enqueue=enqueue,
    )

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

        files: dict[str, bytes] = {}
        source_suffix = _file_suffix(source, "source")
        files[f"main{source_suffix}"] = await _read_upload(
            source, "source", max_bytes=settings.max_upload_bytes
        )
        for position, reference in enumerate(reference_files, start=1):
            label = f"reference {position}"
            suffix = _file_suffix(reference, label)
            files[f"ref{position}{suffix}"] = await _read_upload(
                reference, label, max_bytes=settings.max_upload_bytes
            )

        repo = await run_in_threadpool(services.repository_instance)
        file_store = await run_in_threadpool(services.storage_instance)
        job_id = uuid.uuid4().hex

        try:
            options = {}
            if _v2(request):
                from datetime import datetime, timezone

                options["contract"] = {
                    "schema_version": "2.0", "project": project_name, "expected": expected,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "filenames": {name: Path(upload.filename.replace(chr(92), "/")).name
                                  for name, upload in zip(files, [source, *reference_files])},
                }
            hashes = await run_in_threadpool(file_store.put_inputs, job_id, files, **options)
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid input files") from exc
        except Exception as exc:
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
            await run_in_threadpool(repo.create, owner, project_name, job_id, dict(hashes), expected)
        except Exception:
            await _discard_inputs(file_store, job_id)
            raise
        try:
            await run_in_threadpool(services.enqueue_callable(), job_id)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                await _abort_enqueue(repo, job_id, owner)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"message": "Job was saved but could not be queued", "job_id": job_id},
                ) from exc
            raise
        except Exception as exc:
            await _abort_enqueue(repo, job_id, owner)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"message": "Job was saved but could not be queued", "job_id": job_id},
            ) from exc

        job = await run_in_threadpool(repo.get, job_id, owner=owner)
        if job is None:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Job could not be read")
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=jsonable_encoder(_job_view(job, request)),
            headers={"Location": f"/jobs/{job_id}"},
        )

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str, request: Request, owner: str = Depends(_current_user)) -> dict[str, Any]:
        return _job_view(_owned_job(request, owner, job_id), request)

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, request: Request, owner: str = Depends(_current_user)) -> dict[str, Any]:
        services = _services(request)
        repo = services.repository_instance()
        job = _owned_job(request, owner, job_id)
        _v2(request)
        if job.get("status") == "cancelled":
            return _job_view(job, request)
        if job.get("status") in TERMINAL_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "Job is already terminal", "status": job.get("status")},
            )
        changed = bool(repo.cancel(job_id, owner))
        current = repo.get(job_id, owner=owner)
        if current is None or current.get("owner") != owner:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        if changed or current.get("status") == "cancelled":
            return _job_view(current, request)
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
        index = _requested_index(request, _published_index(job))
        try:
            return services.storage_instance().result(job_id, index, page=page, page_size=page_size)
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            if index.get("schema_version") == "2.0":
                raise _result_unavailable() from exc
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Published result is missing") from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid result request") from exc
        except Exception as exc:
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
        index = _requested_index(request, _preview_index(job))
        try:
            return services.storage_instance().preview(
                job_id, index, page=page, page_size=page_size
            )
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            if index.get("schema_version") == "2.0":
                raise _preview_unavailable() from exc
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preview is missing") from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid preview request") from exc
        except Exception as exc:
            raise _preview_unavailable() from exc

    @app.get("/jobs/{job_id}/preview/download")
    def download_preview(
        job_id: str, request: Request, owner: str = Depends(_current_user)
    ) -> Response:
        job = _owned_job(request, owner, job_id)
        index = _requested_index(request, _preview_index(job))
        try:
            data = _services(request).storage_instance().download_preview(job_id, index)
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            if index.get("schema_version") == "2.0":
                raise _preview_unavailable() from exc
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preview is missing") from exc
        except Exception as exc:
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
        index = _requested_index(request, _published_index(job))
        try:
            data = _services(request).storage_instance().download(job_id, index)
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            if index.get("schema_version") == "2.0":
                raise _result_unavailable() from exc
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Published result is missing") from exc
        except Exception as exc:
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
