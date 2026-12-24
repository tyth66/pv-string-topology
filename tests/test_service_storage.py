"""Integration tests for the service storage against isolated MongoDB and MinIO instances."""

from __future__ import annotations
from contextlib import suppress

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
from typing import Any, TypedDict
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import uuid4

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("langgraph.checkpoint.mongodb")
pytest.importorskip("pydantic_settings")

from minio import Minio
from pymongo import MongoClient

from pv_service.settings import ServiceSettings
from pv_service.storage import Storage


MONGO_IMAGE = os.environ.get("PV_TEST_MONGO_IMAGE", "mongo:8.0")
MINIO_IMAGE = os.environ.get("PV_TEST_MINIO_IMAGE", "minio/minio:latest")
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
        containers.append(mongo_name)
        started = _docker(
            "run", "--rm", "-d", "--name", mongo_name,
            "--label", "pv-storage-test=1", "--publish", "127.0.0.1::27017",
            "--tmpfs", "/data/db",
            MONGO_IMAGE, "--bind_ip_all", "--quiet",
            check=False,
        )
        if started.returncode != 0:
            pytest.skip("Could not start an isolated MongoDB container")
        containers.append(minio_name)
        started = _docker(
            "run", "--rm", "-d", "--name", minio_name,
            "--label", "pv-storage-test=1", "--publish", "127.0.0.1::9000",
            "--tmpfs", "/data",
            "--env", f"MINIO_ROOT_USER={access_key}",
            "--env", f"MINIO_ROOT_PASSWORD={secret_key}",
            MINIO_IMAGE, "server", "/data", "--console-address", ":9001",
            check=False,
        )
        if started.returncode != 0:
            pytest.skip("Could not start an isolated MinIO container")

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
            with suppress(Exception):
                if minio_client.bucket_exists(bucket):
                    for item in minio_client.list_objects(bucket, recursive=True):
                        if item.object_name:
                            minio_client.remove_object(bucket, item.object_name)
                    minio_client.remove_bucket(bucket)
        if mongo_client is not None:
            with suppress(Exception):
                mongo_client.drop_database(database_name)
            mongo_client.close()
        pending_removal = list(reversed(containers))
        for _ in range(2):
            retry = []
            for container in pending_removal:
                try:
                    _docker("rm", "-f", "-v", container, check=False)
                except Exception:
                    retry.append(container)
            pending_removal = retry


def _job_id() -> str:
    return f"job-{uuid4().hex}"


def register_inputs(storage, job_id, files):
    return storage.put_inputs(job_id, files, contract={
        "schema_version": "2.0", "project": "array", "expected": 1,
        "created_at": "2026-01-01T00:00:00+00:00", "filenames": {name: name for name in files},
    })


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_inputs_workspace_snapshot_and_same_root_restore(services: dict[str, Any]) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    root = services["work_root"] / job_id
    root.mkdir()
    main = b"%PDF-1.7\nmain booklet\n"
    reference = b"0\nSECTION\n2\nLINE\n0\n0\n0\n10\n10\n0\n"
    hashes = register_inputs(storage, job_id, {"main.pdf": main, "ref1.dxf": reference})
    assert hashes == {"main.pdf": _sha256(main), "ref1.dxf": _sha256(reference)}
    assert register_inputs(storage, job_id, {"main.pdf": main, "ref1.dxf": reference}) == hashes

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

    points = []
    for _ in range(2):
        storage.save_work(job_id, root, recovery_writer=points.append)
    assert points[0] == points[1]
    assert {"service_artifacts", "service_artifact_chunks", "service_work"}.isdisjoint(
        storage._db.list_collection_names()
    )
    storage.close()

    run_dir = root / "runs" / task_id
    shutil.rmtree(run_dir)
    shutil.rmtree(root / "experiments")
    (root / "empty-dir").rmdir()
    (root / "booklet.json").write_text("broken", encoding="utf-8")
    (root / "local-only.txt").write_text("remove on restore", encoding="utf-8")

    restored = Storage(settings)
    try:
        restored.restore(job_id, hashes, root, recovery_digest=points[-1])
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
        with pytest.raises(ValueError, match="same job directory"):
            restored.restore(job_id, hashes, other_root, recovery_digest=points[-1])
        assert not other_root.exists()

        (root / "booklet.json").write_text("keep-on-failed-restore", encoding="utf-8")
        wrong = dict(hashes)
        wrong["main.pdf"] = "0" * 64
        with pytest.raises(ValueError, match="Input hashes do not match"):
            restored.restore(job_id, wrong, root, recovery_digest=points[-1])
        assert (root / "booklet.json").read_text(encoding="utf-8") == "keep-on-failed-restore"

        with pytest.raises(ValueError, match="already fixed"):
            register_inputs(restored, job_id, {"main.pdf": b"different", "ref1.dxf": reference})
    finally:
        restored.close()


def test_delete_inputs_removes_document_and_objects(services: dict[str, Any]) -> None:
    settings = services["settings"]
    storage = Storage(settings)
    job_id = _job_id()
    root = services["work_root"] / job_id
    root.mkdir()
    try:
        hashes = register_inputs(storage, job_id, {"main.pdf": b"%PDF-1.7\n", "ref1.dxf": b"0\nLINE\n"})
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


def test_retries_upload_and_failed_restore_preserve_state(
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
        hashes = register_inputs(storage, job_id, {"main.pdf": main})
        assert attempts["count"] >= 2
        root = services["work_root"] / job_id
        root.mkdir()
        (root / "main.pdf").write_bytes(main)
        saved_booklet = b'{"task_id":"t1"}'
        (root / "booklet.json").write_bytes(saved_booklet)
        points = []
        storage.save_work(job_id, root, recovery_writer=points.append)

        booklet_key = f"jobs/{job_id}/work/objects/{_sha256(saved_booklet)}"
        services["minio"].remove_object(services["bucket"], booklet_key)
        (root / "booklet.json").write_bytes(b"local incomplete state")
        with pytest.raises(FileNotFoundError):
            storage.restore(job_id, hashes, root, recovery_digest=points[-1])
        assert (root / "booklet.json").read_bytes() == b"local incomplete state"

        storage._put_bytes(booklet_key, saved_booklet, _sha256(saved_booklet), content_type="application/json")
        storage.restore(job_id, hashes, root, recovery_digest=points[-1])
        assert (root / "booklet.json").read_bytes() == saved_booklet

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


def test_association_workspace_is_run_scoped_verified_and_temporary(services, tmp_path):
    from pv_service.storage import StorageIntegrityError

    run = _job_id()
    path = tmp_path / "checkpoint.zip"
    path.write_bytes(b"private Pi session and workspace")
    storage = Storage(services["settings"])
    try:
        digest = storage.store_association_workspace(run, path)
    finally:
        storage.close()

    other = Storage(services["settings"])
    restored = tmp_path / "restored.zip"
    try:
        with pytest.raises(FileNotFoundError):
            other.restore_association_workspace(_job_id(), digest, restored)
        other.restore_association_workspace(run, digest, restored)
        assert restored.read_bytes() == path.read_bytes()
        path.write_bytes(b"updated")
        latest = other.store_association_workspace(run, path)
        other.discard_association_workspace(run, digest)
        with pytest.raises(FileNotFoundError):
            other.restore_association_workspace(run, digest, restored)
        services["minio"].fput_object(services["bucket"], f"jobs/{run}/work/pi/{latest}.zip", str(restored))
        with pytest.raises(StorageIntegrityError, match="digest"):
            other.restore_association_workspace(run, latest, restored)
        other.cleanup_unpublished(run, None)
        with pytest.raises(FileNotFoundError):
            other.restore_association_workspace(run, latest, restored)
    finally:
        other.close()
