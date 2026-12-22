"""Tests for cloning drawing inputs into a revision task."""

from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")

from pv_agent import runtime
from pv_agent.settings import AgentSettings
from pv_service.drawing_revision import clone_inputs
from pv_service.storage import Storage
from pv_topology.contracts.station_job import build_station_job


def _matches(document: dict, query: dict) -> bool:
    return all(document.get(key) == value for key, value in query.items())


class _Collection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def find_one(self, query: dict) -> dict | None:
        for document in self.docs.values():
            if _matches(document, query):
                return deepcopy(document)
        return None

    def update_one(self, query: dict, update: dict, upsert: bool = False) -> None:
        for document in self.docs.values():
            if not _matches(document, query):
                continue
            for key, value in (update.get("$set") or {}).items():
                document[key] = deepcopy(value)
            for key in update.get("$unset") or {}:
                document.pop(key, None)
            return
        if upsert and "$setOnInsert" in update:
            document = deepcopy(update["$setOnInsert"])
            self.docs[document["_id"]] = document

    def delete_one(self, query: dict) -> None:
        for key, document in list(self.docs.items()):
            if _matches(document, query):
                del self.docs[key]
                return

    def delete_many(self, query: dict) -> None:
        for key, document in list(self.docs.items()):
            if _matches(document, query):
                del self.docs[key]


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        return self.collections.setdefault(name, _Collection())


class _Response:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._data)
        data = self._data[:size]
        self._data = self._data[size:]
        return data

    def close(self) -> None:
        return None

    def release_conn(self) -> None:
        return None


class _Minio:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def stat_object(self, bucket: str, key: str):
        data = self.objects.get((bucket, key))
        if data is None:
            return None
        return SimpleNamespace(size=len(data), metadata={"sha256": hashlib.sha256(data).hexdigest()})

    def put_object(self, bucket: str, key: str, stream, length: int, **kwargs) -> None:
        data = stream.read()
        assert len(data) == length
        self.objects[(bucket, key)] = bytes(data)

    def get_object(self, bucket: str, key: str) -> _Response:
        return _Response(self.objects[(bucket, key)])

    def list_objects(self, bucket: str, prefix: str, recursive: bool):
        return [
            SimpleNamespace(object_name=key)
            for current_bucket, key in self.objects
            if current_bucket == bucket and key.startswith(prefix)
        ]

    def remove_object(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)


def _memory_storage() -> Storage:
    storage = Storage.__new__(Storage)
    storage._closed = False
    storage._bucket_ready = True
    storage._saver = None
    storage._work_snapshot = None
    storage._lock = threading.RLock()
    storage._bucket = "test-bucket"
    storage._minio = _Minio()
    storage._db = _Database()
    storage._inputs = storage._db["service_inputs"]
    storage._bundle_cache = OrderedDict()
    storage._bundle_cache_bytes = 0
    return storage


def _contract(
    files: dict[str, bytes],
    *,
    project: str = "array",
    expected: int | None = 12,
    created_at: str = "2026-12-22T00:00:00+00:00",
    filenames: dict[str, str] | None = None,
    station_job: dict | None = None,
) -> dict:
    contract = {
        "schema_version": "2.0",
        "created_at": created_at,
        "project": project,
        "expected": expected,
        "filenames": filenames or {name: name for name in files},
    }
    if station_job is not None:
        contract["station_job"] = station_job
    return contract


def test_clone_inputs_uses_retained_verified_originals_after_delivery_cleanup():
    storage = _memory_storage()
    source = "drawing-source"
    revision = "drawing-revision"
    files = {"main.pdf": b"%PDF-1.7\nsource\n", "ref1.dxf": b"0\nLINE\n"}
    contract = _contract(
        files,
        filenames={"main.pdf": "original-main.pdf", "ref1.dxf": "reference.dxf"},
    )
    source_hashes = storage.put_inputs(source, files, contract=contract)
    storage._minio.objects[(storage._bucket, f"jobs/{source}/work/objects/temp")] = b"temp"

    storage.cleanup_delivery(source, {"version": "v1"})
    assert (storage._bucket, f"jobs/{source}/work/objects/temp") not in storage._minio.objects
    assert storage._find_one(storage._inputs, {"_id": source}) is not None

    hashes = clone_inputs(storage, source, revision)

    assert hashes == source_hashes
    document = storage._read_inputs(revision)
    assert document["job_id"] == revision
    assert document["created_at"] == contract["created_at"]
    assert document["project"] == contract["project"]
    assert document["expected"] == contract["expected"]
    assert {name: row["filename"] for name, row in document["files"].items()} == contract["filenames"]
    assert all(row["object_key"].startswith(f"jobs/{revision}/inputs/") for row in document["files"].values())
    assert "station_job" not in document
    assert storage.original_inputs(revision) == files


def test_clone_inputs_rebuilds_multi_booklet_station_job_and_restores_workspace(tmp_path):
    storage = _memory_storage()
    source = "station-source"
    revision = "station-revision"
    files = {
        "dc.pdf": b"dc drawing",
        "dc-plan.dxf": b"dc plan",
        "ac.pdf": b"ac drawing",
        "ac-plan.dxf": b"ac plan",
    }
    booklets = [
        {"booklet_id": "dc", "source": "dc.pdf", "references": ["dc-plan.dxf"]},
        {"booklet_id": "ac", "source": "ac.pdf", "references": ["ac-plan.dxf"]},
    ]
    station_job = build_station_job(source, "plant-a", 24, booklets)
    contract = _contract(
        files,
        project="plant-a",
        expected=24,
        filenames={name: f"uploaded-{name}" for name in files},
        station_job=station_job,
    )
    storage.put_inputs(source, files, contract=contract)

    hashes = clone_inputs(storage, source, revision)

    document = storage._read_inputs(revision)
    assert document["job_id"] == revision
    assert document["station_job"] == build_station_job(revision, "plant-a", 24, booklets)
    root = tmp_path / revision
    restored = storage.restore(revision, hashes, root)
    assert restored["station_job"]["job_id"] == revision
    assert restored["station_job"]["booklets"] == booklets
    for name, data in files.items():
        assert (root / name).read_bytes() == data
    station_inputs = json.loads((root / ".station-inputs.json").read_text(encoding="utf-8"))
    assert station_inputs["job_id"] == revision
    assert station_inputs["station_job"]["job_id"] == revision
    assert station_inputs["station_job"]["booklets"] == booklets


def test_clone_inputs_retry_is_idempotent_and_does_not_overwrite_conflicting_revision():
    storage = _memory_storage()
    source = "drawing-source"
    other_source = "other-source"
    revision = "drawing-revision"
    files = {"main.pdf": b"source drawing"}
    storage.put_inputs(source, files, contract=_contract(files))
    other_files = {"main.pdf": b"other drawing"}
    storage.put_inputs(
        other_source,
        other_files,
        contract=_contract(other_files, project="other-project"),
    )

    first_hashes = clone_inputs(storage, source, revision)
    first_document = storage._read_inputs(revision)
    first_objects = deepcopy(storage._minio.objects)

    assert clone_inputs(storage, source, revision) == first_hashes
    assert storage._read_inputs(revision) == first_document
    assert storage._minio.objects == first_objects

    with pytest.raises(ValueError, match="already fixed to different content or contract"):
        clone_inputs(storage, other_source, revision)
    assert storage._read_inputs(revision) == first_document
    assert storage.original_inputs(revision) == files

    with pytest.raises(ValueError, match="must differ"):
        clone_inputs(storage, source, source)


def test_clone_inputs_does_not_write_revision_when_retained_object_is_missing():
    storage = _memory_storage()
    source = "drawing-source"
    revision = "drawing-revision"
    files = {"main.pdf": b"source drawing"}
    storage.put_inputs(source, files, contract=_contract(files))
    document = storage._read_inputs(source)
    storage._minio.remove_object(storage._bucket, document["files"]["main.pdf"]["object_key"])

    with pytest.raises(FileNotFoundError, match="Stored object is missing"):
        clone_inputs(storage, source, revision)
    assert storage._find_one(storage._inputs, {"_id": revision}) is None


def test_revision_finding_is_accepted_by_settings_and_rendered_as_data_in_prompt():
    finding = {
        "inverter_uid": "inv-3110",
        "unit_uids": ["unit-15", "unit-16"],
        "reason": "原图接入位置与已验收拓扑不一致",
        "source_version": "v1",
    }
    settings = AgentSettings(_env_file=None, otel_enabled=False, revision_finding=None)
    updated = settings.model_copy(update={"revision_finding": finding})
    assert updated.revision_finding == finding
    assert AgentSettings(_env_file=None, revision_finding=finding).revision_finding == finding

    prompt = runtime._revision_prompt(finding)
    clue = json.dumps(finding, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert "修订版" in prompt
    assert "原图" in prompt
    assert clue in prompt
