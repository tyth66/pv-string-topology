"""In-memory storage and SQLite regressions for provisional preview versions."""

from __future__ import annotations

from copy import deepcopy
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import re
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("sqlalchemy")

from pymongo.errors import DuplicateKeyError

from pv_service.database import Repository
from pv_service.storage import Storage
from pv_topology.workspace.artifacts import ArtifactCache


def _matches(document: dict, query: dict) -> bool:
    return all(document.get(key) == value for key, value in query.items())


class FakeCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def find_one(self, query: dict) -> dict | None:
        for document in self.docs.values():
            if _matches(document, query):
                return deepcopy(document)
        return None

    def insert_one(self, document: dict) -> None:
        key = document["_id"]
        if key in self.docs:
            raise DuplicateKeyError("duplicate key")
        self.docs[key] = deepcopy(document)

    def update_one(self, query: dict, update: dict, upsert: bool = False) -> None:
        if "$set" in update:
            for document in self.docs.values():
                if _matches(document, query):
                    document.update(deepcopy(update["$set"]))
                    return
        if "$unset" in update:
            for document in self.docs.values():
                if _matches(document, query):
                    for key in update["$unset"]:
                        document.pop(key, None)
                    return
        if "$setOnInsert" in update:
            for document in self.docs.values():
                if _matches(document, query):
                    return
            if upsert:
                self.insert_one(update["$setOnInsert"])

    def delete_one(self, query: dict) -> None:
        document = self.find_one(query)
        if document:
            del self.docs[document["_id"]]

    def delete_many(self, query: dict) -> None:
        thread = query["thread_id"] if isinstance(query.get("thread_id"), dict) else {}
        regex = thread.get("$regex")
        values = thread.get("$in")
        for key, doc in list(self.docs.items()):
            thread_id = doc.get("thread_id")
            matched = values is not None and thread_id in values
            matched = matched or (isinstance(regex, str) and isinstance(thread_id, str)
                                  and re.search(regex, thread_id) is not None)
            if matched:
                del self.docs[key]

    def find(self, query: dict):
        return _FakeCursor([deepcopy(doc) for doc in self.docs.values() if _matches(doc, query)])


class _FakeCursor:
    def __init__(self, documents: list[dict]) -> None:
        self.documents = documents

    def sort(self, field: str, direction: int = 1):
        self.documents.sort(key=lambda doc: doc.get(field, 0), reverse=direction < 0)
        return self

    def limit(self, count: int):
        self.documents = self.documents[:count]
        return self

    def __iter__(self):
        return iter(self.documents)


class FakeDatabase:
    def __init__(self) -> None:
        self.collections: dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        return self.collections.setdefault(name, FakeCollection())


class FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            data = self._data[self._offset:]
            self._offset = len(self._data)
            return data
        data = self._data[self._offset:self._offset + size]
        self._offset += len(data)
        return data

    def close(self) -> None:
        return None

    def release_conn(self) -> None:
        return None


class FakeMinio:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def stat_object(self, bucket: str, key: str):
        data = self.objects.get((bucket, key))
        if data is None:
            return None
        return SimpleNamespace(
            size=len(data),
            metadata={"sha256": hashlib.sha256(data).hexdigest()},
        )

    def put_object(self, bucket, key, stream, length, **kwargs) -> None:
        data = stream.read()
        assert len(data) == length
        self.objects[(bucket, key)] = bytes(data)

    def get_object(self, bucket: str, key: str) -> FakeResponse:
        return FakeResponse(self.objects[(bucket, key)])

    def remove_object(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)

    def list_objects(self, bucket: str, prefix: str, recursive: bool):
        return [SimpleNamespace(object_name=key) for b, key in self.objects if b == bucket and key.startswith(prefix)]


def _memory_storage():
    storage = Storage.__new__(Storage)
    storage._closed = False
    storage._bucket_ready = True
    storage._saver = None
    storage._lock = threading.RLock()
    storage._bucket = "test-bucket"
    storage._minio = FakeMinio()
    storage._db = FakeDatabase()
    storage._inputs = storage._db["service_inputs"]
    storage._bundle_cache = OrderedDict()
    storage._bundle_cache_bytes = 0
    return storage


def _write_workspace(storage, root, task_id):
    from test_service_storage import register_inputs

    (root / "runs" / task_id).mkdir(parents=True)
    (root / "main.pdf").write_bytes(b"drawing")
    register_inputs(storage, root.name, {"main.pdf": b"drawing"})


def _save(storage, root):
    points = []
    storage.save_work(root.name, root, recovery_writer=points.append)
    digest, = points
    key = f"jobs/{root.name}/work/manifests/{digest}.json"
    return json.loads(storage._get_bytes(key, digest))


def test_workspace_snapshot_excludes_rebuildable_artifact_cache(tmp_path):
    storage = _memory_storage()
    job_id = "job-artifact-cache"
    task_id = "c" * 32
    root = tmp_path / job_id
    _write_workspace(storage, root, task_id)
    first = _save(storage, root)

    ArtifactCache(root).compute("root-leaf", {"x": 1}, lambda: {"result": 1})
    ArtifactCache(root / "runs" / task_id).compute("task-leaf", {"x": 1}, lambda: {"result": 2})

    second = _save(storage, root)
    assert second == first
    assert ".artifacts" not in second["directories"]
    assert all(".artifacts" not in path for path in second["directories"])
    assert all(".artifacts" not in path for path in second["files"])


def test_workspace_snapshot_reuses_unchanged_file_digests(tmp_path, monkeypatch):
    from pv_service import storage as storage_module

    storage = _memory_storage()
    job_id = "job-incremental-digest"
    task_id = "b" * 32
    root = tmp_path / job_id
    _write_workspace(storage, root, task_id)
    task_dir = root / "runs" / task_id
    (task_dir / "a.json").write_text('{"a":1}', encoding="utf-8")
    (task_dir / "b.json").write_text('{"b":1}', encoding="utf-8")
    hashed: list[str] = []
    original = storage_module._sha256_file

    def counting(path):
        hashed.append(Path(path).relative_to(root).as_posix())
        return original(path)

    monkeypatch.setattr(storage_module, "_sha256_file", counting)
    storage.save_work(job_id, root, recovery_writer=lambda _digest: None)
    assert set(hashed) == {
        "main.pdf", f"runs/{task_id}/a.json", f"runs/{task_id}/b.json",
    }
    hashed.clear()
    storage.save_work(job_id, root, recovery_writer=lambda _digest: None)
    assert hashed == []
    (task_dir / "b.json").write_text('{"b":2}', encoding="utf-8")
    hashed.clear()
    storage.save_work(job_id, root, recovery_writer=lambda _digest: None)
    assert hashed == [f"runs/{task_id}/b.json"]


def test_cleanup_work_uses_batch_object_deletion():
    storage = _memory_storage()
    job_id = "job-batch-cleanup"
    objects = storage._minio.objects
    objects[(storage._bucket, f"jobs/{job_id}/work/objects/a")] = b"a"
    objects[(storage._bucket, f"jobs/{job_id}/previews/old/manifest.json")] = b"p"
    batches: list[list[str]] = []

    def remove_objects(bucket, entries):
        names = [entry.name for entry in entries]
        batches.append(names)
        for name in names:
            objects.pop((bucket, name), None)
        return []

    storage._minio.remove_objects = remove_objects
    storage._cleanup_work(job_id)

    assert sorted(name for batch in batches for name in batch) == [
        f"jobs/{job_id}/previews/old/manifest.json",
        f"jobs/{job_id}/work/objects/a",
    ]
    assert not objects


def test_cleanup_work_removes_station_review_batch_checkpoints():
    storage = _memory_storage()
    job_id = "job-review-batches"
    for name in ("checkpoints", "checkpoint_writes"):
        collection = storage._db[name]
        collection.docs = {
            f"main-{name}": {"thread_id": job_id},
            f"first-{name}": {"thread_id": f"{job_id}:station-review"},
            f"second-{name}": {"thread_id": f"{job_id}:station-review:batch-2"},
            f"tenth-{name}": {"thread_id": f"{job_id}:station-review:batch-10"},
            f"foreign-{name}": {"thread_id": f"{job_id}-other:station-review:batch-2"},
        }

    storage._cleanup_work(job_id)

    threads = {
        doc["thread_id"]
        for name in ("checkpoints", "checkpoint_writes")
        for doc in storage._db[name].docs.values()
    }
    assert threads == {f"{job_id}-other:station-review:batch-2"}


def test_cleanup_unpublished_removes_inputs_registration_and_objects(tmp_path):
    storage = _memory_storage()
    job_id = "job-unpublished-inputs"
    _write_workspace(storage, tmp_path / job_id, "c" * 32)
    assert storage._find_one(storage._inputs, {"_id": job_id}) is not None
    assert any(key[1].startswith(f"jobs/{job_id}/inputs/") for key in storage._minio.objects)

    storage.cleanup_unpublished(job_id, None)

    assert storage._find_one(storage._inputs, {"_id": job_id}) is None
    assert not any(key[1].startswith(f"jobs/{job_id}/") for key in storage._minio.objects)


def test_delete_inputs_failure_keeps_pending_marker_and_retries():
    storage = _memory_storage()
    job_id = "job-input-delete-retry"
    from test_service_storage import register_inputs

    register_inputs(storage, job_id, {"main.pdf": b"drawing"})
    original = storage._minio.remove_object
    failure = {"active": True}

    def flaky_remove(bucket, key):
        if failure["active"]:
            raise RuntimeError("object store unavailable")
        return original(bucket, key)

    storage._minio.remove_object = flaky_remove
    with pytest.raises(RuntimeError, match="object store unavailable"):
        storage.delete_inputs(job_id)
    stored = storage._find_one(storage._inputs, {"_id": job_id})
    assert stored is not None and stored["cleanup_pending"] is True
    assert any(key[1].startswith(f"jobs/{job_id}/inputs/") for key in storage._minio.objects)

    failure["active"] = False
    report = storage.cleanup_pending_inputs(limit=10)
    assert (report["scanned"], report["cleaned"], report["failed"]) == (1, [job_id], [])
    assert storage._find_one(storage._inputs, {"_id": job_id}) is None
    assert not any(key[1].startswith(f"jobs/{job_id}/") for key in storage._minio.objects)
    assert storage.cleanup_pending_inputs(limit=10)["scanned"] == 0


def test_partial_upload_rollback_failure_leaves_pending_input_cleanup():
    storage = _memory_storage()
    job_id = "job-upload-rollback"
    contract = {"schema_version": "2.0", "created_at": "2026-01-01T00:00:00+00:00",
                "project": "array", "expected": 1,
                "filenames": {"a.pdf": "a.pdf", "b.pdf": "b.pdf"}}
    original_put_bytes = storage._put_bytes
    original_remove = storage._minio.remove_object

    def fail_second(key, data, sha256, *, content_type):
        if key.endswith("/b.pdf"):
            raise RuntimeError("upload interrupted")
        return original_put_bytes(key, data, sha256, content_type=content_type)

    def fail_remove(bucket, key):
        raise RuntimeError("rollback delete failed")

    storage._put_bytes = fail_second
    storage._minio.remove_object = fail_remove
    with pytest.raises(RuntimeError, match="upload interrupted"):
        storage.put_inputs(job_id, {"a.pdf": b"a", "b.pdf": b"b"}, contract=contract)
    stored = storage._find_one(storage._inputs, {"_id": job_id})
    assert stored is not None and stored["cleanup_pending"] is True
    assert any(key[1].endswith("/a.pdf") for key in storage._minio.objects)

    storage._minio.remove_object = original_remove
    report = storage.cleanup_pending_inputs(limit=10)
    assert report["cleaned"] == [job_id]
    assert storage._find_one(storage._inputs, {"_id": job_id}) is None
    assert not storage._minio.objects


def test_workspace_snapshot_excludes_only_rebuildable_region_prepared_cache(tmp_path):
    storage = _memory_storage()
    job_id = "job-region-cache"
    task_id = "d" * 32
    trial_id = "e" * 32
    root = tmp_path / job_id
    _write_workspace(storage, root, task_id)
    task_root = root / "runs" / task_id
    region_dir = task_root / "regions" / "P1-R1"
    trial_root = task_root / "trials" / trial_id
    trial_region_dir = trial_root / "regions" / "P1-R1"
    region_dir.mkdir(parents=True)
    trial_region_dir.mkdir(parents=True)

    evidence_files = {
        region_dir / "prepared.json": {"prepared": True},
        region_dir / "extraction.json": {"status": "done"},
        region_dir / "calibration.json": {"trials": [{"selected": True}]},
        trial_root / "digests.json": {"P1-R1": "a" * 64},
        trial_region_dir / "prepared.json": {"prepared": True},
        trial_region_dir / "extraction.json": {"status": "done"},
        trial_region_dir / "calibration.json": {"trials": [{"selected": True}]},
    }
    for path, payload in evidence_files.items():
        path.write_text(json.dumps(payload), encoding="utf-8")
    (region_dir / "page.png").write_bytes(b"winner-product")
    (root / "prepared-cache-outside.json").write_text(json.dumps({"keep": True}), encoding="utf-8")
    nested_cache = region_dir / "notes" / "prepared-cache-nested.json"
    nested_cache.parent.mkdir()
    nested_cache.write_text(json.dumps({"keep": True}), encoding="utf-8")

    first = _save(storage, root)

    caches = [
        region_dir / "prepared-cache-aaa.json",
        region_dir / "prepared-cache-bbb.json",
        trial_region_dir / "prepared-cache-ccc.json",
    ]
    for cache in caches:
        cache.write_text(json.dumps({"candidate": True}), encoding="utf-8")

    second = _save(storage, root)
    assert second == first
    assert all(cache.is_file() for cache in caches)

    prefix = f"runs/{task_id}/"
    expected = {
        f"{prefix}regions/P1-R1/prepared.json",
        f"{prefix}regions/P1-R1/page.png",
        f"{prefix}regions/P1-R1/extraction.json",
        f"{prefix}regions/P1-R1/calibration.json",
        f"{prefix}regions/P1-R1/notes/prepared-cache-nested.json",
        f"{prefix}trials/{trial_id}/digests.json",
        f"{prefix}trials/{trial_id}/regions/P1-R1/prepared.json",
        f"{prefix}trials/{trial_id}/regions/P1-R1/extraction.json",
        f"{prefix}trials/{trial_id}/regions/P1-R1/calibration.json",
        "prepared-cache-outside.json",
    }
    assert expected <= set(second["files"])
    cache_paths = {cache.relative_to(root).as_posix() for cache in caches}
    assert cache_paths.isdisjoint(second["files"])

    (region_dir / "prepared.json").write_text(json.dumps({"prepared": False}), encoding="utf-8")
    third = _save(storage, root)
    assert third != second


def test_sql_preview_pointer_requires_current_attempt(tmp_path):
    repository = Repository(
        SimpleNamespace(database_url=f"sqlite:///{tmp_path / 'jobs.db'}")
    )
    job_id = "job-preview-pointer"
    repository.create("alice", "site-a", job_id, {"main.pdf": "a" * 64}, None)
    claimed = repository.claim(job_id, "attempt-1")
    assert claimed is not None
    preview = {
        "available": True,
        "first_available_at": "2026-01-01T00:00:00+00:00",
        "version": "preview-v1",
        "index": {"version": "preview-v1"},
    }

    assert repository.progress(job_id, "attempt-1", "running", {"preview": preview})
    assert repository.get(job_id, owner="alice")["progress"]["preview"] == preview
    assert not repository.progress(job_id, "old-attempt", "running", {"preview": None})

    assert repository.claim(job_id, "attempt-2") is not None
    assert repository.get(job_id, owner="alice")["progress"]["preview"] == preview
    assert not repository.progress(job_id, "attempt-1", "running", {"preview": None})
    assert not repository.finish(job_id, "attempt-1", "failed", {"error": "stale"})
    assert repository.get(job_id, owner="alice")["progress"]["preview"] == preview
    assert repository.progress(
        job_id,
        "attempt-2",
        "validating",
        {"preview": {**preview, "available": False}},
    )
    assert repository.cancel(job_id, "alice")
    stored = repository.get(job_id, owner="alice")
    assert stored["status"] == "cancelled"
    assert stored["progress"]["preview"]["available"] is False
    assert not repository.progress(job_id, "attempt-2", "running", {"preview": preview})
    assert repository.get(job_id, owner="alice")["progress"]["preview"]["available"] is False
