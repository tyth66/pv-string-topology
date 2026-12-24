"""Task inputs, recoverable workspaces, publication files and versioned topology evidence."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import io
import json
import logging
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from minio import Minio
from minio.error import S3Error
from pymongo import MongoClient
from pymongo.errors import (
    ConnectionFailure,
    DuplicateKeyError,
    ExecutionTimeout,
    NetworkTimeout,
    OperationFailure,
    PyMongoError,
    ServerSelectionTimeoutError,
    WTimeoutError,
)
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from pv_agent.delivery import AcceptedStation, public_delivery_data
from pv_topology.contracts.station_job import booklet_inputs, joint_booklet

from .errors import error_category
from pv_topology.workspace.io import link_drawing, write_json_atomic
from pv_topology.workspace.store import SOURCE_ROOT, bind_station

if TYPE_CHECKING:
    from .settings import ServiceSettings


_SHA256 = "sha256"
_RETRY_ATTEMPTS = 3
_RETRY_DELAY = 0.05

logger = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_SHA256_TEXT = re.compile(r"^[0-9a-fA-F]{64}$")
_BUNDLE_CACHE_ENTRIES = 8
_BUNDLE_CACHE_BYTES = 64 * 1024 * 1024
_RACY_WINDOW_NS = 1_000_000_000

_TRANSIENT_MONGO_CODES = frozenset({
    6, 7, 89, 91, 189, 262, 9001, 10107, 11600, 11602, 13435, 13436,
})
_TRANSIENT_MONGO_LABELS = frozenset({
    "RetryableWriteError", "TransientTransactionError", "UnknownTransactionCommitResult",
})
_TRANSIENT_S3_CODES = frozenset({"InternalError", "RequestTimeout", "ServiceUnavailable", "SlowDown"})

_SERVICE_ERRORS = (
    S3Error, PyMongoError, OSError, ValueError, TypeError, KeyError, RuntimeError,
    TimeoutError, ConnectionError, Urllib3HTTPError,
)

T = TypeVar("T")


class StorageIntegrityError(RuntimeError):
    """Stored content is missing from its manifest or no longer matches its digest."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_stream(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _sha256_file(path: Path) -> tuple[str, int]:
    return _sha256_stream(path)


def _file_identity(info: os.stat_result):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class _WorkSnapshot:
    job_id: str
    root: Path
    digests: dict[tuple[int, ...], str]
    objects: dict[str, dict]
    manifest_digest: str | None


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{label} must be a path-safe identifier")
    return value


def _validate_input_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ValueError("Input names must be plain file names")
    return name


def _validate_relative_path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("Workspace path is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Workspace path must stay inside the task root")
    return path


def _normalize_sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_TEXT.fullmatch(value):
        raise ValueError(f"{label} must be a SHA-256 hex digest")
    return value.lower()


def _secret_value(value: Any) -> str:
    return value.get_secret_value() if hasattr(value, "get_secret_value") else str(value)


def _is_transient(error: BaseException) -> bool:
    if isinstance(error, (ConnectionFailure, NetworkTimeout, ServerSelectionTimeoutError,
                          ExecutionTimeout, WTimeoutError, TimeoutError, ConnectionError,
                          Urllib3HTTPError)):
        return True
    if isinstance(error, OperationFailure):
        return error.code in _TRANSIENT_MONGO_CODES or any(
            error.has_error_label(label) for label in _TRANSIENT_MONGO_LABELS
        )
    if isinstance(error, S3Error):
        status_code = getattr(getattr(error, "response", None), "status", None)
        return error.code in _TRANSIENT_S3_CODES or status_code in {500, 502, 503, 504}
    return False


def _retry_call(operation: Callable[[], T]) -> T:
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            return operation()
        except _SERVICE_ERRORS as error:
            if attempt + 1 >= _RETRY_ATTEMPTS or not _is_transient(error):
                raise
            time.sleep(_RETRY_DELAY * (2 ** attempt))
    raise AssertionError("unreachable")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON number: {value}")


class _HashingReader:
    """Expose a file to MinIO while hashing exactly the bytes it reads."""

    def __init__(self, stream: io.BufferedIOBase) -> None:
        self._stream = stream
        self._digest = hashlib.sha256()
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        self._digest.update(data)
        self._read += len(data)
        return data

    def readinto(self, buffer: Any) -> int:
        count = self._stream.readinto(buffer)
        if count:
            self._digest.update(memoryview(buffer)[:count])
            self._read += count
        return count

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET and offset == 0:
            self._stream.seek(0, io.SEEK_SET)
            self._digest = hashlib.sha256()
            self._read = 0
            return 0
        if (whence == io.SEEK_CUR and offset == 0) or (whence == io.SEEK_SET and offset == self._read):
            return self._read
        raise OSError("MinIO must read the source file sequentially")

    def tell(self) -> int:
        return self._read

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


class Storage:
    """Persist one authorized task's inputs, workspace, checkpoints and published versions."""

    _work_snapshot: _WorkSnapshot | None = None

    def __init__(self, settings: ServiceSettings) -> None:
        self.settings = settings
        self._lock = threading.RLock()
        self._closed = False
        self._bucket_ready = False
        self._bundle_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._bundle_cache_bytes = 0
        self._bucket = str(settings.minio_bucket)
        self._minio = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=_secret_value(settings.minio_secret_key),
            secure=bool(settings.minio_secure),
        )
        self._mongo = MongoClient(
            settings.mongodb_uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=30000,
            retryWrites=True,
            retryReads=True,
        )
        try:
            self._db = self._mongo[settings.mongodb_database]
            self._inputs = self._db["service_inputs"]
        except _SERVICE_ERRORS:
            self.close()
            raise
    # -- lifecycle and indexes -------------------------------------------------

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Storage is closed")

    def _ensure_bucket(self) -> None:
        if self._bucket_ready:
            return
        with self._lock:
            if self._bucket_ready:
                return
            if not _retry_call(lambda: self._minio.bucket_exists(self._bucket)):
                try:
                    _retry_call(lambda: self._minio.make_bucket(self._bucket))
                except S3Error as error:
                    if error.code not in {"BucketAlreadyExists", "BucketAlreadyOwnedByYou"}:
                        raise
            self._bucket_ready = True

    def _prepare(self) -> None:
        self._ensure_open()
        self._ensure_bucket()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._work_snapshot = None
            self._bundle_cache.clear()
            self._bundle_cache_bytes = 0
            try:
                self._mongo.close()
            finally:
                self._minio._http.clear()

    # -- low-level PyMongo and MinIO helpers ---------------------------------

    @staticmethod
    def _find_one(collection: Any, query: dict[str, Any]) -> dict[str, Any] | None:
        return _retry_call(lambda: collection.find_one(query))

    def _stat_object(self, key: str) -> Any | None:
        try:
            return _retry_call(lambda: self._minio.stat_object(self._bucket, key))
        except S3Error as error:
            status_code = getattr(getattr(error, "response", None), "status", None)
            if error.code in {"NoSuchKey", "NoSuchObject", "NotFound"} or status_code == 404:
                return None
            raise

    @staticmethod
    def _object_sha256(info: Any) -> str | None:
        metadata = getattr(info, "metadata", None) or {}
        for key, value in metadata.items():
            name = str(key).lower()
            if name in {"sha256", "x-amz-meta-sha256"} and value:
                return str(value).strip().lower()
        return None

    @staticmethod
    def _close_response(response: Any) -> None:
        close = getattr(response, "close", None)
        if close:
            close()
        release = getattr(response, "release_conn", None)
        if release:
            release()

    def _remote_bytes_and_digest(self, key: str) -> tuple[bytes, str, int]:
        def read() -> tuple[bytes, str, int]:
            response = self._minio.get_object(self._bucket, key)
            try:
                data = response.read()
            finally:
                self._close_response(response)
            return data, _sha256_bytes(data), len(data)

        return _retry_call(read)

    def _remote_digest(self, key: str) -> tuple[str, int]:
        def read() -> tuple[str, int]:
            response = self._minio.get_object(self._bucket, key)
            digest = hashlib.sha256()
            size = 0
            try:
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    digest.update(block)
                    size += len(block)
            finally:
                self._close_response(response)
            return digest.hexdigest(), size

        return _retry_call(read)

    def _verify_existing_object(self, info: Any, key: str, sha256: str, size: int,
                                *, full_check: bool = False) -> None:
        if getattr(info, "size", None) is not None and info.size != size:
            raise StorageIntegrityError(f"Stored object size conflicts with its manifest: {key}")
        remote_sha = self._object_sha256(info)
        if remote_sha is not None and not full_check:
            if remote_sha != sha256:
                raise StorageIntegrityError(f"Stored object digest conflicts with its manifest: {key}")
            return
        actual_sha, actual_size = self._remote_digest(key)
        if actual_size != size or actual_sha != sha256:
            raise StorageIntegrityError(f"Stored object digest conflicts with its manifest: {key}")

    def _verify_stored_object(self, key: str, sha256: str, size: int) -> None:
        info = self._stat_object(key)
        if info is None:
            raise StorageIntegrityError(f"Stored object is missing: {key}")
        self._verify_existing_object(info, key, sha256, size)

    def _delete_object(self, key: str) -> None:
        def remove() -> None:
            try:
                self._minio.remove_object(self._bucket, key)
            except S3Error as error:
                status_code = getattr(getattr(error, "response", None), "status", None)
                if error.code in {"NoSuchKey", "NoSuchObject", "NotFound"} or status_code == 404:
                    return
                raise

        _retry_call(remove)

    def _delete_objects(self, keys: list[str]) -> None:
        if not keys:
            return
        remove_many = getattr(self._minio, "remove_objects", None)
        if not callable(remove_many):
            for key in keys:
                self._delete_object(key)
            return
        from minio.deleteobjects import DeleteObject

        for start in range(0, len(keys), 1000):
            batch = keys[start:start + 1000]

            def remove_batch(batch=batch) -> None:
                errors = list(remove_many(self._bucket, [DeleteObject(name) for name in batch]))
                for error in errors:
                    code = getattr(error, "code", None)
                    if code in {"NoSuchKey", "NoSuchObject", "NotFound"}:
                        continue
                    raise StorageIntegrityError(
                        f"Could not remove stored object: {getattr(error, 'name', '')} ({code})"
                    )

            _retry_call(remove_batch)

    def _put_bytes(self, key: str, data: bytes, sha256: str, *, content_type: str) -> None:
        info = self._stat_object(key)
        if info is not None:
            self._verify_existing_object(info, key, sha256, len(data))
            return

        def upload() -> None:
            self._minio.put_object(
                self._bucket,
                key,
                io.BytesIO(data),
                len(data),
                content_type=content_type,
                metadata={_SHA256: sha256},
            )

        _retry_call(upload)
        stored = self._stat_object(key)
        if stored is None:
            raise RuntimeError(f"Upload did not produce the expected object: {key}")
        if getattr(stored, "size", None) is not None and stored.size != len(data):
            raise StorageIntegrityError(f"Uploaded object size changed: {key}")

    def _put_file(self, key: str, path: Path, sha256: str, size: int, *, content_type: str) -> None:
        info = self._stat_object(key)
        if info is not None:
            self._verify_existing_object(info, key, sha256, size)
            return

        def upload() -> None:
            with path.open("rb") as raw:
                reader = _HashingReader(raw)
                self._minio.put_object(
                    self._bucket,
                    key,
                    reader,
                    size,
                    content_type=content_type,
                    metadata={_SHA256: sha256},
                )
                actual = reader.hexdigest()
            if actual != sha256:
                raise StorageIntegrityError(f"Workspace file changed while it was saved: {path.name}")

        _retry_call(upload)
        stored = self._stat_object(key)
        if stored is None:
            raise RuntimeError(f"Upload did not produce the expected object: {key}")
        if getattr(stored, "size", None) is not None and stored.size != size:
            raise StorageIntegrityError(f"Uploaded object size changed: {key}")

    def _get_bytes(self, key: str, expected_sha: str, expected_size: int | None = None) -> bytes:
        info = self._stat_object(key)
        if info is None:
            raise FileNotFoundError("Stored object is missing")
        if expected_size is not None and getattr(info, "size", None) is not None and info.size != expected_size:
            raise StorageIntegrityError("Stored object size conflicts with its manifest")
        data, actual_sha, actual_size = self._remote_bytes_and_digest(key)
        if expected_size is not None and actual_size != expected_size:
            raise StorageIntegrityError("Stored object size conflicts with its manifest")
        if actual_sha != expected_sha:
            raise StorageIntegrityError("Stored object digest conflicts with its manifest")
        return data

    def _download_to(self, key: str, expected_sha: str, expected_size: int, target: Path) -> None:
        info = self._stat_object(key)
        if info is None:
            raise FileNotFoundError("Stored object is missing")
        if getattr(info, "size", None) is not None and info.size != expected_size:
            raise StorageIntegrityError("Stored object size conflicts with its manifest")
        target.parent.mkdir(parents=True, exist_ok=True)

        def download() -> tuple[str, int]:
            response = self._minio.get_object(self._bucket, key)
            digest = hashlib.sha256()
            size = 0
            try:
                with target.open("wb") as stream:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        stream.write(block)
                        digest.update(block)
                        size += len(block)
            finally:
                self._close_response(response)
            return digest.hexdigest(), size

        actual_sha, actual_size = _retry_call(download)
        if actual_size != expected_size or actual_sha != expected_sha:
            target.unlink(missing_ok=True)
            raise StorageIntegrityError("Stored object digest conflicts with its manifest")

    def put_inputs(self, job_id: str, files: dict[str, bytes], *, contract: dict) -> dict[str, str]:
        """Store immutable task inputs and return their SHA-256 index."""
        return self._store_inputs(job_id, files, contract, from_paths=False)

    def put_input_files(self, job_id: str, files: Mapping[str, Path], *, contract: dict) -> dict[str, str]:
        """Store local inputs without collecting them in memory."""
        return self._store_inputs(job_id, files, contract, from_paths=True)

    @boundary_adapter
    def _store_inputs(self, job_id, files, contract, *, from_paths):
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if not isinstance(files, Mapping) or not files:
            raise ValueError("files must be a non-empty mapping")
        if contract["schema_version"] != "2.0" or set(contract["filenames"]) != set(files):
            raise ValueError("Expected a 2.0 contract covering all input files")
        document = {key: contract[key] for key in ("schema_version", "created_at", "project", "expected")}
        if contract.get("station_job") is not None:
            from pv_topology.contracts import validate_station_job

            station = validate_station_job(contract["station_job"], expected_job_id=job_id)
            registered = {
                name for booklet in station["booklets"] for name in (booklet["source"], *booklet["references"])
            }
            if registered != set(files):
                raise ValueError("Station job files do not match stored task inputs")
            document["station_job"] = station

        rows = {}
        for name, value in files.items():
            _validate_input_name(name)
            if from_paths:
                digest, size = _sha256_file(Path(value))
            else:
                if not isinstance(value, (bytes, bytearray)):
                    raise TypeError("Input file contents must be bytes")
                digest, size = _sha256_bytes(value), len(value)
            if not size:
                raise ValueError("Input files must not be empty")
            rows[name] = {
                "sha256": digest,
                "size": size,
                "object_key": f"jobs/{job_id}/inputs/{digest}/{name}",
                "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                "filename": contract["filenames"][name],
            }
        hashes = {name: row["sha256"] for name, row in rows.items()}
        document.update(_id=job_id, job_id=job_id, files=rows, sha256=_sha256_bytes(_canonical_json(hashes)))
        self._prepare()

        # Claim the complete key set before uploading. Only this writer may roll it back.
        identity = {"_id": job_id}
        reservation = {**identity, "upload_id": uuid4().hex}
        try:
            _retry_call(lambda: self._inputs.update_one(
                identity, {"$setOnInsert": {**document, **reservation}}, upsert=True
            ))
        except DuplicateKeyError:
            logger.debug("Input reservation already exists for %s", job_id)
        stored = self._find_one(self._inputs, identity)
        owned = stored == {**document, **reservation}
        if not owned and stored != document:
            raise ValueError("Inputs for this job are already fixed to different content or contract")
        try:
            for name, row in rows.items():
                key = row["object_key"]
                if from_paths:
                    self._put_file(key, Path(files[name]), row["sha256"], row["size"], content_type=row["content_type"])
                else:
                    self._put_bytes(key, bytes(files[name]), row["sha256"], content_type=row["content_type"])
            if owned:
                _retry_call(lambda: self._inputs.update_one(reservation, {"$unset": {"upload_id": ""}}))
                if self._find_one(self._inputs, identity) != document:
                    raise StorageIntegrityError("Input registration was interrupted")
        except _SERVICE_ERRORS:
            if owned:
                current = self._find_one(self._inputs, identity)
                if current == document:
                    return hashes
                if current == stored:
                    try:
                        self.delete_inputs(job_id)
                    except _SERVICE_ERRORS:
                        try:
                            _retry_call(lambda: self._inputs.update_one(
                                identity, {"$set": {"cleanup_pending": True, "cleanup_updated_at": time.time()}}
                            ))
                        except _SERVICE_ERRORS as marker_error:
                            logger.warning("Could not mark failed upload %s for cleanup: %s", job_id, type(marker_error).__name__)
            raise
        return hashes

    @boundary_adapter
    def delete_inputs(self, job_id: str) -> None:
        """Durably remove stored inputs, leaving a pending marker on partial failure."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        stored = self._find_one(self._inputs, {"_id": job_id})
        if stored is None:
            return
        failure: Exception | None = None
        try:
            _retry_call(lambda: self._inputs.update_one(
                {"_id": job_id},
                {"$set": {"cleanup_pending": True, "cleanup_updated_at": time.time()}},
            ))
        except _SERVICE_ERRORS as error:
            failure = error
        for row in (stored.get("files") or {}).values():
            key = row.get("object_key") if isinstance(row, Mapping) else None
            if isinstance(key, str) and key:
                try:
                    self._delete_object(key)
                except _SERVICE_ERRORS as error:
                    if failure is None:
                        failure = error
        if failure is not None:
            try:
                _retry_call(lambda: self._inputs.update_one(
                    {"_id": job_id},
                    {"$set": {"cleanup_pending": True, "cleanup_updated_at": time.time()}},
                ))
            except _SERVICE_ERRORS as marker_error:
                logger.warning("Could not preserve cleanup marker for %s: %s", job_id, type(marker_error).__name__)
            raise failure
        _retry_call(lambda: self._inputs.delete_one({"_id": job_id}))

    @boundary_adapter
    def cleanup_pending_inputs(self, limit: int = 50) -> dict[str, Any]:
        """Retry durable input deletions for failed uploads or orphaned registrations."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        self._prepare()
        cursor = self._inputs.find({"cleanup_pending": True}).sort("cleanup_updated_at", 1).limit(limit)
        documents = list(cursor)[:limit]
        report: dict[str, Any] = {"scanned": len(documents), "cleaned": [], "failed": []}
        for document in documents:
            job_id = document.get("_id") if isinstance(document, Mapping) else None
            if not isinstance(job_id, str):
                continue
            try:
                self.delete_inputs(job_id)
            except _SERVICE_ERRORS as error:
                report["failed"].append({"job_id": job_id, "error": type(error).__name__,
                                         "error_category": error_category(error)})
            else:
                report["cleaned"].append(job_id)
        return report

    def _read_inputs(self, job_id: str) -> dict[str, Any]:
        stored = self._find_one(self._inputs, {"_id": job_id})
        if stored is None or "upload_id" in stored:
            raise FileNotFoundError("Task inputs are not stored")
        if stored.get("schema_version") != "2.0":
            raise StorageIntegrityError("Unsupported input contract")
        return stored

    @staticmethod
    def _snapshot_json(
        root: Path,
        snapshot_files: Mapping[str, Mapping[str, Any]],
        relative: str,
    ) -> dict:
        entry = snapshot_files.get(relative)
        if entry is None:
            raise ValueError(f"Workspace is missing required artifact: {relative}")
        path = root.joinpath(*PurePosixPath(relative).parts)
        raw = path.read_bytes()
        digest = _sha256_bytes(raw)
        if digest != entry.get("sha256"):
            raise RuntimeError(f"Workspace file changed while it was saved: {relative}")
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError(f"Workspace artifact is not valid JSON: {relative}") from error
        if not isinstance(parsed, Mapping):
            raise ValueError(f"Workspace artifact must be a JSON object: {relative}")
        return dict(parsed)

    def _capture_preview(self, job_id, root, snapshot_files, task_id, inputs, booklet_id):
        from pv_topology.contracts import ARTIFACT_PATHS

        prefix = ""
        if booklet_id is not None:
            prefix = f"booklets/{_validate_input_name(booklet_id)}/"

        data = {}
        for role in ("result", "topology", "issues", "manifest", "task", "units", "settings"):
            path = "settings.json" if role == "settings" else ARTIFACT_PATHS[role]
            data[role] = self._snapshot_json(root, snapshot_files, f"{prefix}runs/{task_id}/{path}")
        if data["result"]["task_id"] != task_id:
            raise ValueError("Preview result belongs to a different task")
        data["scope"] = data.pop("units")
        task = data.pop("task")
        if booklet_id is not None:
            booklets = inputs["station_job"]["booklets"]
            booklet = next((row for row in booklets if row["booklet_id"] == booklet_id), None)
            if booklet is None:
                raise ValueError("Preview belongs to an unknown booklet")
            if len(task["sources"]) > 1 + len(booklet["references"]):
                booklet = joint_booklet(booklets, booklet)
            inputs = booklet_inputs(inputs, booklet)
            inputs["booklet_id"] = booklet_id
        origin = f"{prefix}runs/{task_id}/{SOURCE_ROOT}"
        source_root = root / prefix
        if origin in snapshot_files:
            source_root = Path(self._snapshot_json(root, snapshot_files, origin)["root"])
        public = public_delivery_data(data, task=task, root=source_root)
        index = self._save_bundle(job_id, public, inputs, preview=True)
        if booklet_id is not None:
            index["booklet_id"] = booklet_id
        return index

    def save_work(
        self,
        job_id: str,
        root: Path,
        *,
        preview_task_id: str | None = None,
        preview_booklet_id: str | None = None,
        recovery_writer: Callable[[str], None],
    ) -> dict[str, Any] | None:
        """Snapshot a task-exclusive working directory and its structured JSON artifacts."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if preview_task_id is not None:
            preview_task_id = _validate_identifier(preview_task_id, "task_id")
        try:
            resolved = Path(root).resolve(strict=True)
        except FileNotFoundError as error:
            raise ValueError("Workspace root does not exist") from error
        if not resolved.is_dir():
            raise ValueError("Workspace root must be a directory")
        self._prepare()
        now_ns = time.time_ns()

        previous = self._work_snapshot
        if previous is None or previous.job_id != job_id or previous.root != resolved:
            previous = _WorkSnapshot(job_id, resolved, {}, {}, None)
        input_document = self._read_inputs(job_id)
        digests: dict[tuple[int, ...], str] = {}
        directories: list[str] = []
        snapshot_files: dict[str, dict[str, Any]] = {}
        for directory, names, filenames in os.walk(resolved, topdown=True, followlinks=False):
            current = Path(directory)
            relative_directory = current.relative_to(resolved)
            for name in list(names):
                path = current / name
                if path.is_symlink():
                    raise ValueError("Workspace must not contain symbolic links")
            if current.parent.name == "runs" and "first_measurement" in names:
                names.remove("first_measurement")
            if ".artifacts" in names:
                names.remove(".artifacts")
            names.sort()
            filenames.sort()
            for name in filenames:
                path = current / name
                stats = path.lstat()
                if stat.S_ISLNK(stats.st_mode) or not stat.S_ISREG(stats.st_mode):
                    raise ValueError("Workspace must contain only regular files and directories")
                relative = (relative_directory / name).as_posix()
                parts = _validate_relative_path(relative).parts
                if (len(parts) >= 3 and parts[-3] == "regions"
                        and parts[-1].startswith("prepared-cache-")
                        and parts[-1].endswith(".json")):
                    continue
                identity = _file_identity(stats)
                digest = digests.get(identity)
                if digest is None and identity in previous.digests:
                    recent = max(stats.st_mtime_ns, stats.st_ctime_ns) + _RACY_WINDOW_NS >= now_ns
                    if not recent:
                        digest = previous.digests[identity]
                    else:
                        current_digest, _ = _sha256_stream(path)
                        if current_digest == previous.digests[identity]:
                            digest = current_digest
                if digest is None:
                    digest, _ = _sha256_file(path)
                    if _file_identity(path.lstat()) != identity:
                        raise RuntimeError(f"Workspace file changed while it was saved: {relative}")
                digests[identity] = digest
                snapshot_files[relative] = {"sha256": digest, "size": stats.st_size}
            if current != resolved:
                directories.append(relative_directory.as_posix())

        input_binding = {name: row["sha256"] for name, row in input_document["files"].items()}
        for name, digest in input_binding.items():
            if snapshot_files.get(name, {}).get("sha256") != digest:
                raise ValueError("Workspace inputs are missing or differ from the stored inputs")

        objects = {}
        for name, row in input_document["files"].items():
            snapshot_files[name].update(object_key=row["object_key"], content_type=row["content_type"])
            objects[row["sha256"]] = snapshot_files[name]
        for relative, row in snapshot_files.items():
            digest = row["sha256"]
            known = objects.get(digest) or previous.objects.get(digest)
            if known is None:
                key = f"jobs/{job_id}/work/objects/{digest}"
                content_type = mimetypes.guess_type(relative)[0] or "application/octet-stream"
                self._put_file(key, resolved / relative, digest, row["size"], content_type=content_type)
                row.update(object_key=key, content_type=content_type)
            elif relative not in input_binding:
                row.update(object_key=known["object_key"], content_type=known["content_type"])
            objects[digest] = row
        manifest = {
            "job_id": job_id,
            "root": str(resolved),
            "directories": sorted(directories),
            "files": snapshot_files,
            "inputs": input_binding,
        }
        raw = _canonical_json(manifest)
        digest = _sha256_bytes(raw)
        key = f"jobs/{job_id}/work/manifests/{digest}.json"
        if previous.manifest_digest != digest:
            self._put_bytes(key, raw, digest, content_type="application/json")
        recovery_writer(digest)
        self._work_snapshot = _WorkSnapshot(job_id, resolved, digests, objects, digest)
        if preview_task_id is not None:
            return self._capture_preview(
                job_id, resolved, snapshot_files, preview_task_id, input_document, preview_booklet_id
            )
        return None

    @staticmethod
    def _replace_directory(staging: Path, target: Path) -> None:
        backup: Path | None = None
        if target.exists():
            if not target.is_dir() or target.is_symlink():
                raise ValueError("Workspace root must be a directory")
            backup = target.parent / f".{target.name}.old-{uuid4().hex}"
            os.replace(target, backup)
        completed = False
        try:
            os.replace(staging, target)
            completed = True
        finally:
            if not completed and backup is not None and not target.exists():
                os.replace(backup, target)
        if backup is not None:
            shutil.rmtree(backup)

    def restore(
        self, job_id: str, inputs: dict[str, str], root: Path, *, recovery_digest: str | None = None
    ) -> dict[str, Any]:
        """Restore verified inputs and evidence under the receiving worker task root."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if not isinstance(inputs, Mapping) or not inputs:
            raise ValueError("inputs must be a non-empty hash mapping")
        requested_inputs = {
            _validate_input_name(name): _normalize_sha(digest, f"input digest for {name}")
            for name, digest in inputs.items()
        }
        target = Path(root).resolve(strict=False)
        self._prepare()

        input_document = self._read_inputs(job_id)
        stored_inputs = {
            name: row["sha256"] for name, row in (input_document.get("files") or {}).items()
        }
        if requested_inputs != stored_inputs:
            raise ValueError("Input hashes do not match the stored task inputs")

        digest = recovery_digest
        if digest:
            digest = _normalize_sha(digest, "recovery digest")
            key = f"jobs/{job_id}/work/manifests/{digest}.json"
            work = json.loads(self._get_bytes(key, digest))
            if work["job_id"] != job_id:
                raise StorageIntegrityError("Recovery manifest belongs to another job")
        else:
            work = None
        if work is not None:
            origin = Path(work["root"])
            if origin != target and (origin.name != job_id or target.name != job_id):
                raise ValueError("Workspace must be restored to the same job directory")
            if work["inputs"] != stored_inputs:
                raise StorageIntegrityError("Saved workspace is bound to different inputs")

        files: dict[str, dict[str, Any]] = {}
        for name, row in (input_document.get("files") or {}).items():
            _validate_input_name(name)
            files[name] = {
                "sha256": row["sha256"],
                "size": int(row["size"]),
                "object_key": row["object_key"],
                "content_type": row["content_type"],
            }
        drawings = {}
        for booklet in input_document.get("station_job", {}).get("booklets", []):
            for name in (booklet["source"], *booklet["references"]):
                drawings[f"booklets/{booklet['booklet_id']}/{name}"] = name
            drawings[f"station-review/{booklet['source']}"] = booklet["source"]
        directories: set[str] = set()
        if work is not None:
            for directory in work.get("directories") or []:
                normalized = _validate_relative_path(directory).as_posix()
                directories.add(normalized)
            for relative, row in (work.get("files") or {}).items():
                normalized = _validate_relative_path(relative).as_posix()
                item = {
                    "sha256": row["sha256"],
                    "size": int(row["size"]),
                    "object_key": row["object_key"],
                    "content_type": row["content_type"],
                }
                original = drawings.get(normalized, normalized)
                if original in stored_inputs:
                    if files[original]["sha256"] != item["sha256"] or files[original]["size"] != item["size"]:
                        raise StorageIntegrityError("Workspace file conflicts with a task input")
                    files[normalized] = files[original]
                else:
                    files[normalized] = item

        target.parent.mkdir(parents=True, exist_ok=True)
        staging_path = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target.parent))
        staging: Path | None = staging_path
        try:
            for directory in sorted(directories):
                staging_path.joinpath(*PurePosixPath(directory).parts).mkdir(parents=True, exist_ok=True)
            downloaded: dict[tuple[str, int], Path] = {}
            for relative, row in files.items():
                destination = staging_path / relative
                source = downloaded.get((row["sha256"], row["size"]))
                if relative in drawings:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    link_drawing(staging_path / drawings[relative], destination)
                elif source is not None and relative not in stored_inputs:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
                else:
                    self._download_to(row["object_key"], row["sha256"], row["size"], destination)
                    downloaded[row["sha256"], row["size"]] = destination
            if work is not None and origin != target:
                # A task may move more than once. Keep the directory used to produce its signed-off evidence.
                for relative in files:
                    path = PurePosixPath(relative)
                    if not path.match("runs/*/task.json"):
                        continue
                    marker = staging_path / path.with_name(SOURCE_ROOT)
                    if not marker.exists():
                        write_json_atomic(marker, {"root": str(origin / path.parents[2])})
            bind_station(staging_path, job_id, input_document)
            identities = {
                _file_identity((staging_path / relative).lstat()): row["sha256"]
                for relative, row in files.items() if relative != ".station-inputs.json"
            }
            self._replace_directory(staging_path, target)
            staging = None
            self._work_snapshot = _WorkSnapshot(
                job_id, target, identities, {row["sha256"]: row for row in files.values()}, digest
            )
        finally:
            if staging is not None:
                try:
                    shutil.rmtree(staging)
                except OSError as cleanup_error:
                    logger.warning("Could not remove restore staging %s: %s", staging.name, type(cleanup_error).__name__)
        return input_document

    # -- publication, paged queries and downloads -----------------------------

    def _save_bundle(self, job_id, data, inputs, *, preview=False):
        from pv_topology.contracts.bundle import build_bundle

        if preview:
            from pv_topology.contracts.station import compile_station

            snapshot = compile_station(job_id, data, inputs, preview=True)
            bundle = build_bundle(job_id, snapshot, inputs["created_at"])
        else:
            for item in inputs["files"].values():
                self._verify_stored_object(item["object_key"], item["sha256"], item["size"])
            bundle = data.bundle(job_id, inputs)
        manifest = bundle["manifest.json"]
        version = manifest["version"]
        namespace = "previews" if preview else "published"
        prefix = f"jobs/{job_id}/{namespace}/{version}/"
        archive = getattr(data, "archive", None)
        if archive:
            for name, contents in archive.items():
                media = "application/json" if name.endswith(".json") else "application/gzip"
                self._put_bytes(prefix + "private/" + name, contents, _sha256_bytes(contents), content_type=media)
        for name, body in bundle.items():
            raw = _canonical_json(body)
            digest = _sha256_bytes(raw)
            self._put_bytes(prefix + name, raw, digest, content_type="application/json")
        report = bundle["report.json"]
        index = {
            "schema_version": "2.0", "job_id": job_id, "version": version,
            "preview": preview, "status": report["status"], "total": report["summary"]["string_count"],
            "filename": f"{job_id}-{namespace}.json", "content_type": "application/json",
            "object_key": prefix + "manifest.json", "sha256": _sha256_bytes(_canonical_json(manifest)),
            "coverage": report["coverage"], "open_issues": sum(
                item["status"] == "open" for item in bundle["issues.json"]["issues"]
            ),
        }
        return index

    @staticmethod
    def _bundle_entry_bytes(entry: Mapping[str, Any]) -> int:
        return int(entry["raw_size"]) + sum(len(data) for data in entry["downloads"].values())

    def _cache_bundle_entry(self, cache_key: tuple[Any, ...], entry: dict[str, Any]) -> None:
        with self._lock:
            previous = self._bundle_cache.pop(cache_key, None)
            if previous is not None:
                self._bundle_cache_bytes -= self._bundle_entry_bytes(previous)
            if entry["raw_size"] > _BUNDLE_CACHE_BYTES:
                return
            self._bundle_cache[cache_key] = entry
            self._bundle_cache_bytes += self._bundle_entry_bytes(entry)
            while (len(self._bundle_cache) > _BUNDLE_CACHE_ENTRIES
                   or self._bundle_cache_bytes > _BUNDLE_CACHE_BYTES):
                _, evicted = self._bundle_cache.popitem(last=False)
                self._bundle_cache_bytes -= self._bundle_entry_bytes(evicted)

    def _cached_objects_valid(self, objects: list[tuple[str, str, int]]) -> bool:
        for key, expected_sha, expected_size in objects:
            info = self._stat_object(key)
            if info is None:
                return False
            if getattr(info, "size", None) is not None and info.size != expected_size:
                return False
            remote_sha = self._object_sha256(info)
            if remote_sha is None or remote_sha != expected_sha:
                return False
        return True

    def _load_bundle(self, job_id, index, preview) -> dict[str, Any]:
        from pv_topology.contracts.bundle import read_bundle

        self._prepare()
        job_id = _validate_identifier(job_id, "job_id")
        if index.get("schema_version") != "2.0":
            raise StorageIntegrityError("Unsupported publication index")
        version = _validate_identifier(index["version"], "version")
        namespace = "previews" if preview else "published"
        prefix = f"jobs/{job_id}/{namespace}/{version}/"
        key = prefix + "manifest.json"
        if index.get("job_id") != job_id or index.get("object_key") != key:
            raise StorageIntegrityError("Snapshot index belongs to another task or version")
        cache_key = (
            job_id, bool(preview), version, index.get("sha256"), key,
            index.get("preview"), index.get("total"), index.get("status"),
            index.get("booklet_id"),
        )
        with self._lock:
            cached = self._bundle_cache.get(cache_key)
            if cached is not None:
                self._bundle_cache.move_to_end(cache_key)
        if cached is not None:
            if self._cached_objects_valid(cached["objects"]):
                return cached
            with self._lock:
                removed = self._bundle_cache.pop(cache_key, None)
                if removed is not None:
                    self._bundle_cache_bytes -= self._bundle_entry_bytes(removed)

        raw = self._get_bytes(key, index["sha256"])
        try:
            manifest = json.loads(raw)
            if (index.get("preview") is not preview or manifest["version"] != version
                    or manifest["job_id"] != job_id):
                raise StorageIntegrityError("Unexpected manifest identity")
            bundle = {"manifest.json": manifest}
            objects = [(key, index["sha256"], len(raw))]
            for item in manifest["artifacts"]:
                name = item["file"]
                if name not in {"topology.json", "evidence.json", "issues.json", "report.json"} or name in bundle:
                    raise StorageIntegrityError("Unexpected snapshot file")
                body = self._get_bytes(prefix + name, item["sha256"], item["size_bytes"])
                bundle[name] = json.loads(body)
                objects.append((prefix + name, item["sha256"], item["size_bytes"]))
            snapshot = read_bundle(bundle, preview=preview)
            for proof in snapshot.evidence.get("source_reviews", []):
                review_id = _normalize_sha(proof["review_id"], "review ID")
                names = set(proof["archive"])
                expected = {"baseline.json"}
                if "replay_id" in proof:
                    expected.update({"replay.json", "scripts.tar.gz"})
                engine_proofs = {name for name in names if re.fullmatch(r"engine-[0-9a-f]{64}\.json", name)}
                if not expected <= names or names - expected - engine_proofs:
                    raise StorageIntegrityError("Incomplete drawing fact archive")
                for name, item in proof["archive"].items():
                    private_key = prefix + f"private/{review_id}/{name}"
                    self._verify_stored_object(private_key, item["sha256"], item["size"])
                    objects.append((private_key, item["sha256"], item["size"]))
            if (len(snapshot.topology["strings"]) != index["total"]
                    or snapshot.report["status"] != index["status"]):
                raise StorageIntegrityError("Snapshot summary differs from the selected version")
        except StorageIntegrityError:
            raise
        except (KeyError, ValueError, TypeError) as error:
            raise StorageIntegrityError("Invalid topology snapshot") from error
        entry = {
            "bundle": bundle,
            "snapshot": snapshot,
            "objects": objects,
            "raw_size": sum(item[2] for item in objects),
            "downloads": {},
            "cache_key": cache_key,
        }
        self._cache_bundle_entry(cache_key, entry)
        return entry

    def _read_bundle(self, job_id, index, preview):
        entry = self._load_bundle(job_id, index, preview)
        return entry["bundle"], entry["snapshot"]

    def _bundle_download(self, job_id, index, preview):
        entry = self._load_bundle(job_id, index, preview)
        download_key = (bool(preview), index.get("booklet_id"))
        cached = entry["downloads"].get(download_key)
        if cached is not None:
            return cached
        if preview:
            bundle = {
                **entry["bundle"],
                "preview": True,
                "version": index["version"],
                "status": entry["snapshot"].report["status"],
            }
            if "booklet_id" in index:
                bundle["booklet_id"] = index["booklet_id"]
        else:
            bundle = entry["bundle"]
        data = _canonical_json(bundle)
        with self._lock:
            live = self._bundle_cache.get(entry["cache_key"])
            if live is entry:
                previous_bytes = self._bundle_entry_bytes(entry)
                entry["downloads"][download_key] = data
                added = self._bundle_entry_bytes(entry) - previous_bytes
                self._bundle_cache_bytes += added
                if self._bundle_cache_bytes > _BUNDLE_CACHE_BYTES:
                    entry["downloads"].pop(download_key, None)
                    self._bundle_cache_bytes -= added
        return data

    def _bundle_page(self, job_id, index, preview, page, page_size):
        _, snapshot = self._read_bundle(job_id, index, preview)
        if page_size is None:
            page_size = max(1, index["total"]) if preview and page is None else 50
        return {"schema_version": "2.0", "job_id": job_id, "version": index["version"],
                "preview": preview, "status": snapshot.report["status"],
                **({"booklet_id": index["booklet_id"]} if "booklet_id" in index else {}),
                **snapshot.strings(1 if page is None else page, page_size)}

    def cleanup_delivery(self, job_id, index):
        self._cleanup_work(job_id, published=index)

    def cleanup_unpublished(self, job_id, preview):
        self._prepare()
        self._cleanup_work(job_id, preview=preview)
        self.delete_inputs(job_id)

    def _cleanup_work(self, job_id, *, published=None, preview=None):
        job_id = _validate_identifier(job_id, "job_id")
        self._work_snapshot = None
        for scope, retained in (("work", None), ("previews", preview), ("published", published)):
            prefix = f"jobs/{job_id}/{scope}/"
            keep = prefix + _validate_identifier(retained["version"], "version") + "/" if retained else None
            doomed = [
                item.object_name
                for item in self._minio.list_objects(self._bucket, prefix=prefix, recursive=True)
                if keep is None or not item.object_name.startswith(keep)
            ]
            self._delete_objects(doomed)
        with self._lock:
            for key in [key for key in self._bundle_cache if key[0] == job_id]:
                entry = self._bundle_cache.pop(key)
                self._bundle_cache_bytes -= self._bundle_entry_bytes(entry)
        thread_pattern = f"^{re.escape(job_id)}(?::|$)"
        for name in ("checkpoints", "checkpoint_writes"):
            self._db[name].delete_many({"thread_id": {"$regex": thread_pattern}})

    @staticmethod
    def _association_workspace_key(run_id: str, digest: str) -> str:
        return f"jobs/{_validate_identifier(run_id, 'run_id')}/work/pi/{_normalize_sha(digest, 'checkpoint')}.zip"

    def store_association_workspace(self, run_id: str, path: Path) -> str:
        self._prepare()
        digest, size = _sha256_file(path)
        self._put_file(self._association_workspace_key(run_id, digest), path, digest, size,
                       content_type="application/zip")
        return digest

    def restore_association_workspace(self, run_id: str, digest: str, path: Path) -> None:
        path.write_bytes(self._get_bytes(self._association_workspace_key(run_id, digest), digest))

    def discard_association_workspace(self, run_id: str, digest: str) -> None:
        self._delete_object(self._association_workspace_key(run_id, digest))

    def store_association_experiment(self, run_id: str, folder: Path) -> dict:
        """Retain only the clean replay artifacts, never a sandbox session or credentials."""
        prefix = f"jobs/{_validate_identifier(run_id, 'run_id')}/experiments"
        files = {}
        for name in ("report.json", "scripts.tar.gz", "candidate.json", "evidence.png"):
            path = folder / name
            digest, size = _sha256_file(path)
            key = f"{prefix}/{digest}/{name}"
            self._put_file(key, path, digest, size, content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")
            files[name] = dict(sha256=digest, size=size, object_key=key)
        return files

    def publish(self, job_id: str, delivery: AcceptedStation) -> dict:
        self._prepare()
        job_id = _validate_identifier(job_id, "job_id")
        if not isinstance(delivery, AcceptedStation):
            raise ValueError("Delivery was not verified under the registered input contract")
        return self._save_bundle(job_id, delivery, self._read_inputs(job_id))

    def published_snapshot(self, job_id: str, index: Mapping[str, Any]) -> Any:
        """Read and verify one immutable published drawing snapshot."""
        _, snapshot = self._read_bundle(job_id, index, False)
        return snapshot

    def fact_baseline(self, job_id, index, proof):
        review_id = _normalize_sha(proof["review_id"], "review ID")
        entry = proof["archive"]["baseline.json"]
        key = f"jobs/{job_id}/published/{index['version']}/private/{review_id}/baseline.json"
        return json.loads(self._get_bytes(key, entry["sha256"], entry["size"]))

    def original_inputs(self, job_id: str) -> dict[str, bytes]:
        """Return the retained original files after verifying their digests."""
        self._prepare()
        document = self._read_inputs(job_id)
        files = document.get("files")
        if not isinstance(files, Mapping) or not files:
            raise StorageIntegrityError("Stored inputs have no files")
        result = {}
        for name, entry in files.items():
            if not isinstance(entry, Mapping):
                raise StorageIntegrityError("Stored input entry is invalid")
            result[name] = self._get_bytes(
                entry["object_key"],
                entry["sha256"],
                entry.get("size"),
            )
        return result

    def result(self, job_id, index, page=None, page_size=50):
        return self._bundle_page(job_id, index, False, page, page_size)

    def preview(self, job_id, index, page=None, page_size=None):
        return self._bundle_page(job_id, index, True, page, page_size)

    def download(self, job_id, index):
        return self._bundle_download(job_id, index, False)

    def download_preview(self, job_id, index):
        return self._bundle_download(job_id, index, True)
