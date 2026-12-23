"""Exercise the real Storage/Redis/Mongo path when Docker MinIO is unavailable."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from s3_stub import S3Stub


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=60)
    return result.stdout.strip()


def _wait(probe, label: str, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            probe()
            return
        except Exception as error:
            last = error
            time.sleep(0.2)
    raise AssertionError(f"{label} did not become ready") from last


@pytest.fixture(scope="module")
def real_services():
    pytest.importorskip("pymongo")
    if shutil.which("docker") is None:
        pytest.skip("docker is unavailable")
    images = _docker("images", "--format", "{{.Repository}}:{{.Tag}}")
    missing = [image for image in ("mongo:8.0", "redis:7-alpine") if image not in images.splitlines()]
    if missing:
        pytest.skip(f"required service images are unavailable: {missing}")

    from pymongo import MongoClient
    from redis import Redis

    mongo_port, redis_port = _port(), _port()
    suffix = uuid4().hex[:10]
    containers = [f"pv-real-mongo-{suffix}", f"pv-real-redis-{suffix}"]
    mongo = MongoClient(f"mongodb://127.0.0.1:{mongo_port}/", serverSelectionTimeoutMS=500)
    redis = Redis(host="127.0.0.1", port=redis_port, socket_connect_timeout=0.5)
    stub = S3Stub()
    try:
        _docker("run", "--rm", "-d", "--name", containers[0], "-p", f"127.0.0.1:{mongo_port}:27017",
                "mongo:8.0", "--bind_ip_all", "--quiet")
        _docker("run", "--rm", "-d", "--name", containers[1], "-p", f"127.0.0.1:{redis_port}:6379",
                "redis:7-alpine", "--save", "", "--appendonly", "no")
        _wait(lambda: mongo.admin.command("ping"), "MongoDB")
        _wait(lambda: redis.ping(), "Redis")
        settings = SimpleNamespace(
            work_root=Path("/tmp") / f"pv-real-work-{suffix}",
            minio_endpoint=stub.endpoint,
            minio_bucket=f"pv-real-{suffix}",
            minio_access_key="test-access",
            minio_secret_key="test-secret",
            minio_secure=False,
            mongodb_uri=f"mongodb://127.0.0.1:{mongo_port}/",
            mongodb_database=f"pv_real_{suffix}",
            redis_url=f"redis://127.0.0.1:{redis_port}/0",
        )
        yield {"settings": settings, "stub": stub, "redis_url": settings.redis_url}
    finally:
        stub.close()
        for container in containers:
            subprocess.run(["docker", "rm", "-f", "-v", container], check=False,
                           capture_output=True, text=True, timeout=60)
        mongo.close()
        redis.close()
        work_root = Path("/tmp") / f"pv-real-work-{suffix}"
        if work_root.exists():
            shutil.rmtree(work_root)


def test_real_storage_fault_recovery_with_mongo_redis_and_s3_endpoint(real_services):
    from pv_service import worker
    from pv_service.storage import Storage
    from redis import Redis

    settings = real_services["settings"]
    stub = real_services["stub"]
    job_id = f"job-{uuid4().hex}"
    main = b"%PDF-1.7\nreal storage fault test\n"
    reference = b"0\nSECTION\n2\nLINE\n0\n0\n0\n10\n10\n0\n"
    contract = {
        "schema_version": "2.0", "project": "array", "expected": 1,
        "created_at": "2026-01-01T00:00:00+00:00",
        "filenames": {"main.pdf": "main.pdf", "ref1.dxf": "ref1.dxf"},
    }

    storage = Storage(settings)
    redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        hashes = storage.put_inputs(job_id, {"main.pdf": main, "ref1.dxf": reference}, contract=contract)
        assert set(hashes) == {"main.pdf", "ref1.dxf"}
        keys = [key for key in stub.buckets[settings.minio_bucket] if key.startswith(f"jobs/{job_id}/inputs/")]
        assert len(keys) == 2
        assert storage._find_one(storage._inputs, {"_id": job_id}) is not None

        lease = worker.RedisJobLease(redis_client, job_id, ttl_seconds=30)
        contender = worker.RedisJobLease(redis_client, job_id, ttl_seconds=30)
        assert lease.acquire()
        assert not contender.acquire()
        lease.ensure_owned()
        lease.release()

        stub.fail_delete = True
        with pytest.raises(Exception):
            storage.delete_inputs(job_id)
        pending = storage._find_one(storage._inputs, {"_id": job_id})
        assert pending is not None and pending.get("cleanup_pending") is True
        assert any(key.startswith(f"jobs/{job_id}/inputs/") for key in stub.buckets[settings.minio_bucket])

        empty_repository = SimpleNamespace(pending_cleanups=lambda limit=20: [])
        dependencies = worker.WorkerDependencies(
            settings_factory=lambda: settings,
            repository_factory=lambda _settings: empty_repository,
            storage_factory=lambda current: Storage(current),
            runtime=None,
            redis_factory=lambda url: Redis.from_url(url, decode_responses=True),
        )
        stub.fail_delete = False
        result = worker.sweep_pending_cleanups(dependencies=dependencies, limit=10)
        assert result["cleaned"] == [job_id]
        assert result["failed"] == []
        assert storage._find_one(storage._inputs, {"_id": job_id}) is None
        assert not any(key.startswith(f"jobs/{job_id}/") for key in stub.buckets[settings.minio_bucket])

        evidence = {
            "backend": "real Storage + Mongo + Redis + S3-compatible HTTP endpoint",
            "job_id": job_id,
            "input_keys": keys,
            "fault_recovery": result,
            "redis_lease_compare_delete": True,
        }
        evidence_path = os.environ.get("PV_REAL_BACKEND_EVIDENCE")
        if evidence_path:
            Path(evidence_path).write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                                          encoding="utf-8")
    finally:
        redis_client.close()
        storage.close()
