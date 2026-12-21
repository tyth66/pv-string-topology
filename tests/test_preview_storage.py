"""In-memory storage and SQLite regressions for provisional preview versions."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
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
        for key, doc in list(self.docs.items()):
            if doc["thread_id"] in query["thread_id"]["$in"]:
                del self.docs[key]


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
