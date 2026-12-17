"""Integration tests for the service storage against isolated MongoDB and MinIO instances."""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, TypedDict
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import uuid4

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("langgraph.checkpoint.mongodb")
pytest.importorskip("pydantic_settings")

from bson import BSON
from minio import Minio
from pymongo import MongoClient

from pv_agent.delivery import Delivery, inspect_delivery
from pv_service.settings import ServiceSettings
from pv_service.storage import Storage, StorageIntegrityError


MONGO_IMAGE = "mongo:8.0"
MINIO_IMAGE = "harbor.djicorp.com/es310/public/minio:latest"
MAX_BSON_DOCUMENT = 16 * 1024 * 1024


def _docker(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *arguments],
        check=check,
        capture_output=True,
        text=True,
        timeout=90,
    )


def _published_port(container: str, private_port: int) -> int:
    output = _docker("port", container, f"{private_port}/tcp").stdout.strip()
    if not output:
        raise RuntimeError("Container did not publish its expected port")
    return int(output.splitlines()[0].rsplit(":", 1)[1])


def _wait_until_ready(probe: Any, label: str, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            probe()
            return
        except Exception as error:
            last_error = error
            time.sleep(0.25)
    raise RuntimeError(f"Isolated {label} service did not become ready") from last_error


@pytest.fixture(scope="module")
def services(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if shutil.which("docker") is None:
        pytest.skip("Docker is unavailable")
    if _docker("info", check=False).returncode != 0:
        pytest.skip("Docker daemon is unavailable")
    images = set(_docker("images", "--format", "{{.Repository}}:{{.Tag}}").stdout.splitlines())
    missing = sorted({MONGO_IMAGE, MINIO_IMAGE} - images)
    if missing:
        pytest.skip(f"Isolated service images are unavailable: {', '.join(missing)}")

    token = uuid4().hex[:12]
    mongo_name = f"pv-storage-mongo-{token}"
    minio_name = f"pv-storage-minio-{token}"
    access_key = f"test-{secrets.token_hex(6)}"
    secret_key = f"test-{secrets.token_hex(12)}"
    database_name = f"pv_storage_test_{token}"
    bucket = f"pv-storage-test-{token}"
    containers: list[str] = []
    mongo_client: MongoClient | None = None
    minio_client: Minio | None = None
    try:
        started = _docker(
            "run", "--rm", "-d", "--name", mongo_name,
            "--label", "pv-storage-test=1", "--publish", "127.0.0.1::27017",
            MONGO_IMAGE, "--bind_ip_all", "--quiet",
            check=False,
        )
        if started.returncode != 0:
            pytest.skip("Could not start an isolated MongoDB container")
        containers.append(mongo_name)
        started = _docker(
            "run", "--rm", "-d", "--name", minio_name,
            "--label", "pv-storage-test=1", "--publish", "127.0.0.1::9000",
            "--env", f"MINIO_ROOT_USER={access_key}",
            "--env", f"MINIO_ROOT_PASSWORD={secret_key}",
            MINIO_IMAGE, "server", "/data", "--console-address", ":9001",
            check=False,
        )
        if started.returncode != 0:
            pytest.skip("Could not start an isolated MinIO container")
        containers.append(minio_name)

        mongo_port = _published_port(mongo_name, 27017)
        minio_port = _published_port(minio_name, 9000)
        mongo_uri = f"mongodb://127.0.0.1:{mongo_port}/"

        def mongo_probe() -> None:
            probe = MongoClient(mongo_uri, serverSelectionTimeoutMS=500)
            try:
                probe.admin.command("ping")
            finally:
                probe.close()

        def minio_probe() -> None:
            url = f"http://127.0.0.1:{minio_port}/minio/health/ready"
            try:
                with urllib_request.urlopen(url, timeout=1) as response:
                    if response.status != 200:
                        raise RuntimeError("MinIO is not ready")
            except urllib_error.URLError as error:
                raise RuntimeError("MinIO is not ready") from error

        _wait_until_ready(mongo_probe, "MongoDB")
        _wait_until_ready(minio_probe, "MinIO")

        work_root = tmp_path_factory.mktemp("service-storage-workspaces")
        settings = ServiceSettings(
            database_url="sqlite:///:memory:",
            redis_url="redis://127.0.0.1:1/0",
            mongodb_uri=mongo_uri,
            mongodb_database=database_name,
            minio_endpoint=f"127.0.0.1:{minio_port}",
            minio_access_key=access_key,
            minio_secret_key=secret_key,
            minio_secure=False,
            minio_bucket=bucket,
            work_root=work_root,
            api_tokens={"storage-test": f"token-{token}"},
            vlm_api_key=None,
            sandbox_domain=None,
            sandbox_key=None,
            _env_file=None,
        )
        mongo_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
        minio_client = Minio(
            f"127.0.0.1:{minio_port}",
            access_key=access_key,
            secret_key=secret_key,
            secure=False,
        )
        yield {
            "settings": settings,
            "mongo": mongo_client,
            "minio": minio_client,
            "database": database_name,
            "bucket": bucket,
            "work_root": work_root,
        }
    finally:
        if minio_client is not None:
            try:
                if minio_client.bucket_exists(bucket):
                    for item in minio_client.list_objects(bucket, recursive=True):
                        if item.object_name:
                            minio_client.remove_object(bucket, item.object_name)
                    minio_client.remove_bucket(bucket)
            except Exception:
                pass
        if mongo_client is not None:
            try:
                mongo_client.drop_database(database_name)
            except Exception:
                pass
            mongo_client.close()
        for container in reversed(containers):
            _docker("rm", "-f", container, check=False)


def _job_id() -> str:
    return f"job-{uuid4().hex}"


def _delivery(version: str, input_hashes: dict[str, str], *, count: int = 3,
              label: str = "A", huge_string: int = 0, manifest_blob: int = 0) -> Delivery:
    strings = []
    connections = []
    modules: dict[str, dict[str, Any]] = {}
    first_ref: dict[str, Any] = {}
    for index in range(count):
        string_id = f"{label}-{index + 1:03d}"
        first_module = f"{string_id}-M1"
        second_module = f"{string_id}-M2"
        reference = {"page": index % 2 + 1, "bbox": [10, 10, 40, 30]}
        if index == 0:
            first_ref = reference
        for module_id, x_offset in ((first_module, 0), (second_module, 20)):
            modules[module_id] = {
                "module_id": module_id,
                "source_ref": {"page": reference["page"], "bbox": [10 + x_offset, 10, 30 + x_offset, 30]},
                "bbox": [10 + x_offset, 10, 30 + x_offset, 30],
            }
        string_record: dict[str, Any] = {
            "string_id": string_id,
            "group_id": "G1",
            "status": "complete",
            "module_count": 2,
            "member_ids": [first_module, second_module],
            "ordered_module_ids": [first_module, second_module],
            "edges": [[first_module, second_module]],
            "source_refs": [reference],
            "source_ref": reference,
            "region_id": f"region-{index % 2}",
            "route_id": f"route-{string_id}",
            "direction_basis": "geometric",
        }
        if index == 0 and huge_string:
            string_record["huge_notes"] = "y" * huge_string
        strings.append(string_record)
        connections.append({
            "string_id": string_id,
            "inverter_id": "INV-1",
            "mppt": 1,
            "terminal": index % 2 + 1,
            "inverter_status": "confirmed",
            "mppt_status": "confirmed",
            "terminal_status": "confirmed",
            "source_ref": reference,
            "source_refs": [reference],
        })

    unresolved = [{
        "issue_id": "issue-1",
        "type": "note",
        "status": "unresolved",
        "string_id": strings[0]["string_id"] if strings else None,
        "source_ref": first_ref,
        "description": "A visible ambiguity remains.",
    }]
    issues = {
        "issues": unresolved,
        "open": [],
        "unresolved": unresolved,
    }
    topology = {
        "schema_version": 1,
        "source": {"drawing": "main.pdf"},
        "summary": {"module_count": len(modules), "string_count": count},
        "modules": modules,
        "strings": strings,
        "electrical_topology": {
            "inverters": [{"inverter_id": "INV-1"}],
            "mppts": [{"inverter_id": "INV-1", "mppt": 1}],
            "mppts_scope": "mppts_referenced_by_string_connections",
            "string_connections": connections,
        },
        "unresolved": unresolved,
    }
    result = {
        "status": "completed_with_unresolved",
        "task_id": "a" * 32,
        "mode": "pdf",
        "source": "main.pdf",
        "coverage": {"total": 1, "classified": 1},
        "topology_summary": topology["summary"],
        "module_check": {"ok": True},
        "relations": {"inverter": {"confirmed": count}},
        "open_issues": [],
        "unresolved_issues": unresolved,
        "region_results": {"region-0": {"status": "done"}},
    }
    manifest: dict[str, Any] = {
        "routes": [{"route_id": f"route-{label}-{index + 1:03d}"} for index in range(count)],
        "labels": [{"string_id": item["string_id"]} for item in strings],
    }
    if manifest_blob:
        manifest["blob"] = "x" * manifest_blob
    return Delivery(
        version=version,
        status="completed_with_unresolved",
        input_hashes=dict(input_hashes),
        scope={"total": count},
        settings={"mode": "pdf"},
        corrections={"corrections": []},
        result=result,
        topology=topology,
        manifest=manifest,
        issues=issues,
        decision="Reviewed the selected working version against the original.",
        provenance={"tool": "extract", "model": "test-model", "rules": 1},
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _assert_bson_safe(database: Any) -> None:
    for collection_name in database.list_collection_names():
        for document in database[collection_name].find({}):
            assert len(BSON.encode(document)) < MAX_BSON_DOCUMENT, (
                f"{collection_name} contains a document above MongoDB's BSON limit"
            )


def test_inputs_workspace_snapshot_and_same_root_restore(services: dict[str, Any]) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    root = services["work_root"] / job_id
    root.mkdir()
    main = b"%PDF-1.7\nmain booklet\n"
    reference = b"0\nSECTION\n2\nLINE\n0\n0\n0\n10\n10\n0\n"
    hashes = storage.put_inputs(job_id, {"main.pdf": main, "ref1.dxf": reference})
    assert hashes == {"main.pdf": _sha256(main), "ref1.dxf": _sha256(reference)}
    assert storage.put_inputs(job_id, {"main.pdf": main, "ref1.dxf": reference}) == hashes

    (root / "main.pdf").write_bytes(main)
    (root / "ref1.dxf").write_bytes(reference)
    task_id = "a" * 32
    result_dir = root / "runs" / task_id / "result"
    result_dir.mkdir(parents=True)
    task_record = json.dumps({"source": str(root / "main.pdf"), "drawing": str(root / "main.pdf")})
    (root / "runs" / task_id / "task.json").write_text(task_record, encoding="utf-8")
    large_topology = {"strings": [{"string_id": "S-1"}], "blob": "z" * (5 * 1024 * 1024)}
    (result_dir / "topology.json").write_text(json.dumps(large_topology), encoding="utf-8")
    (root / "booklet.json").write_text(json.dumps({"task_id": task_id, "source": "main.pdf"}), encoding="utf-8")
    (root / "actions.jsonl").write_text('{"tool":"discover"}\n', encoding="utf-8")
    experiment = root / "experiments" / "exp-1"
    experiment.mkdir(parents=True)
    (experiment / "report.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    (root / "empty-dir").mkdir()

    storage.save_work(job_id, root)
    storage.save_work(job_id, root)
    database = services["mongo"][services["database"]]
    chunked = list(database["service_artifacts"].find({"encoding": "chunks"}))
    assert len(chunked) == 1
    assert database["service_artifact_chunks"].count_documents({"path": chunked[0]["path"]}) >= 2
    booklet_artifact = database["service_artifacts"].find_one({"path": "booklet.json"})
    assert booklet_artifact is not None
    assert booklet_artifact["encoding"] == "inline"
    assert booklet_artifact["data"]["source"] == "main.pdf"
    _assert_bson_safe(database)
    storage.close()

    run_dir = root / "runs" / task_id
    shutil.rmtree(run_dir)
    shutil.rmtree(root / "experiments")
    (root / "empty-dir").rmdir()
    (root / "booklet.json").write_text("broken", encoding="utf-8")
    (root / "local-only.txt").write_text("remove on restore", encoding="utf-8")

    restored = Storage(settings)
    try:
        restored.restore(job_id, hashes, root)
        assert not (root / "local-only.txt").exists()
        assert (root / "empty-dir").is_dir()
        assert (root / "experiments" / "exp-1" / "report.json").read_bytes() == json.dumps(
            {"exit_code": 0}
        ).encode()
        assert (root / "actions.jsonl").read_text(encoding="utf-8") == '{"tool":"discover"}\n'
        assert (root / "runs" / task_id / "task.json").read_text(encoding="utf-8") == task_record
        assert json.loads((root / "booklet.json").read_text(encoding="utf-8"))["task_id"] == task_id
        assert (root / "main.pdf").read_bytes() == main
        assert (root / "ref1.dxf").read_bytes() == reference
        assert (root / "runs" / task_id / "result" / "topology.json").read_bytes() == json.dumps(large_topology).encode()

        other_root = root.parent / f"{root.name}-other"
        with pytest.raises(ValueError, match="same absolute root"):
            restored.restore(job_id, hashes, other_root)
        assert not other_root.exists()

        (root / "booklet.json").write_text("keep-on-failed-restore", encoding="utf-8")
        wrong = dict(hashes)
        wrong["main.pdf"] = "0" * 64
        with pytest.raises(ValueError, match="Input hashes do not match"):
            restored.restore(job_id, wrong, root)
        assert (root / "booklet.json").read_text(encoding="utf-8") == "keep-on-failed-restore"

        with pytest.raises(ValueError, match="already fixed"):
            restored.put_inputs(job_id, {"main.pdf": b"different", "ref1.dxf": reference})
    finally:
        restored.close()


def test_delete_inputs_removes_document_and_objects(services: dict[str, Any]) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    root = services["work_root"] / job_id
    root.mkdir()
    try:
        hashes = storage.put_inputs(job_id, {"main.pdf": b"%PDF-1.7\n", "ref1.dxf": b"0\nLINE\n"})
        prefix = f"jobs/{job_id}/inputs/"
        served = list(services["minio"].list_objects(settings.minio_bucket, prefix=prefix, recursive=True))
        assert len(served) == 2

        storage.delete_inputs(job_id)
        storage.delete_inputs(job_id)
        assert services["mongo"][services["database"]]["service_inputs"].find_one({"_id": job_id}) is None
        assert list(services["minio"].list_objects(settings.minio_bucket, prefix=prefix, recursive=True)) == []
        with pytest.raises(FileNotFoundError, match="Task inputs are not stored"):
            storage.restore(job_id, hashes, root)
    finally:
        storage.close()


def test_retries_partial_publication_and_failed_restore_preserve_state(
    services: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    main = b"%PDF-1.7\nretry input\n"
    original_put = storage._minio.put_object
    attempts = {"count": 0}

    def flaky_put(*args: Any, **kwargs: Any) -> Any:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise TimeoutError("simulated transient object-store timeout")
        return original_put(*args, **kwargs)

    monkeypatch.setattr(storage._minio, "put_object", flaky_put)
    try:
        hashes = storage.put_inputs(job_id, {"main.pdf": main})
        assert attempts["count"] >= 2
        root = services["work_root"] / job_id
        root.mkdir()
        (root / "main.pdf").write_bytes(main)
        saved_booklet = b'{"task_id":"t1"}'
        (root / "booklet.json").write_bytes(saved_booklet)
        storage.save_work(job_id, root)

        booklet_key = f"jobs/{job_id}/work/objects/{_sha256(saved_booklet)}"
        services["minio"].remove_object(services["bucket"], booklet_key)
        (root / "booklet.json").write_bytes(b"local incomplete state")
        with pytest.raises(FileNotFoundError):
            storage.restore(job_id, hashes, root)
        assert (root / "booklet.json").read_bytes() == b"local incomplete state"

        storage._put_bytes(booklet_key, saved_booklet, _sha256(saved_booklet), content_type="application/json")
        storage.restore(job_id, hashes, root)
        assert (root / "booklet.json").read_bytes() == saved_booklet

        delivery = _delivery("v" + uuid4().hex, {"main": hashes["main.pdf"]}, count=4)
        index = storage.publish(job_id, delivery)
        database = services["mongo"][services["database"]]
        row = database["published_strings"].find_one({"job_id": job_id, "version": delivery.version})
        assert row is not None
        database["published_strings"].delete_one({"_id": row["_id"]})
        services["minio"].remove_object(services["bucket"], index["result_object"])

        assert storage.publish(job_id, delivery) == index
        repaired = storage.result(job_id, index, page=1, page_size=10)
        assert repaired["total"] == 4
        assert len(repaired["records"]) == 4
        assert storage.download(job_id, index) == json.dumps(
            delivery.model_dump(mode="json"),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

        conflicting = _delivery(delivery.version, {"main": hashes["main.pdf"]}, count=2)
        with pytest.raises(StorageIntegrityError):
            storage.publish(job_id, conflicting)
    finally:
        storage.close()


def test_publish_pages_evidence_versions_and_download(services: dict[str, Any]) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    main = b"%PDF-1.7\npaged booklet\n"
    reference = b"reference drawing"
    storage.put_inputs(job_id, {"main.pdf": main, "ref1.dxf": reference})
    input_hashes = {"main": _sha256(main), "ref1": _sha256(reference)}
    first = _delivery("v1-" + uuid4().hex, input_hashes, count=55, label="FIRST")
    index = storage.publish(job_id, first)
    assert storage.publish(job_id, first) == index
    assert index["filename"] == f"{job_id}-{first.version}.json"
    assert index["content_type"] == "application/json"
    assert index["string_count"] == 55
    assert json.loads(json.dumps(index)) == index

    try:
        page_one = storage.result(job_id, index, page=None, page_size=10)
        assert page_one["page"] == 1
        assert page_one["total"] == 55
        assert page_one["pages"] == 6
        assert page_one["has_more"] is True
        assert len(page_one["records"]) == 10
        assert page_one["items"] == page_one["records"]
        assert len(page_one["topology"]["strings"]) == 10
        assert len(page_one["topology"]["electrical_topology"]["string_connections"]) == 10
        first_record = page_one["records"][0]
        assert first_record["string_id"] == first.topology["strings"][0]["string_id"]
        assert first_record["connection"]["string_id"] == first_record["string_id"]
        assert first_record["evidence"]["source_refs"]
        assert {item["module_id"] for item in first_record["evidence"]["modules"]} == set(
            first_record["string"]["member_ids"]
        )
        assert first_record["issues"][0]["issue_id"] == "issue-1"

        page_six = storage.result(job_id, index, page=6, page_size=10)
        assert len(page_six["records"]) == 5
        assert page_six["has_more"] is False
        with pytest.raises(ValueError):
            storage.result(job_id, index, page=7, page_size=10)
        with pytest.raises(ValueError):
            storage.result(job_id, index, page=True, page_size=10)
        with pytest.raises(ValueError):
            storage.result(job_id, index, page=1, page_size=0)

        downloaded = storage.download(job_id, index)
        assert hashlib.sha256(downloaded).hexdigest() == index["delivery_sha256"]
        assert json.loads(downloaded) == first.model_dump(mode="json")

        second = _delivery("v2-" + uuid4().hex, input_hashes, count=7, label="SECOND")
        second_index = storage.publish(job_id, second)
        assert storage.result(job_id, index, page=1, page_size=3)["records"][0]["string_id"].startswith("FIRST")
        assert storage.result(job_id, second_index, page=1, page_size=3)["records"][0]["string_id"].startswith("SECOND")
        assert json.loads(storage.download(job_id, index))["version"] == first.version

        with pytest.raises(ValueError, match="another job"):
            storage.result(_job_id(), index)
        bad_digest = {**index, "delivery_sha256": "0" * 64}
        with pytest.raises(ValueError, match="does not match"):
            storage.result(job_id, bad_digest)
        with pytest.raises(ValueError, match="does not match"):
            storage.download(job_id, bad_digest)
        missing = {**index, "version": "missing-version", "delivery_sha256": "0" * 64}
        with pytest.raises(FileNotFoundError):
            storage.result(job_id, missing)
        with pytest.raises(FileNotFoundError):
            storage.download(job_id, missing)

        wrong_inputs = {**input_hashes, "main": "0" * 64}
        rejected = _delivery("v-rejected", wrong_inputs, count=1)
        with pytest.raises(ValueError, match="input hashes"):
            storage.publish(job_id, rejected)
        with pytest.raises(FileNotFoundError):
            storage.result(job_id, {**index, "version": rejected.version})

        reopened = Storage(settings)
        try:
            assert reopened.result(job_id, index, page=6, page_size=10)["records"][0]["string_id"].startswith("FIRST")
            assert reopened.download(job_id, index) == downloaded
        finally:
            reopened.close()
    finally:
        storage.close()


def test_publish_real_pv_topology_integer_unresolved_counts(
    services: dict[str, Any], tmp_path: Path
) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    pytest.importorskip("ezdxf")
    pytest.importorskip("PIL")
    from pv_topology import tools
    from test_minimal_pipeline import wiring_config

    drawing = tmp_path / "array.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=90)
        for left in (20, 120, 220):
            for x in (left + 12, left + 40):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((left + 5, 45), (left + 64, 45), color=(0, .5, 0), width=.65)
        document.save(drawing)

    store = tools.TaskStore(tmp_path)
    task_id = tools.discover(store, "array.pdf")["task_id"]
    _, page_view = tools.view_unit(store, task_id, "P1")
    tools.classify_units(store, task_id, {"P1": {
        "decision": "extract",
        "roles": ["wiring"],
        "reason": "three visible cable paths in the original",
    }})
    config = wiring_config()
    initial = tools.extract(store, task_id, config)
    assert initial["status"] == "needs_correction"
    assert type(initial["open_issues"]) is int and initial["open_issues"] > 0
    assert type(initial["unresolved_issues"]) is int and initial["unresolved_issues"] == 0

    open_issues = tools.read_artifact(store, task_id, "issues")
    assert type(open_issues["open"]) is int and open_issues["open"] > 0
    assert type(open_issues["unresolved"]) is int and open_issues["unresolved"] == 0
    decisions = [
        {
            "type": "unresolved",
            "issue_id": issue["issue_id"],
            "reason": f"checked the original drawing for {issue['type']}",
            "checked_refs": [page_view["source_ref"]],
        }
        for issue in open_issues["issues"]
    ]
    completed = tools.extract(store, task_id, {**config, "corrections": decisions})
    assert completed["status"] == "completed_with_unresolved"
    assert type(completed["open_issues"]) is int and completed["open_issues"] == 0
    assert type(completed["unresolved_issues"]) is int and completed["unresolved_issues"] > 0

    resolved_issues = tools.read_artifact(store, task_id, "issues")
    unresolved_count = completed["unresolved_issues"]
    assert type(resolved_issues["open"]) is int and resolved_issues["open"] == 0
    assert type(resolved_issues["unresolved"]) is int
    assert resolved_issues["unresolved"] == unresolved_count
    topology = tools.read_artifact(store, task_id, "topology")
    assert len(topology["strings"]) == 3

    review = inspect_delivery(
        store,
        task_id,
        3,
        "accepted checked unresolved issues in the original drawing",
        {"tool": "extract", "model": "real-pv-topology", "rules": 1},
    )
    assert review.problems == []
    delivery = review.delivery
    assert isinstance(delivery, Delivery)
    assert delivery.status == "completed_with_unresolved"
    assert type(delivery.result["unresolved_issues"]) is int
    assert delivery.result["unresolved_issues"] == unresolved_count
    assert type(delivery.issues["unresolved"]) is int
    assert delivery.issues["unresolved"] == unresolved_count

    storage = Storage(services["settings"])
    job_id = _job_id()
    try:
        stored_hashes = storage.put_inputs(job_id, {"main.pdf": drawing.read_bytes()})
        assert stored_hashes["main.pdf"] == delivery.input_hashes["main"]
        expected_delivery = json.dumps(
            delivery.model_dump(mode="json"),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        assert str(drawing.parent) not in expected_delivery.decode("utf-8")
        index = storage.publish(job_id, delivery)
        assert index["string_count"] == 3
        assert index["version"] == delivery.version
        assert index["delivery_sha256"] == _sha256(expected_delivery)
        _assert_bson_safe(services["mongo"][services["database"]])

        page_one = storage.result(job_id, index, page=1, page_size=2)
        assert page_one["page"] == 1
        assert page_one["page_size"] == 2
        assert page_one["total"] == 3
        assert page_one["pages"] == 2
        assert page_one["has_more"] is True
        assert len(page_one["records"]) == 2
        assert page_one["items"] == page_one["records"]
        assert page_one["result"]["open_issue_count"] == 0
        assert type(page_one["result"]["unresolved_issue_count"]) is int
        assert page_one["result"]["unresolved_issue_count"] == unresolved_count
        assert page_one["issues"]["total"] == len(resolved_issues["issues"])
        assert type(page_one["issues"]["open"]) is int and page_one["issues"]["open"] == 0
        assert type(page_one["issues"]["unresolved"]) is int
        assert page_one["issues"]["unresolved"] == unresolved_count
        assert page_one["records"][0]["unresolved"]
        assert page_one["issues"]["page_unresolved"]

        page_two = storage.result(job_id, index, page=2, page_size=2)
        assert page_two["page"] == 2
        assert page_two["has_more"] is False
        assert len(page_two["records"]) == 1
        assert page_two["records"][0]["unresolved"]
        assert page_two["result"]["unresolved_issue_count"] == unresolved_count
        assert page_two["issues"]["unresolved"] == unresolved_count
        assert [record["string_id"] for record in page_one["records"] + page_two["records"]] == [
            item["string_id"] for item in delivery.topology["strings"]
        ]
        with pytest.raises(ValueError, match="outside"):
            storage.result(job_id, index, page=3, page_size=2)

        downloaded = storage.download(job_id, index)
        assert _sha256(downloaded) == index["delivery_sha256"]
        assert len(downloaded) == index["result_size"]
        assert downloaded == expected_delivery
    finally:
        storage.close()


def test_large_delivery_is_chunked_and_digest_checked(services: dict[str, Any]) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    try:
        delivery = _delivery(
            "large-" + uuid4().hex,
            {},
            count=3,
            huge_string=5 * 1024 * 1024,
            manifest_blob=18 * 1024 * 1024,
        )
        index = storage.publish(job_id, delivery)
        assert index["result_size"] > 20 * 1024 * 1024
        assert index["chunk_count"] >= 5
        database = services["mongo"][services["database"]]
        _assert_bson_safe(database)
        row = database["published_strings"].find_one(
            {"job_id": job_id, "version": delivery.version, "ordinal": 0}
        )
        assert row is not None and row["encoding"] == "chunks"

        page = storage.result(job_id, index, page=1, page_size=1)
        assert len(page["records"][0]["string"]["huge_notes"]) == 5 * 1024 * 1024
        downloaded = json.loads(storage.download(job_id, index))
        assert len(downloaded["manifest"]["blob"]) == 18 * 1024 * 1024
        assert downloaded["version"] == delivery.version

        chunk = database["published_chunks"].find_one({
            "job_id": job_id,
            "version": delivery.version,
            "scope": "string",
            "name": "0",
            "part": 0,
        })
        assert chunk is not None
        corrupted = bytearray(chunk["data"])
        corrupted[0] ^= 0xFF
        database["published_chunks"].update_one({"_id": chunk["_id"]}, {"$set": {"data": bytes(corrupted)}})
        with pytest.raises(StorageIntegrityError):
            storage.result(job_id, index, page=1, page_size=1)
        with pytest.raises(StorageIntegrityError):
            storage.publish(job_id, delivery)

        object_summary = storage._stat_object(index["result_object"])
        assert object_summary is not None
        services["minio"].put_object(
            services["bucket"],
            index["result_object"],
            io.BytesIO(b"corrupted result object"),
            len(b"corrupted result object"),
        )
        with pytest.raises(StorageIntegrityError):
            storage.download(job_id, index)
    finally:
        storage.close()


def test_official_mongodb_checkpointer_persists_and_resumes(services: dict[str, Any]) -> None:
    pytest.importorskip("langgraph.graph")
    from langgraph.graph import END, START, StateGraph

    class State(TypedDict):
        count: int
        trail: list[str]

    def increment(state: State) -> dict[str, Any]:
        return {"count": state["count"] + 1, "trail": [*state.get("trail", []), "incremented"]}

    settings = services["settings"]
    storage = Storage(settings)
    reopened = Storage(settings)
    try:
        saver = storage.checkpointer()
        assert storage.checkpointer() is saver
        builder = StateGraph(State)
        builder.add_node("increment", increment)
        builder.add_edge(START, "increment")
        builder.add_edge("increment", END)
        graph = builder.compile(checkpointer=saver)
        thread_id = f"thread-{uuid4().hex}"
        config = {"configurable": {"thread_id": thread_id}}
        output = graph.invoke({"count": 0, "trail": []}, config)
        assert output == {"count": 1, "trail": ["incremented"]}

        restored_saver = reopened.checkpointer()
        snapshot = graph.get_state(config)
        assert snapshot.values == output
        assert restored_saver.get_tuple(config) is not None
        assert restored_saver.get_tuple({"configurable": {"thread_id": f"other-{uuid4().hex}"}}) is None
        database = services["mongo"][services["database"]]
        assert database["checkpoints"].count_documents({"thread_id": thread_id}) >= 1
    finally:
        storage.close()
        reopened.close()
