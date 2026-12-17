"""In-memory storage and SQLite regressions for provisional preview versions."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("sqlalchemy")

from pymongo.errors import DuplicateKeyError

from pv_service.database import Repository
from pv_service.storage import Storage, StorageIntegrityError
from pv_topology.contracts import ARTIFACT_PATHS
from pv_topology.workspace.artifacts import ArtifactCache


def _matches(document: dict, query: dict) -> bool:
    return all(document.get(key) == value for key, value in query.items())


class FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def sort(self, keys: list[tuple[str, int]]) -> "FakeCursor":
        for key, direction in reversed(keys):
            self._rows.sort(key=lambda row: row.get(key), reverse=direction < 0)
        return self

    def skip(self, count: int) -> "FakeCursor":
        self._rows = self._rows[count:]
        return self

    def limit(self, count: int) -> "FakeCursor":
        self._rows = self._rows[:count]
        return self

    def __iter__(self):
        return iter(deepcopy(self._rows))


class FakeCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def find_one(self, query: dict) -> dict | None:
        for document in self.docs.values():
            if _matches(document, query):
                return deepcopy(document)
        return None

    def find(self, query: dict) -> FakeCursor:
        return FakeCursor([deepcopy(doc) for doc in self.docs.values() if _matches(doc, query)])

    def count_documents(self, query: dict) -> int:
        return sum(1 for document in self.docs.values() if _matches(document, query))

    def insert_one(self, document: dict) -> None:
        key = document["_id"]
        if key in self.docs:
            raise DuplicateKeyError("duplicate key")
        self.docs[key] = deepcopy(document)

    def replace_one(self, query: dict, replacement: dict, upsert: bool = False) -> None:
        for key, document in list(self.docs.items()):
            if _matches(document, query):
                self.docs[key] = deepcopy(replacement)
                return
        if upsert:
            self.docs[replacement["_id"]] = deepcopy(replacement)

    def update_one(self, query: dict, update: dict, upsert: bool = False) -> None:
        if "$setOnInsert" in update:
            for document in self.docs.values():
                if _matches(document, query):
                    return
            if upsert:
                self.insert_one(update["$setOnInsert"])

    def delete_one(self, query: dict) -> None:
        for key, document in list(self.docs.items()):
            if _matches(document, query):
                del self.docs[key]
                return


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


def _memory_storage():
    storage = Storage.__new__(Storage)
    storage._closed = False
    storage._schema_ready = True
    storage._bucket_ready = True
    storage._saver = None
    storage._lock = threading.RLock()
    storage._bucket = "test-bucket"
    storage._minio = FakeMinio()
    storage._db = FakeDatabase()
    storage._inputs = storage._db["service_inputs"]
    storage._work = storage._db["service_work"]
    storage._artifacts = storage._db["service_artifacts"]
    storage._artifact_chunks = storage._db["service_artifact_chunks"]
    storage._published = storage._db["published_versions"]
    storage._published_strings = storage._db["published_strings"]
    storage._published_chunks = storage._db["published_chunks"]
    storage._previews = storage._db["preview_versions"]
    storage._preview_strings = storage._db["preview_strings"]
    storage._preview_chunks = storage._db["preview_chunks"]
    return storage


def _write_workspace(root: Path, task_id: str) -> None:
    task_root = root / "runs" / task_id
    for role, document in {
        "result": {
            "status": "needs_correction",
            "task_id": task_id,
            "coverage": {"total": 4, "classified": 3},
            "pending_units": ["U-4"],
            "duplicates": ["U-3"],
            "region_results": {
                "region-1": {"status": "done"},
                "region-2": {"status": "failed", "error": "missing page"},
            },
        },
        "topology": {
            "schema_version": 1,
            "source": {"drawing": "main.pdf"},
            "summary": {"module_count": 3, "string_count": 2, "series_edge_count": 1},
            "modules": {
                "M1": {"module_id": "M1", "source_ref": {"page": 1, "bbox": [1, 2, 3, 4]}},
                "M2": {"module_id": "M2", "source_ref": {"page": 1, "bbox": [5, 6, 7, 8]}},
                "M3": {"module_id": "M3", "source_ref": {"page": 2, "bbox": [9, 10, 11, 12]}},
            },
            "strings": [
                {
                    "string_id": "S1",
                    "member_ids": ["M1", "M2"],
                    "ordered_module_ids": ["M1", "M2"],
                    "edges": [["M1", "M2"]],
                    "source_ref": {"page": 1, "unit_id": "P1", "bbox": [0, 0, 20, 20]},
                },
                {
                    "string_id": "S2",
                    "member_ids": ["M3"],
                    "source_ref": {"page": 2, "unit_id": "P2", "bbox": [0, 0, 20, 20]},
                },
            ],
            "electrical_topology": {
                "inverters": [{"inverter_id": "INV-1"}],
                "mppts": [{"inverter_id": "INV-1", "mppt": 1}],
                "mppts_scope": "referenced",
                "string_connections": [
                    {"string_id": "S1", "inverter_id": "INV-1", "mppt": 1, "terminal": 1},
                    {"string_id": "S2", "inverter_status": "unresolved"},
                ],
            },
            "unresolved": [{"issue_id": "I1", "string_id": "S1"}],
        },
        "issues": {
            "issues": [
                {"issue_id": "I1", "string_id": "S1", "status": "open", "type": "missing_label"},
                {"issue_id": "I2", "string_id": "S2", "status": "unresolved", "type": "ambiguous"},
            ],
            "open": 1,
            "unresolved": 1,
        },
    }.items():
        path = task_root / ARTIFACT_PATHS[role]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
    (root / "selection.json").write_text(
        json.dumps({"tool": "extract", "candidate": "candidate-1"}), encoding="utf-8"
    )
    (root / "workspace_revision.json").write_text(
        json.dumps({"revision": 7}), encoding="utf-8"
    )


def test_preview_capture_paging_download_and_idempotent_versions(tmp_path):
    storage = _memory_storage()
    job_id = "job-preview-1"
    task_id = "a" * 32
    root = tmp_path / job_id
    _write_workspace(root, task_id)

    index = storage.save_work(
        job_id, root, preview_task_id=task_id, preview_revision=7
    )
    assert index["provisional"] is True
    assert index["task_id"] == task_id
    assert index["version"] == index["workspace_version"]
    assert index["workspace_revision"] == 7
    assert index["string_count"] == 2
    assert index["module_count"] == 3

    assert storage.save_work(
        job_id, root, preview_task_id=task_id, preview_revision=7
    ) == index
    assert storage._previews.count_documents({"job_id": job_id}) == 1
    assert storage._preview_strings.count_documents({"job_id": job_id}) == 2

    full = storage.preview(job_id, index)
    assert full["provisional"] is True
    assert full["version"] == index["version"]
    assert full["status"] == "needs_correction"
    assert full["coverage"] == {"total": 4, "classified": 3}
    assert full["gaps"]["pending_units"] == ["U-4"]
    assert full["gaps"]["duplicates"] == ["U-3"]
    assert full["gaps"]["failed_regions"] == [
        {"region_id": "region-2", "status": "failed", "error": "missing page"}
    ]
    assert full["issues"]["open"] == 1
    assert full["issues"]["unresolved"] == 1
    assert full["total"] == 2
    assert full["pages"] == 1
    assert full["page"] == 1 and full["page_size"] == 2 and full["has_more"] is False
    assert [item["string_id"] for item in full["records"]] == ["S1", "S2"]
    assert set(full["topology"]["modules"]) == {"M1", "M2", "M3"}
    first = full["records"][0]
    assert first["ordinal"] == 0
    assert first["connection"]["inverter_id"] == "INV-1"
    assert first["evidence"]["source_refs"]
    assert [item["module_id"] for item in first["evidence"]["modules"]] == ["M1", "M2"]
    assert [item["issue_id"] for item in first["issues"]] == ["I1"]
    assert [item["issue_id"] for item in first["unresolved"]] == ["I1"]

    page_one = storage.preview(job_id, index, page=1, page_size=1)
    page_two = storage.preview(job_id, index, page=2, page_size=1)
    assert page_one["pages"] == 2 and page_one["has_more"] is True
    assert page_two["pages"] == 2 and page_two["has_more"] is False
    assert [item["string_id"] for item in page_one["records"]] == ["S1"]
    assert [item["string_id"] for item in page_two["records"]] == ["S2"]
    assert set(page_one["topology"]["modules"]) == {"M1", "M2"}
    assert set(page_two["topology"]["modules"]) == {"M3"}
    with pytest.raises(ValueError, match="outside the preview"):
        storage.preview(job_id, index, page=3, page_size=1)

    downloaded = storage.download_preview(job_id, index)
    assert hashlib.sha256(downloaded).hexdigest() == index["preview_sha256"]
    document = json.loads(downloaded)
    assert document["provisional"] is True
    assert document["selection"] == {"tool": "extract", "candidate": "candidate-1"}
    assert document["coverage"] == {"total": 4, "classified": 3}
    assert document["gaps"]["pending_units"] == ["U-4"]
    assert document["topology"]["summary"]["string_count"] == 2
    assert set(document["artifacts"]) == {"result", "topology", "issues", "selection"}


def test_preview_requires_artifact_paths_and_rejects_corruption(tmp_path):
    storage = _memory_storage()
    job_id = "job-preview-invalid"
    task_id = "b" * 32
    misplaced = tmp_path / job_id / "runs" / task_id
    misplaced.mkdir(parents=True)
    (misplaced / "result.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match=ARTIFACT_PATHS["result"]):
        storage.save_work(job_id, misplaced.parents[1], preview_task_id=task_id)

    legacy_job = "job-legacy-save"
    root = tmp_path / legacy_job
    _write_workspace(root, task_id)
    assert storage.save_work(legacy_job, root) is None
    assert storage._previews.count_documents({"job_id": legacy_job}) == 0

    index = storage.save_work(
        legacy_job, root, preview_task_id=task_id, preview_revision=7
    )
    with pytest.raises(ValueError, match="does not match the stored version"):
        storage.download_preview(legacy_job, {**index, "preview_sha256": "0" * 64})
    with pytest.raises(ValueError, match="task does not match"):
        storage.download_preview(legacy_job, {**index, "task_id": "f" * 32})

    key = (storage._bucket, index["result_object"])
    original = storage._minio.objects[key]
    storage._minio.objects[key] = original[:-1] + bytes([original[-1] ^ 1])
    with pytest.raises(StorageIntegrityError):
        storage.download_preview(legacy_job, index)
    storage._minio.objects[key] = original

    row = next(iter(storage._preview_strings.docs))
    storage._preview_strings.docs.pop(row)
    with pytest.raises(StorageIntegrityError, match="incomplete"):
        storage.preview(legacy_job, index)


def test_workspace_snapshot_excludes_rebuildable_artifact_cache(tmp_path):
    storage = _memory_storage()
    job_id = "job-artifact-cache"
    task_id = "c" * 32
    root = tmp_path / job_id
    _write_workspace(root, task_id)
    storage.save_work(job_id, root)
    first = storage._work.find_one({"_id": job_id})
    assert first is not None

    ArtifactCache(root).compute("root-leaf", {"x": 1}, lambda: {"result": 1})
    ArtifactCache(root / "runs" / task_id).compute("task-leaf", {"x": 1}, lambda: {"result": 2})

    storage.save_work(job_id, root)
    second = storage._work.find_one({"_id": job_id})
    assert second is not None
    assert second["workspace_version"] == first["workspace_version"]
    assert ".artifacts" not in second["directories"]
    assert all(".artifacts" not in path for path in second["directories"])
    assert all(".artifacts" not in path for path in second["files"])
    assert all(".artifacts" not in path for path in second["structured_artifacts"])
    assert not any(".artifacts" in row.get("path", "") for row in storage._artifacts.find({}))


def test_workspace_snapshot_excludes_only_rebuildable_region_prepared_cache(tmp_path):
    storage = _memory_storage()
    job_id = "job-region-cache"
    task_id = "d" * 32
    trial_id = "e" * 32
    root = tmp_path / job_id
    _write_workspace(root, task_id)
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

    storage.save_work(job_id, root)
    first = storage._work.find_one({"_id": job_id})
    assert first is not None

    caches = [
        region_dir / "prepared-cache-aaa.json",
        region_dir / "prepared-cache-bbb.json",
        trial_region_dir / "prepared-cache-ccc.json",
    ]
    for cache in caches:
        cache.write_text(json.dumps({"candidate": True}), encoding="utf-8")

    storage.save_work(job_id, root)
    second = storage._work.find_one({"_id": job_id})
    assert second is not None
    assert second["workspace_version"] == first["workspace_version"]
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
    assert cache_paths.isdisjoint(second["structured_artifacts"])
    assert cache_paths.isdisjoint(row.get("path") for row in storage._artifacts.find({}))
    assert {
        f"{prefix}regions/P1-R1/calibration.json",
        f"{prefix}regions/P1-R1/notes/prepared-cache-nested.json",
        f"{prefix}trials/{trial_id}/digests.json",
        "prepared-cache-outside.json",
    } <= set(second["structured_artifacts"])

    (region_dir / "prepared.json").write_text(json.dumps({"prepared": False}), encoding="utf-8")
    storage.save_work(job_id, root)
    third = storage._work.find_one({"_id": job_id})
    assert third is not None
    assert third["workspace_version"] != second["workspace_version"]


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
