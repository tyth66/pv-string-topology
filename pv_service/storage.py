"""Task inputs, recoverable workspaces, publication files and versioned topology evidence."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
import hashlib
import io
import json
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

from langgraph.checkpoint.mongodb import MongoDBSaver
from minio import Minio
from minio.error import S3Error
from pymongo import MongoClient
from pymongo.errors import (
    ConnectionFailure,
    DuplicateKeyError,
    ExecutionTimeout,
    NetworkTimeout,
    OperationFailure,
    ServerSelectionTimeoutError,
    WTimeoutError,
)
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from pv_agent.delivery import public_delivery_data

if TYPE_CHECKING:
    from .settings import ServiceSettings


_SHA256 = "sha256"
_CHUNK_BYTES = 4 * 1024 * 1024
_INLINE_BYTES = 2 * 1024 * 1024
_RETRY_ATTEMPTS = 3
_RETRY_DELAY = 0.05
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_SHA256_TEXT = re.compile(r"^[0-9a-fA-F]{64}$")

_TRANSIENT_MONGO_CODES = frozenset({
    6, 7, 89, 91, 189, 262, 9001, 10107, 11600, 11602, 13435, 13436,
})
_TRANSIENT_MONGO_LABELS = frozenset({
    "RetryableWriteError", "TransientTransactionError", "UnknownTransactionCommitResult",
})
_TRANSIENT_S3_CODES = frozenset({"InternalError", "RequestTimeout", "ServiceUnavailable", "SlowDown"})

T = TypeVar("T")


class StorageIntegrityError(RuntimeError):
    """Stored content is missing from its manifest or no longer matches its digest."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _doc_id(*parts: str) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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


def _issue_count(value: Any) -> int:
    """Accept engine integer counts and legacy issue collections interchangeably."""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("Issue counts must be nonnegative integers or collections")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("Issue counts must be nonnegative")
        return value
    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return len(value)
    raise ValueError("Issue counts must be nonnegative integers or collections")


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
        except Exception as error:
            if attempt + 1 >= _RETRY_ATTEMPTS or not _is_transient(error):
                raise
            time.sleep(_RETRY_DELAY * (2 ** attempt))
    raise AssertionError("unreachable")


def _plain_data(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _plain_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_data(item) for item in value]
    return value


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

    def __init__(self, settings: ServiceSettings) -> None:
        self.settings = settings
        self._lock = threading.RLock()
        self._closed = False
        self._schema_ready = False
        self._bucket_ready = False
        self._saver: MongoDBSaver | None = None
        self._bucket = str(settings.minio_bucket)
        self._mongo = MongoClient(
            settings.mongodb_uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=30000,
            retryWrites=True,
            retryReads=True,
        )
        database_name = getattr(settings, "mongodb_database", "pv_topology")
        self._db = self._mongo[database_name]
        self._minio = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=_secret_value(settings.minio_secret_key),
            secure=bool(settings.minio_secure),
        )

        self._inputs = self._db["service_inputs"]
        self._work = self._db["service_work"]
        self._artifacts = self._db["service_artifacts"]
        self._artifact_chunks = self._db["service_artifact_chunks"]
        self._published = self._db["published_versions"]
        self._published_strings = self._db["published_strings"]
        self._published_chunks = self._db["published_chunks"]
        self._previews = self._db["preview_versions"]
        self._preview_strings = self._db["preview_strings"]
        self._preview_chunks = self._db["preview_chunks"]

    # -- lifecycle and indexes -------------------------------------------------

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Storage is closed")

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._lock:
            if self._schema_ready:
                return

            def create_indexes() -> None:
                self._artifacts.create_index(
                    [("job_id", 1), ("workspace_version", 1), ("path", 1)], unique=True
                )
                self._artifact_chunks.create_index(
                    [("job_id", 1), ("workspace_version", 1), ("path", 1), ("part", 1)], unique=True
                )
                self._published.create_index([("job_id", 1), ("version", 1)], unique=True)
                self._published_strings.create_index(
                    [("job_id", 1), ("version", 1), ("ordinal", 1)], unique=True
                )
                self._published_chunks.create_index(
                    [("job_id", 1), ("version", 1), ("scope", 1), ("name", 1), ("part", 1)],
                    unique=True,
                )
                self._previews.create_index([("job_id", 1), ("version", 1)], unique=True)
                self._preview_strings.create_index(
                    [("job_id", 1), ("version", 1), ("ordinal", 1)], unique=True
                )
                self._preview_chunks.create_index(
                    [("job_id", 1), ("version", 1), ("scope", 1), ("name", 1), ("part", 1)],
                    unique=True,
                )

            _retry_call(create_indexes)
            self._schema_ready = True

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
        self._ensure_schema()
        self._ensure_bucket()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._saver = None
            self._mongo.close()

    # -- low-level PyMongo and MinIO helpers ---------------------------------

    @staticmethod
    def _find_one(collection: Any, query: dict[str, Any]) -> dict[str, Any] | None:
        return _retry_call(lambda: collection.find_one(query))

    @staticmethod
    def _find_all(collection: Any, query: dict[str, Any], *, sort: list[tuple[str, int]] | None = None,
                  skip: int = 0, limit: int = 0) -> list[dict[str, Any]]:
        def read() -> list[dict[str, Any]]:
            cursor = collection.find(query)
            if sort:
                cursor = cursor.sort(sort)
            if skip:
                cursor = cursor.skip(skip)
            if limit:
                cursor = cursor.limit(limit)
            return list(cursor)

        return _retry_call(read)

    @staticmethod
    def _count(collection: Any, query: dict[str, Any]) -> int:
        return int(_retry_call(lambda: collection.count_documents(query)))

    @staticmethod
    def _insert_immutable(collection: Any, document: dict[str, Any], compare: tuple[str, ...]) -> None:
        """Insert once; retries reuse identical content and reject a different occupant."""
        try:
            _retry_call(lambda: collection.insert_one(document))
        except DuplicateKeyError:
            pass
        stored = Storage._find_one(collection, {"_id": document["_id"]})
        if stored is None:
            raise StorageIntegrityError("Immutable document disappeared after insert")
        for key in compare:
            if stored.get(key) != document.get(key):
                raise StorageIntegrityError("Stored document conflicts with the requested version")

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

    def _put_bytes(self, key: str, data: bytes, sha256: str, *, content_type: str) -> None:
        info = self._stat_object(key)
        if info is not None:
            self._verify_existing_object(info, key, sha256, len(data), full_check=True)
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

    def _get_bytes(self, key: str, expected_sha: str | None = None, expected_size: int | None = None) -> bytes:
        info = self._stat_object(key)
        if info is None:
            raise FileNotFoundError("Stored object is missing")
        if expected_size is not None and getattr(info, "size", None) is not None and info.size != expected_size:
            raise StorageIntegrityError("Stored object size conflicts with its manifest")
        data, actual_sha, actual_size = self._remote_bytes_and_digest(key)
        if expected_size is not None and actual_size != expected_size:
            raise StorageIntegrityError("Stored object size conflicts with its manifest")
        if expected_sha is not None and actual_sha != expected_sha:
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

    def _write_chunks(self, collection: Any, *, identity: dict[str, Any], data: bytes,
                      chunk_size: int = _CHUNK_BYTES) -> list[dict[str, Any]]:
        parts = [data[start:start + chunk_size] for start in range(0, len(data), chunk_size)] or [b""]
        manifest: list[dict[str, Any]] = []
        for part_number, part in enumerate(parts):
            part_sha = _sha256_bytes(part)
            document = {
                "_id": _doc_id("chunk", *(str(identity[key]) for key in sorted(identity)), str(part_number)),
                **identity,
                "part": part_number,
                "sha256": part_sha,
                "size": len(part),
                "data": part,
            }
            self._insert_immutable(collection, document, ("sha256", "size", "data"))
            manifest.append({"part": part_number, "sha256": part_sha, "size": len(part)})
        return manifest

    def _read_chunks(self, collection: Any, query: dict[str, Any], count: int) -> bytes:
        rows = self._find_all(collection, query, sort=[("part", 1)])
        if len(rows) != count or [row.get("part") for row in rows] != list(range(count)):
            raise StorageIntegrityError("Stored chunk set is incomplete")
        parts: list[bytes] = []
        for row in rows:
            data = bytes(row.get("data") or b"")
            if len(data) != row.get("size") or _sha256_bytes(data) != row.get("sha256"):
                raise StorageIntegrityError("Stored chunk failed its digest check")
            parts.append(data)
        return b"".join(parts)

    # -- task inputs and workspace recovery -----------------------------------

    def put_inputs(self, job_id: str, files: dict[str, bytes], *, contract=None) -> dict[str, str]:
        """Store immutable task inputs and return their SHA-256 index."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if not isinstance(files, Mapping) or not files:
            raise ValueError("files must be a non-empty mapping")

        prepared: list[tuple[str, bytes, str, str]] = []
        hashes: dict[str, str] = {}
        for raw_name, raw_data in files.items():
            name = _validate_input_name(raw_name)
            if not isinstance(raw_data, (bytes, bytearray)):
                raise TypeError("Input file contents must be bytes")
            data = bytes(raw_data)
            if not data:
                raise ValueError("Input files must not be empty")
            digest = _sha256_bytes(data)
            key = f"jobs/{job_id}/inputs/{digest}/{name}"
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            prepared.append((name, data, digest, key))
            hashes[name] = digest

        self._prepare()
        existing = self._find_one(self._inputs, {"_id": job_id})
        if existing is not None:
            existing_hashes = {
                name: row["sha256"] for name, row in (existing.get("files") or {}).items()
            }
            if existing_hashes != hashes:
                raise ValueError("Inputs for this job are already fixed to different content")

        for name, data, digest, key in prepared:
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._put_bytes(key, data, digest, content_type=content_type)

        document = {
            "_id": job_id,
            "job_id": job_id,
            "files": {
                name: {
                    "sha256": digest,
                    "size": len(data),
                    "object_key": key,
                    "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                }
                for name, data, digest, key in prepared
            },
            "sha256": _sha256_bytes(_canonical_json(hashes)),
        }
        if contract:
            document.update(contract)
            for name, filename in document.pop("filenames").items():
                document["files"][name]["filename"] = filename
        try:
            _retry_call(lambda: self._inputs.update_one(
                {"_id": job_id}, {"$setOnInsert": document}, upsert=True
            ))
        except DuplicateKeyError:
            pass
        stored = self._find_one(self._inputs, {"_id": job_id})
        stored_hashes = {
            name: row["sha256"] for name, row in ((stored or {}).get("files") or {}).items()
        }
        if stored is None or stored_hashes != hashes:
            raise ValueError("Inputs for this job are already fixed to different content")
        return hashes

    def delete_inputs(self, job_id: str) -> None:
        """Remove stored task inputs and their immutable objects when job creation fails."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        stored = self._find_one(self._inputs, {"_id": job_id})
        if stored is None:
            return
        for row in (stored.get("files") or {}).values():
            key = row.get("object_key") if isinstance(row, Mapping) else None
            if isinstance(key, str) and key:
                self._delete_object(key)
        _retry_call(lambda: self._inputs.delete_one({"_id": job_id}))

    def _read_inputs(self, job_id: str) -> dict[str, Any]:
        stored = self._find_one(self._inputs, {"_id": job_id})
        if stored is None:
            raise FileNotFoundError("Task inputs are not stored")
        return stored

    def _workspace_artifacts(self, job_id: str, workspace_version: str, root: Path,
                             snapshot_files: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        stored: dict[str, dict[str, Any]] = {}
        for relative in sorted(snapshot_files):
            if not relative.lower().endswith(".json"):
                continue
            path = root.joinpath(*PurePosixPath(relative).parts)
            raw = path.read_bytes()
            raw_sha = _sha256_bytes(raw)
            if raw_sha != snapshot_files[relative]["sha256"]:
                raise RuntimeError(f"Workspace file changed while it was saved: {relative}")
            try:
                parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
                encoded = _canonical_json(parsed)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                continue

            canonical_sha = _sha256_bytes(encoded)
            artifact_id = _doc_id("work_artifact", job_id, workspace_version, relative)
            common = {
                "_id": artifact_id,
                "job_id": job_id,
                "workspace_version": workspace_version,
                "path": relative,
                "raw_sha256": raw_sha,
                "size": len(raw),
                "canonical_sha256": canonical_sha,
                "canonical_size": len(encoded),
                "format": "json",
            }
            existing = self._find_one(self._artifacts, {"_id": artifact_id})
            if len(encoded) <= _INLINE_BYTES:
                if existing is not None:
                    if existing.get("raw_sha256") != raw_sha or existing.get("canonical_sha256") != canonical_sha:
                        raise StorageIntegrityError("Stored workspace artifact conflicts with this version")
                    if existing.get("encoding") != "inline" or _sha256_bytes(
                        _canonical_json(existing.get("data"))
                    ) != canonical_sha:
                        raise StorageIntegrityError("Stored workspace artifact failed its digest check")
                document = {**common, "encoding": "inline", "data": parsed}
                self._insert_immutable(
                    self._artifacts, document, ("raw_sha256", "canonical_sha256", "encoding")
                )
                stored[relative] = {"sha256": raw_sha, "canonical_sha256": canonical_sha, "encoding": "inline"}
            else:
                chunk_count = (len(encoded) + _CHUNK_BYTES - 1) // _CHUNK_BYTES
                if existing is not None and existing.get("canonical_sha256") != canonical_sha:
                    raise StorageIntegrityError("Stored workspace artifact conflicts with this version")
                self._write_chunks(
                    self._artifact_chunks,
                    identity={
                        "job_id": job_id,
                        "workspace_version": workspace_version,
                        "path": relative,
                    },
                    data=encoded,
                )
                document = {**common, "encoding": "chunks", "chunk_count": chunk_count}
                self._insert_immutable(
                    self._artifacts, document, ("raw_sha256", "canonical_sha256", "encoding")
                )
                stored[relative] = {"sha256": raw_sha, "canonical_sha256": canonical_sha, "encoding": "chunks"}

        query = {"job_id": job_id, "workspace_version": workspace_version, "encoding": "chunks"}
        for row in self._find_all(self._artifacts, query):
            encoded = self._read_chunks(
                self._artifact_chunks,
                {
                    "job_id": job_id,
                    "workspace_version": workspace_version,
                    "path": row["path"],
                },
                int(row.get("chunk_count", 0)),
            )
            if len(encoded) != row.get("canonical_size") or _sha256_bytes(encoded) != row.get("canonical_sha256"):
                raise StorageIntegrityError("Stored workspace artifact failed its digest check")
        return stored

    @staticmethod
    def _snapshot_json(
        root: Path,
        snapshot_files: Mapping[str, Mapping[str, Any]],
        relative: str,
        *,
        required: bool = False,
    ) -> tuple[Any | None, str | None]:
        entry = snapshot_files.get(relative)
        if entry is None:
            if required:
                raise ValueError(f"Workspace is missing required artifact: {relative}")
            return None, None
        path = root.joinpath(*PurePosixPath(relative).parts)
        raw = path.read_bytes()
        digest = _sha256_bytes(raw)
        if digest != entry.get("sha256"):
            raise RuntimeError(f"Workspace file changed while it was saved: {relative}")
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            if required:
                raise ValueError(f"Workspace artifact is not valid JSON: {relative}") from error
            return None, digest
        if not isinstance(parsed, Mapping):
            if required:
                raise ValueError(f"Workspace artifact must be a JSON object: {relative}")
            return None, digest
        return dict(parsed), digest

    @staticmethod
    def _preview_gaps(
        result: Mapping[str, Any],
        issues: Mapping[str, Any],
        issue_records: list[dict[str, Any]],
        topology_unresolved: list[dict[str, Any]],
    ) -> dict[str, Any]:
        regions = result.get("region_results") if isinstance(result.get("region_results"), Mapping) else {}
        failed_regions = [
            {
                "region_id": region_id,
                **{
                    key: value.get(key)
                    for key in ("unit_id", "role", "status", "error")
                    if value.get(key) is not None
                },
            }
            for region_id, value in regions.items()
            if isinstance(value, Mapping) and value.get("status") != "done"
        ]
        pending = result.get("pending_units")
        duplicates = result.get("duplicates")
        open_issues = [item for item in issue_records if item.get("status") == "open"]
        unresolved_issues = [item for item in issue_records if item.get("status") == "unresolved"]
        open_count = (
            _issue_count(issues.get("open"))
            if issues.get("open") is not None
            else len(open_issues)
        )
        unresolved_count = (
            _issue_count(issues.get("unresolved"))
            if issues.get("unresolved") is not None
            else len(unresolved_issues)
        )
        return {
            "pending_units": list(pending) if isinstance(pending, list) else [],
            "duplicates": list(duplicates) if isinstance(duplicates, list) else [],
            "failed_regions": failed_regions,
            "open_issues": open_issues,
            "unresolved_issues": unresolved_issues,
            "topology_unresolved": topology_unresolved,
            "open_count": open_count,
            "unresolved_count": unresolved_count,
        }

    def _capture_preview(
        self,
        job_id: str,
        root: Path,
        snapshot_files: Mapping[str, Mapping[str, Any]],
        workspace_version: str,
        task_id: str,
        requested_revision: int | None,
    ) -> dict[str, Any]:
        from pv_topology.contracts import ARTIFACT_PATHS

        base = f"runs/{task_id}"
        result_doc, result_sha = self._snapshot_json(
            root, snapshot_files, f"{base}/{ARTIFACT_PATHS['result']}", required=True
        )
        topology_doc, topology_sha = self._snapshot_json(
            root, snapshot_files, f"{base}/{ARTIFACT_PATHS['topology']}", required=True
        )
        issues_doc, issues_sha = self._snapshot_json(
            root, snapshot_files, f"{base}/{ARTIFACT_PATHS['issues']}", required=True
        )
        task_doc, _ = self._snapshot_json(
            root, snapshot_files, f"{base}/{ARTIFACT_PATHS['task']}"
        )
        if result_doc is None or topology_doc is None or issues_doc is None:
            raise ValueError("Preview artifacts are unavailable")
        if result_doc.get("task_id") not in (None, task_id):
            raise ValueError("Preview result belongs to a different task")
        public = public_delivery_data(
            {"result": result_doc, "topology": topology_doc, "issues": issues_doc},
            task=task_doc,
            root=root,
        )
        result_doc, topology_doc, issues_doc = (
            public["result"], public["topology"], public["issues"]
        )

        inputs = self._find_one(self._inputs, {"_id": job_id})
        if inputs and inputs.get("schema_version") == "2.0":
            data = {"topology": topology_doc, "issues": issues_doc}
            for role, path in (("scope", "units.json"), ("manifest", ARTIFACT_PATHS["manifest"]),
                               ("settings", "settings.json")):
                doc, _ = self._snapshot_json(root, snapshot_files, f"{base}/{path}", required=role != "settings")
                data[role] = doc or {}
            return self._save_bundle(job_id, data, inputs, preview=True)

        selection, selection_sha = self._snapshot_json(root, snapshot_files, "selection.json")
        revision_doc, _ = self._snapshot_json(root, snapshot_files, "workspace_revision.json")
        snapshot_revision = revision_doc.get("revision") if isinstance(revision_doc, Mapping) else None
        if isinstance(snapshot_revision, bool) or not isinstance(snapshot_revision, int) or snapshot_revision < 0:
            snapshot_revision = requested_revision
        if isinstance(snapshot_revision, bool) or not isinstance(snapshot_revision, int) or snapshot_revision < 0:
            snapshot_revision = None

        strings = [
            dict(item)
            for item in (topology_doc.get("strings") if isinstance(topology_doc.get("strings"), list) else [])
            if isinstance(item, Mapping)
        ]
        electrical = (
            topology_doc.get("electrical_topology")
            if isinstance(topology_doc.get("electrical_topology"), Mapping)
            else {}
        )
        connections = [
            dict(item)
            for item in (
                electrical.get("string_connections")
                if isinstance(electrical.get("string_connections"), list)
                else []
            )
            if isinstance(item, Mapping)
        ]
        connection_map: dict[str, dict[str, Any]] = {}
        for connection in connections:
            string_id = connection.get("string_id")
            if isinstance(string_id, str) and string_id and string_id not in connection_map:
                connection_map[string_id] = connection
        try:
            modules = self._module_map(topology_doc)
        except (TypeError, ValueError):
            modules = {}
        issue_records = [
            dict(item)
            for item in (issues_doc.get("issues") if isinstance(issues_doc.get("issues"), list) else [])
            if isinstance(item, Mapping)
        ]
        topology_unresolved = [
            dict(item)
            for item in (
                topology_doc.get("unresolved")
                if isinstance(topology_doc.get("unresolved"), list)
                else []
            )
            if isinstance(item, Mapping)
        ]
        coverage = result_doc.get("coverage") if isinstance(result_doc.get("coverage"), Mapping) else {}
        gaps = self._preview_gaps(result_doc, issues_doc, issue_records, topology_unresolved)
        working_status = result_doc.get("status")
        summary = topology_doc.get("summary") or result_doc.get("topology_summary") or {}
        source = topology_doc.get("source") or result_doc.get("source")
        artifacts = {
            "result": result_sha,
            "topology": topology_sha,
            "issues": issues_sha,
        }
        if selection_sha is not None:
            artifacts["selection"] = selection_sha

        preview_document = {
            "schema_version": 1,
            "job_id": job_id,
            "task_id": task_id,
            "version": workspace_version,
            "workspace_version": workspace_version,
            "workspace_revision": snapshot_revision,
            "provisional": True,
            "status": working_status,
            "working_status": working_status,
            "selection": selection or {},
            "coverage": dict(coverage),
            "gaps": gaps,
            "summary": summary,
            "source": source,
            "result": result_doc,
            "topology": topology_doc,
            "issues": issues_doc,
            "artifacts": artifacts,
        }
        payload = _canonical_json(preview_document)
        digest = _sha256_bytes(payload)
        object_key = f"jobs/{job_id}/previews/{workspace_version}/{digest}.json"
        filename = f"{job_id}-preview.json"

        existing = self._find_one(self._previews, {"job_id": job_id, "version": workspace_version})
        if existing is not None:
            if (
                existing.get("preview_sha256") != digest
                or existing.get("result_object") != object_key
                or existing.get("task_id") != task_id
                or existing.get("workspace_revision") != snapshot_revision
            ):
                raise StorageIntegrityError("Preview version already exists with different content")
            self._read_version_overview(
                self._preview_chunks, existing, scope="overview", name="preview", label="Preview"
            )

        self._put_bytes(object_key, payload, digest, content_type="application/json")
        chunk_manifest = self._write_version_chunks(
            self._preview_chunks,
            job_id=job_id,
            version=workspace_version,
            scope="preview",
            name="preview",
            data=payload,
            label="Preview",
        )

        for ordinal, string in enumerate(strings):
            raw_string_id = string.get("string_id")
            string_id = raw_string_id if isinstance(raw_string_id, str) and raw_string_id else f"preview-{ordinal}"
            connection = connection_map.get(string_id)
            related_modules: dict[str, dict[str, Any]] = {}
            for key in ("member_ids", "ordered_module_ids"):
                member_ids = string.get(key)
                if not isinstance(member_ids, list):
                    continue
                for module_id in member_ids:
                    module = modules.get(module_id) if isinstance(module_id, str) else None
                    if isinstance(module, Mapping):
                        related_modules[module_id] = dict(module)
            body = {
                "string_id": string_id,
                "string": string,
                "connection": connection,
                "modules": related_modules,
                "evidence": self._string_evidence(string, connection, modules),
                "issues": [
                    item for item in issue_records if item.get("string_id") == string_id
                ],
                "unresolved": [
                    item for item in topology_unresolved if item.get("string_id") == string_id
                ],
            }
            self._store_version_row(
                self._preview_strings,
                self._preview_chunks,
                "preview_string",
                "Preview",
                job_id,
                workspace_version,
                ordinal,
                string_id,
                body,
            )
        stored_rows = self._count(self._preview_strings, {"job_id": job_id, "version": workspace_version})
        if stored_rows != len(strings):
            raise StorageIntegrityError("Preview string index is inconsistent")

        overview = {
            "schema_version": topology_doc.get("schema_version"),
            "provisional": True,
            "task_id": task_id,
            "version": workspace_version,
            "workspace_version": workspace_version,
            "workspace_revision": snapshot_revision,
            "status": working_status,
            "working_status": working_status,
            "selection": selection or {},
            "summary": summary,
            "source": source,
            "coverage": dict(coverage),
            "gaps": gaps,
            "result": self._result_overview(result_doc),
            "issues": {
                "total": len(issue_records),
                "open": gaps["open_count"],
                "unresolved": gaps["unresolved_count"],
            },
            "electrical": {
                "inverters": electrical.get("inverters") or [],
                "mppts": electrical.get("mppts") or [],
                "mppts_scope": electrical.get("mppts_scope"),
            },
        }
        overview_fields = self._write_version_overview(
            self._preview_chunks, job_id, workspace_version, "overview", "preview", overview
        )
        index = {
            "schema_version": 1,
            "job_id": job_id,
            "task_id": task_id,
            "version": workspace_version,
            "workspace_version": workspace_version,
            "workspace_revision": snapshot_revision,
            "preview_sha256": digest,
            "result_object": object_key,
            "result_size": len(payload),
            "content_type": "application/json",
            "filename": filename,
            "string_count": len(strings),
            "module_count": len(modules),
            "connection_count": len(connections),
            "chunk_count": len(chunk_manifest),
            "provisional": True,
        }
        meta = {
            "_id": _doc_id("preview_version", job_id, workspace_version),
            "schema_version": 1,
            "job_id": job_id,
            "version": workspace_version,
            "task_id": task_id,
            "workspace_revision": snapshot_revision,
            "preview_sha256": digest,
            "preview_size": len(payload),
            "result_object": object_key,
            "content_type": "application/json",
            "filename": filename,
            "status": working_status,
            "string_count": len(strings),
            "module_count": len(modules),
            "connection_count": len(connections),
            "chunk_count": len(chunk_manifest),
            "chunk_manifest": chunk_manifest,
            "index": index,
            **overview_fields,
        }
        self._insert_immutable(
            self._previews,
            meta,
            (
                "job_id",
                "version",
                "task_id",
                "workspace_revision",
                "preview_sha256",
                "preview_size",
                "result_object",
                "content_type",
                "filename",
                "status",
                "string_count",
                "module_count",
                "connection_count",
                "chunk_count",
                "chunk_manifest",
                "index",
                "overview_encoding",
                "overview_sha256",
                "overview_size",
                "overview",
            ),
        )
        return index

    def save_work(
        self,
        job_id: str,
        root: Path,
        *,
        preview_task_id: str | None = None,
        preview_revision: int | None = None,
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

        directories: list[str] = []
        snapshot_files: dict[str, dict[str, Any]] = {}
        for directory, names, filenames in os.walk(resolved, topdown=True, followlinks=False):
            current = Path(directory)
            for name in list(names):
                path = current / name
                if path.is_symlink():
                    raise ValueError("Workspace must not contain symbolic links")
            if ".artifacts" in names:
                names.remove(".artifacts")
            names.sort()
            filenames.sort()
            for name in filenames:
                path = current / name
                stats = path.lstat()
                if stat.S_ISLNK(stats.st_mode) or not stat.S_ISREG(stats.st_mode):
                    raise ValueError("Workspace must contain only regular files and directories")
                relative_path = path.relative_to(resolved)
                relative = relative_path.as_posix()
                _validate_relative_path(relative)
                parts = relative_path.parts
                if (len(parts) >= 3 and parts[-3] == "regions"
                        and parts[-1].startswith("prepared-cache-")
                        and parts[-1].endswith(".json")):
                    continue
                digest, size = _sha256_file(path)
                snapshot_files[relative] = {"sha256": digest, "size": size}
            if current != resolved:
                directories.append(current.relative_to(resolved).as_posix())

        input_document = self._find_one(self._inputs, {"_id": job_id})
        input_binding: dict[str, str] | None = None
        if input_document is not None:
            input_binding = {
                name: row["sha256"] for name, row in (input_document.get("files") or {}).items()
            }
            for name, digest in input_binding.items():
                entry = snapshot_files.get(name)
                if entry is None or entry["sha256"] != digest:
                    raise ValueError("Workspace inputs are missing or differ from the stored inputs")

        workspace_identity = {
            "directories": sorted(directories),
            "files": {path: row["sha256"] for path, row in sorted(snapshot_files.items())},
        }
        workspace_version = _sha256_bytes(_canonical_json(workspace_identity))

        uploaded_digests: dict[str, dict[str, Any]] = {}
        for relative, row in sorted(snapshot_files.items()):
            if row["sha256"] in uploaded_digests:
                continue
            path = resolved.joinpath(*PurePosixPath(relative).parts)
            key = f"jobs/{job_id}/work/objects/{row['sha256']}"
            content_type = mimetypes.guess_type(relative)[0] or "application/octet-stream"
            self._put_file(key, path, row["sha256"], row["size"], content_type=content_type)
            uploaded_digests[row["sha256"]] = {
                "object_key": key,
                "size": row["size"],
                "content_type": content_type,
            }

        structured = self._workspace_artifacts(job_id, workspace_version, resolved, snapshot_files)
        files = {
            relative: {
                "sha256": row["sha256"],
                "size": row["size"],
                **uploaded_digests[row["sha256"]],
            }
            for relative, row in sorted(snapshot_files.items())
        }
        manifest = {
            "_id": job_id,
            "job_id": job_id,
            "root": str(resolved),
            "workspace_version": workspace_version,
            "directories": sorted(directories),
            "files": files,
            "inputs": input_binding,
            "structured_artifacts": structured,
        }
        _retry_call(lambda: self._work.replace_one({"_id": job_id}, manifest, upsert=True))
        if preview_task_id is None:
            return None
        return self._capture_preview(
            job_id,
            resolved,
            snapshot_files,
            workspace_version,
            preview_task_id,
            preview_revision,
        )

    @staticmethod
    def _replace_directory(staging: Path, target: Path) -> None:
        backup: Path | None = None
        if target.exists():
            if not target.is_dir() or target.is_symlink():
                raise ValueError("Workspace root must be a directory")
            backup = target.parent / f".{target.name}.old-{uuid4().hex}"
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except BaseException:
            if backup is not None and not target.exists():
                os.replace(backup, target)
            raise
        if backup is not None:
            shutil.rmtree(backup)

    def restore(self, job_id: str, inputs: dict[str, str], root: Path) -> None:
        """Restore inputs and the saved workspace to the same absolute task root after verification."""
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

        work = self._find_one(self._work, {"_id": job_id})
        if work is not None:
            if work.get("root") != str(target):
                raise ValueError("Workspace must be restored to the same absolute root")
            bound_inputs = work.get("inputs")
            if bound_inputs is not None and dict(bound_inputs) != stored_inputs:
                raise StorageIntegrityError("Saved workspace is bound to different inputs")

        files: dict[str, dict[str, Any]] = {}
        for name, row in (input_document.get("files") or {}).items():
            _validate_input_name(name)
            files[name] = {
                "sha256": row["sha256"],
                "size": int(row["size"]),
                "object_key": row["object_key"],
            }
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
                }
                existing = files.get(normalized)
                if existing is not None and existing["sha256"] != item["sha256"]:
                    raise StorageIntegrityError("Workspace file conflicts with a task input")
                files[normalized] = item

        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target.parent))
        try:
            for directory in sorted(directories):
                staging.joinpath(*PurePosixPath(directory).parts).mkdir(parents=True, exist_ok=True)
            for relative, row in sorted(files.items()):
                destination = staging.joinpath(*PurePosixPath(relative).parts)
                self._download_to(row["object_key"], row["sha256"], row["size"], destination)
            for name, expected in requested_inputs.items():
                actual, _ = _sha256_file(staging / name)
                if actual != expected:
                    raise StorageIntegrityError("Restored input failed its digest check")
            if input_document.get("schema_version") == "2.0":
                (staging / ".contract-v2").write_bytes(_canonical_json({"expected": input_document["expected"]}))
            self._replace_directory(staging, target)
            staging = None
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)

    # -- official LangGraph checkpoint persistence ----------------------------

    def checkpointer(self) -> MongoDBSaver:
        """Return the official MongoDB-backed LangGraph checkpointer for this service."""
        self._ensure_open()
        if self._saver is not None:
            return self._saver
        with self._lock:
            self._ensure_open()
            if self._saver is None:
                database_name = getattr(self.settings, "mongodb_database", "pv_topology")
                self._saver = _retry_call(lambda: MongoDBSaver(
                    self._mongo,
                    db_name=database_name,
                    checkpoint_collection_name="checkpoints",
                    writes_collection_name="checkpoint_writes",
                ))
            return self._saver

    # -- publication, paged queries and downloads -----------------------------

    @staticmethod
    def _result_overview(result: Any) -> dict[str, Any]:
        if not isinstance(result, Mapping):
            return {}
        keys = (
            "status", "task_id", "mode", "source", "coverage", "pending_units", "duplicates",
            "merge", "topology_summary", "module_check", "relations", "label_candidates", "artifacts",
        )
        overview = {key: result[key] for key in keys if key in result}
        overview["open_issue_count"] = _issue_count(result.get("open_issues"))
        overview["unresolved_issue_count"] = _issue_count(result.get("unresolved_issues"))
        return overview

    @staticmethod
    def _string_evidence(string: Mapping[str, Any], connection: Mapping[str, Any] | None,
                         modules: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        references: list[Any] = []

        def add(value: Any) -> None:
            if isinstance(value, Mapping) and value not in references:
                references.append(value)

        add(string.get("source_ref"))
        for reference in string.get("source_refs") or []:
            add(reference)
        if connection is not None:
            add(connection.get("source_ref"))
            for reference in connection.get("source_refs") or []:
                add(reference)

        module_evidence: list[dict[str, Any]] = []
        seen: set[str] = set()
        for module_id in string.get("member_ids") or []:
            if module_id in seen:
                continue
            seen.add(module_id)
            module = modules.get(module_id)
            if not isinstance(module, Mapping):
                continue
            ref = module.get("source_ref")
            refs = [item for item in (module.get("source_refs") or []) if isinstance(item, Mapping)]
            add(ref)
            for item in refs:
                add(item)
            if ref is not None or refs:
                entry: dict[str, Any] = {"module_id": module_id}
                if ref is not None:
                    entry["source_ref"] = ref
                if refs:
                    entry["source_refs"] = refs
                module_evidence.append(entry)
        return {"source_refs": references, "modules": module_evidence}

    def _store_version_row(
        self,
        rows: Any,
        chunks: Any,
        id_prefix: str,
        label: str,
        job_id: str,
        version: str,
        ordinal: int,
        string_id: str,
        body: dict[str, Any],
    ) -> None:
        encoded = _canonical_json(body)
        body_sha = _sha256_bytes(encoded)
        row_id = _doc_id(id_prefix, job_id, version, str(ordinal), string_id)
        common = {
            "_id": row_id,
            "job_id": job_id,
            "version": version,
            "ordinal": ordinal,
            "string_id": string_id,
            "body_sha256": body_sha,
            "body_size": len(encoded),
        }
        if len(encoded) <= _INLINE_BYTES:
            document = {**common, "encoding": "inline", "body": body}
            self._insert_immutable(rows, document, ("body_sha256", "body_size", "encoding", "string_id"))
        else:
            chunk_count = (len(encoded) + _CHUNK_BYTES - 1) // _CHUNK_BYTES
            self._write_chunks(
                chunks,
                identity={
                    "job_id": job_id,
                    "version": version,
                    "scope": "string",
                    "name": str(ordinal),
                },
                data=encoded,
            )
            document = {**common, "encoding": "chunks", "chunk_count": chunk_count}
            self._insert_immutable(rows, document, ("body_sha256", "body_size", "encoding", "string_id"))
        stored = self._find_one(rows, {"_id": row_id})
        if stored is None:
            raise StorageIntegrityError(f"{label} string row disappeared after insert")
        self._load_version_row(chunks, stored, label=label)

    def _load_version_row(self, chunks: Any, row: Mapping[str, Any], *, label: str) -> dict[str, Any]:
        if row.get("encoding") == "inline":
            body = row.get("body")
            if not isinstance(body, Mapping):
                raise StorageIntegrityError(f"{label} string row has an invalid body")
            encoded = _canonical_json(body)
        elif row.get("encoding") == "chunks":
            encoded = self._read_chunks(
                chunks,
                {
                    "job_id": row["job_id"],
                    "version": row["version"],
                    "scope": "string",
                    "name": str(row["ordinal"]),
                },
                int(row.get("chunk_count", 0)),
            )
            try:
                body = json.loads(encoded.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise StorageIntegrityError(f"{label} string row is not valid JSON") from error
        else:
            raise StorageIntegrityError(f"{label} string row uses an unknown encoding")
        if len(encoded) != row.get("body_size") or _sha256_bytes(encoded) != row.get("body_sha256"):
            raise StorageIntegrityError(f"{label} string row failed its digest check")
        return {"ordinal": int(row["ordinal"]), **dict(body)}

    def _write_version_chunks(
        self,
        chunks: Any,
        *,
        job_id: str,
        version: str,
        scope: str,
        name: str,
        data: bytes,
        label: str,
    ) -> list[dict[str, Any]]:
        identity = {"job_id": job_id, "version": version, "scope": scope, "name": name}
        manifest = self._write_chunks(chunks, identity=identity, data=data)
        expected = (len(data) + _CHUNK_BYTES - 1) // _CHUNK_BYTES or 1
        stored = self._count(chunks, identity)
        if len(manifest) != expected or stored != expected:
            raise StorageIntegrityError(f"{label} chunk set is inconsistent")
        return manifest

    def _store_published_row(self, job_id: str, version: str, ordinal: int, string_id: str,
                             body: dict[str, Any]) -> None:
        self._store_version_row(
            self._published_strings,
            self._published_chunks,
            "published_string",
            "Published",
            job_id,
            version,
            ordinal,
            string_id,
            body,
        )

    def _load_published_row(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return self._load_version_row(self._published_chunks, row, label="Published")

    @staticmethod
    def _overview_document(data: dict[str, Any], topology: Mapping[str, Any],
                           electrical: Mapping[str, Any], issue_records: list[Any]) -> dict[str, Any]:
        result = data.get("result") if isinstance(data.get("result"), Mapping) else {}
        issues = data.get("issues") if isinstance(data.get("issues"), Mapping) else {}
        return {
            "schema_version": topology.get("schema_version"),
            "status": data.get("status") or result.get("status"),
            "decision": data.get("decision"),
            "provenance": data.get("provenance"),
            "summary": topology.get("summary") or result.get("topology_summary") or {},
            "source": topology.get("source"),
            "result": Storage._result_overview(result),
            "issues": {
                "total": _issue_count(issue_records),
                "open": _issue_count(issues.get("open")),
                "unresolved": _issue_count(issues.get("unresolved")),
            },
            "electrical": {
                "inverters": electrical.get("inverters") or [],
                "mppts": electrical.get("mppts") or [],
                "mppts_scope": electrical.get("mppts_scope"),
            },
        }

    def _write_version_overview(
        self,
        chunks: Any,
        job_id: str,
        version: str,
        scope: str,
        name: str,
        overview: Mapping[str, Any],
    ) -> dict[str, Any]:
        encoded = _canonical_json(overview)
        digest = _sha256_bytes(encoded)
        if len(encoded) <= _INLINE_BYTES:
            return {
                "overview_encoding": "inline",
                "overview_sha256": digest,
                "overview_size": len(encoded),
                "overview": overview,
            }
        manifest = self._write_chunks(
            chunks,
            identity={"job_id": job_id, "version": version, "scope": scope, "name": name},
            data=encoded,
        )
        return {
            "overview_encoding": "chunks",
            "overview_sha256": digest,
            "overview_size": len(encoded),
            "overview_chunk_count": len(manifest),
        }

    def _read_version_overview(
        self, chunks: Any, row: Mapping[str, Any], *, scope: str, name: str, label: str
    ) -> dict[str, Any]:
        if row.get("overview_encoding") == "inline":
            overview = row.get("overview")
            if not isinstance(overview, Mapping):
                raise StorageIntegrityError(f"{label} version overview is missing")
            encoded = _canonical_json(overview)
        elif row.get("overview_encoding") == "chunks":
            encoded = self._read_chunks(
                chunks,
                {"job_id": row["job_id"], "version": row["version"], "scope": scope, "name": name},
                int(row.get("overview_chunk_count", 0)),
            )
            try:
                overview = json.loads(encoded.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise StorageIntegrityError(f"{label} version overview is not valid JSON") from error
        else:
            raise StorageIntegrityError(f"{label} version uses an unknown overview encoding")
        if len(encoded) != row.get("overview_size") or _sha256_bytes(encoded) != row.get("overview_sha256"):
            raise StorageIntegrityError(f"{label} version overview failed its digest check")
        if not isinstance(overview, Mapping):
            raise StorageIntegrityError(f"{label} version overview is invalid")
        return dict(overview)

    def _write_overview(self, job_id: str, version: str, overview: dict[str, Any]) -> dict[str, Any]:
        return self._write_version_overview(
            self._published_chunks, job_id, version, "overview", "overview", overview
        )

    def _read_overview(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return self._read_version_overview(
            self._published_chunks, row, scope="overview", name="overview", label="Published"
        )

    @staticmethod
    def _module_map(topology: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
        modules = topology.get("modules") or {}
        if isinstance(modules, Mapping):
            return {
                str(module_id): module for module_id, module in modules.items() if isinstance(module, Mapping)
            }
        if isinstance(modules, list):
            return {
                str(module.get("module_id")): module
                for module in modules
                if isinstance(module, Mapping) and module.get("module_id") is not None
            }
        raise ValueError("Topology modules must be an object or list")

    def _save_bundle(self, job_id, data, inputs, *, preview=False):
        from pv_topology.contracts.bundle import build_bundle, page_items

        if not preview:
            for item in inputs["files"].values():
                if self._remote_digest(item["object_key"]) != (item["sha256"], item["size"]):
                    raise StorageIntegrityError("Input object differs from the accepted drawing")
        bundle = build_bundle(job_id, data, inputs, preview=preview)
        manifest = bundle["manifest.json"]
        version = manifest["version"]
        namespace = "previews" if preview else "published"
        prefix = f"jobs/{job_id}/{namespace}/{version}/"
        for name, body in bundle.items():
            raw = _canonical_json(body)
            digest = _sha256_bytes(raw)
            self._put_bytes(prefix + name, raw, digest, content_type="application/json")
            self._get_bytes(prefix + name, digest, len(raw))
        rows = self._preview_strings if preview else self._published_strings
        chunks = self._preview_chunks if preview else self._published_chunks
        for ordinal, item in enumerate(page_items(bundle)):
            self._store_version_row(rows, chunks, namespace, namespace, job_id, version, ordinal,
                                    item["string"]["uid"], item)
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
        self._insert_immutable(self._previews if preview else self._published,
                               {"_id": _doc_id(namespace, job_id, version), **index}, tuple(index))
        return index

    def _bundle_index(self, job_id, index, preview):
        version = _validate_identifier(index["version"], "version")
        meta = self._preview_row(job_id, version) if preview else self._published_row(job_id, version)
        if index["preview"] != preview or index["job_id"] != job_id or meta["sha256"] != index["sha256"] or any(
                meta.get(k) != v for k, v in index.items()):
            raise StorageIntegrityError("Version index is inconsistent")
        return meta

    def _bundle_download(self, job_id, index, preview):
        meta = self._bundle_index(job_id, index, preview)
        key = meta["object_key"]
        manifest = json.loads(self._get_bytes(key, meta["sha256"]))
        if manifest["version"] != meta["version"] or manifest["job_id"] != job_id:
            raise StorageIntegrityError("Unexpected manifest identity")
        bundle = {"manifest.json": manifest}
        for entry in manifest["artifacts"]:
            name = entry["file"]
            raw = self._get_bytes(key.removesuffix("manifest.json") + name, entry["sha256"], entry["size_bytes"])
            bundle[name] = json.loads(raw)
        if preview:
            bundle.update(preview=True, version=meta["version"], status=meta["status"])
        return _canonical_json(bundle)

    def _bundle_page(self, job_id, index, preview, page, page_size):
        meta = self._bundle_index(job_id, index, preview)
        total = meta["total"]
        size = page_size or (max(1, total) if preview and page is None else 50)
        offset = ((page or 1) - 1) * size
        if offset and offset >= total:
            raise ValueError("Requested page is outside the snapshot")
        rows = self._find_all(self._preview_strings if preview else self._published_strings,
                              {"job_id": job_id, "version": meta["version"]},
                              sort=[("ordinal", 1)], skip=offset, limit=size)
        if len(rows) != min(size, total - offset):
            raise StorageIntegrityError("Version rows are incomplete")
        chunks = self._preview_chunks if preview else self._published_chunks
        items = [self._load_version_row(chunks, row, label="Topology") for row in rows]
        return {"schema_version": "2.0", "job_id": job_id, "version": meta["version"],
                "preview": preview, "status": meta["status"], "page": page or 1,
                "page_size": size, "total": total, "items": items}

    def cleanup_delivery(self, job_id, index):
        self._prepare()
        self._bundle_index(job_id, index, False)
        for scope in ("work", "previews"):
            prefix = f"jobs/{job_id}/{scope}/"
            for item in self._minio.list_objects(self._bucket, prefix=prefix, recursive=True):
                self._delete_object(item.object_name)
        for collection in (self._work, self._artifacts, self._artifact_chunks,
                           self._previews, self._preview_strings, self._preview_chunks):
            collection.delete_many({"job_id": job_id})
        for name in ("checkpoints", "checkpoint_writes"):
            self._db[name].delete_many({"thread_id": job_id})

    def publish(self, job_id: str, delivery: Any) -> dict[str, Any]:
        """Persist one validated delivery version and return its publication index."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        data = _plain_data(delivery)
        if not isinstance(data, dict):
            raise TypeError("delivery must provide a mapping of delivery fields")
        self._prepare()
        inputs = self._find_one(self._inputs, {"_id": job_id})
        if inputs and inputs.get("schema_version") == "2.0":
            if data["settings"].get("delivery_schema") != "2.0":
                raise ValueError("Delivery was not verified under the registered input contract")
            return self._save_bundle(job_id, data, inputs)
        version = _validate_identifier(data.get("version"), "version")
        topology = data.get("topology")
        if not isinstance(topology, Mapping):
            raise ValueError("Delivery topology must be an object")
        strings = topology.get("strings") or []
        if not isinstance(strings, list) or any(not isinstance(item, Mapping) for item in strings):
            raise ValueError("Delivery topology strings must be a list of objects")
        strings = [dict(item) for item in strings]
        string_ids = [item.get("string_id") for item in strings]
        if any(not isinstance(string_id, str) or not string_id for string_id in string_ids):
            raise ValueError("Every topology string needs a string_id")
        if len(set(string_ids)) != len(string_ids):
            raise ValueError("Topology string_id values must be unique")

        electrical = topology.get("electrical_topology") or {}
        if not isinstance(electrical, Mapping):
            raise ValueError("electrical_topology must be an object")
        connections = electrical.get("string_connections") or []
        if not isinstance(connections, list) or any(not isinstance(item, Mapping) for item in connections):
            raise ValueError("string_connections must be a list of objects")
        connection_map: dict[str, dict[str, Any]] = {}
        for connection in connections:
            string_id = connection.get("string_id")
            if string_id not in string_ids or string_id in connection_map:
                raise ValueError("string_connections must reference each string at most once")
            connection_map[string_id] = dict(connection)

        modules = self._module_map(topology)
        issue_container = data.get("issues") if isinstance(data.get("issues"), Mapping) else {}
        issue_records = issue_container.get("issues") if isinstance(issue_container.get("issues"), list) else []
        unresolved_records = topology.get("unresolved") if isinstance(topology.get("unresolved"), list) else []

        self._prepare()
        stored_inputs = self._find_one(self._inputs, {"_id": job_id})
        delivery_hashes = data.get("input_hashes") if isinstance(data.get("input_hashes"), Mapping) else None
        if stored_inputs is not None:
            required_hashes = Counter(
                _normalize_sha(row.get("sha256"), "stored input digest")
                for row in (stored_inputs.get("files") or {}).values()
            )
            if delivery_hashes is None:
                raise ValueError("Delivery is missing input hashes for this job")
            supplied_hashes = Counter(
                _normalize_sha(value, "delivery input digest") for value in delivery_hashes.values()
            )
            if supplied_hashes != required_hashes:
                raise ValueError("Delivery input hashes do not match the stored inputs")

        payload = _canonical_json(data)
        delivery_sha = _sha256_bytes(payload)
        object_key = f"jobs/{job_id}/published/{version}/{delivery_sha}.json"
        filename = f"{job_id}-{version}.json"

        existing_version = self._find_one(self._published, {"job_id": job_id, "version": version})
        if existing_version is not None:
            if existing_version.get("delivery_sha256") != delivery_sha:
                raise StorageIntegrityError("Published version already exists with different content")
            if existing_version.get("result_object") != object_key:
                raise StorageIntegrityError("Published version conflicts with its object key")
            self._read_overview(existing_version)

        self._put_bytes(object_key, payload, delivery_sha, content_type="application/json")
        delivery_chunks = self._write_version_chunks(
            self._published_chunks,
            job_id=job_id,
            version=version,
            scope="delivery",
            name="delivery",
            data=payload,
            label="Published delivery",
        )

        for ordinal, (string_id, string) in enumerate(zip(string_ids, strings)):
            connection = connection_map.get(string_id)
            related_issues = [
                issue for issue in issue_records
                if isinstance(issue, Mapping) and issue.get("string_id") == string_id
            ]
            related_unresolved = [
                item for item in unresolved_records
                if isinstance(item, Mapping) and item.get("string_id") == string_id
            ]
            body = {
                "string_id": string_id,
                "string": string,
                "connection": connection,
                "evidence": self._string_evidence(string, connection, modules),
                "issues": related_issues,
                "unresolved": related_unresolved,
            }
            self._store_published_row(job_id, version, ordinal, string_id, body)

        stored_rows = self._count(self._published_strings, {"job_id": job_id, "version": version})
        if stored_rows != len(strings):
            raise StorageIntegrityError("Published string index is inconsistent")

        overview = self._overview_document(data, topology, electrical, issue_records)
        overview_fields = self._write_overview(job_id, version, overview)
        index = {
            "schema_version": 1,
            "job_id": job_id,
            "version": version,
            "delivery_sha256": delivery_sha,
            "result_object": object_key,
            "result_size": len(payload),
            "content_type": "application/json",
            "filename": filename,
            "string_count": len(strings),
            "module_count": len(modules),
            "connection_count": len(connections),
            "chunk_count": len(delivery_chunks),
        }
        meta = {
            "_id": _doc_id("published_version", job_id, version),
            "schema_version": 1,
            "job_id": job_id,
            "version": version,
            "delivery_sha256": delivery_sha,
            "delivery_size": len(payload),
            "result_object": object_key,
            "content_type": "application/json",
            "filename": filename,
            "status": overview.get("status"),
            "string_count": len(strings),
            "module_count": len(modules),
            "connection_count": len(connections),
            "chunk_count": len(delivery_chunks),
            "chunk_manifest": delivery_chunks,
            "index": index,
            **overview_fields,
        }
        self._insert_immutable(
            self._published,
            meta,
            (
                "job_id", "version", "delivery_sha256", "delivery_size", "result_object",
                "content_type", "filename", "status", "string_count", "module_count",
                "connection_count", "chunk_count", "chunk_manifest", "index",
                "overview_encoding", "overview_sha256", "overview_size", "overview",
            ),
        )
        return dict(index)

    def _index_version(self, job_id: str, index: Mapping[str, Any]) -> tuple[str, str]:
        if not isinstance(index, Mapping):
            raise ValueError("A publication index is required")
        if index.get("job_id") not in (None, job_id):
            raise ValueError("Publication index belongs to another job")
        version = _validate_identifier(index.get("version"), "version")
        expected_digest = _normalize_sha(index.get("delivery_sha256"), "delivery digest")
        schema_version = index.get("schema_version", 1)
        if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
            raise ValueError("Unsupported publication index schema")
        return version, expected_digest

    def _published_row(self, job_id: str, version: str) -> dict[str, Any]:
        row = self._find_one(self._published, {"job_id": job_id, "version": version})
        if row is None:
            raise FileNotFoundError("Published result version is missing")
        return row

    def result(self, job_id: str, index: dict, page: int | None = None,
               page_size: int = 50) -> dict[str, Any]:
        """Return one page of published strings, connections and evidence for an exact version."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if index.get("schema_version") == "2.0":
            self._prepare()
            return self._bundle_page(job_id, index, False, page, page_size)
        version, expected_digest = self._index_version(job_id, index)
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        selected_page = 1 if page is None else page
        if isinstance(selected_page, bool) or not isinstance(selected_page, int) or selected_page < 1:
            raise ValueError("page must be a positive integer")

        self._prepare()
        meta = self._published_row(job_id, version)
        if meta.get("delivery_sha256") != expected_digest:
            raise ValueError("Publication index does not match the stored version")
        if index.get("result_object") not in (None, meta.get("result_object")):
            raise ValueError("Publication index object key does not match the stored version")

        overview = self._read_overview(meta)
        total = int(meta.get("string_count", 0))
        pages = (total + page_size - 1) // page_size
        if selected_page > max(1, pages):
            raise ValueError("Requested page is outside the published result")
        offset = (selected_page - 1) * page_size
        expected_rows = max(0, min(page_size, total - offset))
        rows = self._find_all(
            self._published_strings,
            {"job_id": job_id, "version": version},
            sort=[("ordinal", 1)],
            skip=offset,
            limit=page_size,
        )
        if len(rows) != expected_rows:
            raise StorageIntegrityError("Published string rows are incomplete")
        records = [self._load_published_row(row) for row in rows]

        page_issues: list[dict[str, Any]] = []
        page_unresolved: list[dict[str, Any]] = []
        for record in records:
            page_issues.extend(item for item in record.get("issues") or [] if isinstance(item, Mapping))
            page_unresolved.extend(item for item in record.get("unresolved") or [] if isinstance(item, Mapping))
        electrical = overview.get("electrical") if isinstance(overview.get("electrical"), Mapping) else {}
        summary = overview.get("summary") or {}
        issue_counts = overview.get("issues") if isinstance(overview.get("issues"), Mapping) else {}
        return {
            "schema_version": 1,
            "job_id": job_id,
            "version": version,
            "delivery_sha256": expected_digest,
            "status": overview.get("status"),
            "decision": overview.get("decision"),
            "provenance": overview.get("provenance"),
            "summary": summary,
            "result": overview.get("result") or {},
            "issues": {
                **issue_counts,
                "page_records": page_issues,
                "page_unresolved": page_unresolved,
            },
            "page": selected_page,
            "page_size": page_size,
            "total": total,
            "pages": pages,
            "has_more": selected_page < pages,
            "records": records,
            "items": records,
            "topology": {
                "schema_version": overview.get("schema_version"),
                "source": overview.get("source"),
                "summary": summary,
                "strings": [record["string"] for record in records],
                "electrical_topology": {
                    "inverters": electrical.get("inverters") or [],
                    "mppts": electrical.get("mppts") or [],
                    "mppts_scope": electrical.get("mppts_scope"),
                    "string_connections": [
                        record["connection"] for record in records if record.get("connection") is not None
                    ],
                },
            },
        }

    def download(self, job_id: str, index: dict) -> bytes:
        """Download the exact published delivery JSON after checking its version digest."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if index.get("schema_version") == "2.0":
            self._prepare()
            return self._bundle_download(job_id, index, False)
        version, expected_digest = self._index_version(job_id, index)
        self._prepare()
        meta = self._published_row(job_id, version)
        if meta.get("delivery_sha256") != expected_digest:
            raise ValueError("Publication index does not match the stored version")
        expected_key = f"jobs/{job_id}/published/{version}/{expected_digest}.json"
        object_key = meta.get("result_object")
        if object_key != expected_key or index.get("result_object") not in (None, expected_key):
            raise ValueError("Publication index object key does not match the stored version")
        expected_size = int(meta.get("delivery_size", 0))
        if index.get("result_size") is not None and int(index["result_size"]) != expected_size:
            raise ValueError("Publication index size does not match the stored version")
        return self._get_bytes(object_key, expected_digest, expected_size)

    def _preview_index_version(self, job_id: str, index: Mapping[str, Any]) -> tuple[str, str]:
        if not isinstance(index, Mapping):
            raise ValueError("A preview index is required")
        if index.get("job_id") not in (None, job_id):
            raise ValueError("Preview index belongs to another job")
        raw_version = index.get("version")
        raw_workspace = index.get("workspace_version")
        if raw_version is not None and raw_workspace is not None and raw_version != raw_workspace:
            raise ValueError("Preview index versions do not match")
        version = _validate_identifier(raw_version or raw_workspace, "preview version")
        expected_digest = _normalize_sha(index.get("preview_sha256"), "preview digest")
        schema_version = index.get("schema_version", 1)
        if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
            raise ValueError("Unsupported preview index schema")
        return version, expected_digest

    def _preview_row(self, job_id: str, version: str) -> dict[str, Any]:
        row = self._find_one(self._previews, {"job_id": job_id, "version": version})
        if row is None:
            raise FileNotFoundError("Preview version is missing")
        return row

    def preview(
        self,
        job_id: str,
        index: dict,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """Return the provisional preview, or one explicit page when paging is requested."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if index.get("schema_version") == "2.0":
            self._prepare()
            return self._bundle_page(job_id, index, True, page, page_size)
        version, expected_digest = self._preview_index_version(job_id, index)
        if page_size is not None and (
            isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1
        ):
            raise ValueError("page_size must be a positive integer")
        if page is not None and (isinstance(page, bool) or not isinstance(page, int) or page < 1):
            raise ValueError("page must be a positive integer")

        self._prepare()
        meta = self._preview_row(job_id, version)
        if meta.get("preview_sha256") != expected_digest:
            raise ValueError("Preview index does not match the stored version")
        if index.get("result_size") is not None and int(index["result_size"]) != int(
            meta.get("preview_size", 0)
        ):
            raise ValueError("Preview index size does not match the stored version")
        if index.get("task_id") is not None and index.get("task_id") != meta.get("task_id"):
            raise ValueError("Preview index task does not match the stored version")
        if index.get("result_object") not in (None, meta.get("result_object")):
            raise ValueError("Preview index object key does not match the stored version")

        overview = self._read_version_overview(
            self._preview_chunks, meta, scope="overview", name="preview", label="Preview"
        )
        total = int(meta.get("string_count", 0))
        if page is None and page_size is None:
            selected_page = 1
            effective_page_size = max(1, total)
            pages = 1 if total else 0
        else:
            selected_page = 1 if page is None else page
            effective_page_size = 50 if page_size is None else page_size
            pages = (total + effective_page_size - 1) // effective_page_size
            if selected_page > max(1, pages):
                raise ValueError("Requested page is outside the preview")
        offset = (selected_page - 1) * effective_page_size
        expected_rows = max(0, min(effective_page_size, total - offset))
        rows = self._find_all(
            self._preview_strings,
            {"job_id": job_id, "version": version},
            sort=[("ordinal", 1)],
            skip=offset,
            limit=effective_page_size,
        )
        expected_ordinals = list(range(offset, offset + expected_rows))
        if len(rows) != expected_rows or [row.get("ordinal") for row in rows] != expected_ordinals:
            raise StorageIntegrityError("Preview string rows are incomplete")
        records = [self._load_version_row(self._preview_chunks, row, label="Preview") for row in rows]

        page_issues: list[dict[str, Any]] = []
        page_unresolved: list[dict[str, Any]] = []
        page_modules: dict[str, dict[str, Any]] = {}
        for record in records:
            page_issues.extend(item for item in record.get("issues") or [] if isinstance(item, Mapping))
            page_unresolved.extend(
                item for item in record.get("unresolved") or [] if isinstance(item, Mapping)
            )
            record_modules = record.get("modules")
            if isinstance(record_modules, Mapping):
                for module_id, module in record_modules.items():
                    if isinstance(module, Mapping):
                        page_modules[str(module_id)] = dict(module)
        electrical = overview.get("electrical") if isinstance(overview.get("electrical"), Mapping) else {}
        summary = overview.get("summary") or {}
        issue_counts = overview.get("issues") if isinstance(overview.get("issues"), Mapping) else {}
        working_status = overview.get("working_status", overview.get("status"))
        return {
            "schema_version": 1,
            "job_id": job_id,
            "task_id": meta.get("task_id"),
            "version": version,
            "workspace_version": version,
            "workspace_revision": overview.get("workspace_revision", meta.get("workspace_revision")),
            "preview_sha256": expected_digest,
            "provisional": True,
            "status": working_status,
            "working_status": working_status,
            "selection": overview.get("selection") or {},
            "summary": summary,
            "source": overview.get("source"),
            "coverage": overview.get("coverage") or {},
            "gaps": overview.get("gaps") or {},
            "result": overview.get("result") or {},
            "issues": {
                **issue_counts,
                "page_records": page_issues,
                "page_unresolved": page_unresolved,
            },
            "page": selected_page,
            "page_size": effective_page_size,
            "total": total,
            "pages": pages,
            "has_more": selected_page < pages,
            "records": records,
            "items": records,
            "topology": {
                "schema_version": overview.get("schema_version"),
                "source": overview.get("source"),
                "summary": summary,
                "modules": page_modules,
                "strings": [record["string"] for record in records],
                "electrical_topology": {
                    "inverters": electrical.get("inverters") or [],
                    "mppts": electrical.get("mppts") or [],
                    "mppts_scope": electrical.get("mppts_scope"),
                    "string_connections": [
                        record["connection"] for record in records if record.get("connection") is not None
                    ],
                },
            },
        }

    def download_preview(self, job_id: str, index: dict) -> bytes:
        """Download the exact provisional preview JSON after checking its version digest."""
        self._ensure_open()
        job_id = _validate_identifier(job_id, "job_id")
        if index.get("schema_version") == "2.0":
            self._prepare()
            return self._bundle_download(job_id, index, True)
        version, expected_digest = self._preview_index_version(job_id, index)
        self._prepare()
        meta = self._preview_row(job_id, version)
        if meta.get("preview_sha256") != expected_digest:
            raise ValueError("Preview index does not match the stored version")
        if index.get("task_id") is not None and index.get("task_id") != meta.get("task_id"):
            raise ValueError("Preview index task does not match the stored version")
        expected_key = f"jobs/{job_id}/previews/{version}/{expected_digest}.json"
        object_key = meta.get("result_object")
        if object_key != expected_key or index.get("result_object") not in (None, expected_key):
            raise ValueError("Preview index object key does not match the stored version")
        expected_size = int(meta.get("preview_size", 0))
        if index.get("result_size") is not None and int(index["result_size"]) != expected_size:
            raise ValueError("Preview index size does not match the stored version")
        return self._get_bytes(object_key, expected_digest, expected_size)
