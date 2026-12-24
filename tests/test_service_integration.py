"""Cross-layer service tests from FastAPI through Celery to the real agent runtime."""

from __future__ import annotations
from contextlib import suppress

import os
import secrets
import shutil
import subprocess
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import uuid4

import pytest

pytest.importorskip("pydantic_settings")
pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
pytest.importorskip("celery")
pytest.importorskip("redis")
pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("httpx")
pytest.importorskip("multipart")
pymupdf = pytest.importorskip("pymupdf")

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from minio import Minio
from pymongo import MongoClient
from redis import Redis

from pv_service import worker
from pv_service.database import Repository
from pv_service.settings import ServiceSettings
from pv_service.storage import Storage


MONGO_IMAGE = os.environ.get("PV_TEST_MONGO_IMAGE", "mongo:8.0")
REDIS_IMAGE = os.environ.get("PV_TEST_REDIS_IMAGE", "redis:7-alpine")
MINIO_IMAGE_CANDIDATES = tuple(dict.fromkeys(
    image for image in (
        os.environ.get("PV_TEST_MINIO_IMAGE"),
        "minio/minio:latest",
        "harbor.djicorp.com/es310/public/minio:latest",
    ) if image
))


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
def isolated_services(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if shutil.which("docker") is None:
        pytest.skip("Docker is unavailable")
    if _docker("info", check=False).returncode != 0:
        pytest.skip("Docker daemon is unavailable")

    images = set(_docker("images", "--format", "{{.Repository}}:{{.Tag}}").stdout.splitlines())
    if MONGO_IMAGE not in images or REDIS_IMAGE not in images:
        pytest.skip("Isolated MongoDB or Redis image is unavailable")
    minio_image = next((image for image in MINIO_IMAGE_CANDIDATES if image in images), None)
    if minio_image is None:
        pytest.skip("Isolated MinIO image is unavailable")

    token = uuid4().hex[:12]
    mongo_name = f"pv-integration-mongo-{token}"
    redis_name = f"pv-integration-redis-{token}"
    minio_name = f"pv-integration-minio-{token}"
    access_key = f"test-{secrets.token_hex(6)}"
    secret_key = f"test-{secrets.token_hex(12)}"
    database_name = f"pv_integration_{token}"
    bucket = f"pv-integration-{token}"
    containers: list[str] = []
    mongo_client: MongoClient | None = None
    minio_client: Minio | None = None
    redis_client: Redis | None = None
    try:
        for arguments, label in (
            ((
                "run", "--rm", "-d", "--name", mongo_name,
                "--label", "pv-service-integration=1", "--publish", "127.0.0.1::27017",
                "--tmpfs", "/data/db",
                MONGO_IMAGE, "--bind_ip_all", "--quiet",
            ), MONGO_IMAGE),
            ((
                "run", "--rm", "-d", "--name", redis_name,
                "--label", "pv-service-integration=1", "--publish", "127.0.0.1::6379",
                "--tmpfs", "/data",
                REDIS_IMAGE, "redis-server", "--appendonly", "no",
            ), REDIS_IMAGE),
        ):
            containers.append(arguments[4])
            started = _docker(*arguments, check=False)
            if started.returncode != 0:
                pytest.skip(f"Could not start isolated {label} container")

        containers.append(minio_name)
        started = _docker(
            "run", "--rm", "-d", "--name", minio_name,
            "--label", "pv-service-integration=1", "--publish", "127.0.0.1::9000",
            "--tmpfs", "/data",
            "--env", f"MINIO_ROOT_USER={access_key}",
            "--env", f"MINIO_ROOT_PASSWORD={secret_key}",
            minio_image, "server", "/data", "--console-address", ":9001",
            check=False,
        )
        if started.returncode != 0:
            pytest.skip("Could not start an isolated MinIO container")

        mongo_port = _published_port(mongo_name, 27017)
        redis_port = _published_port(redis_name, 6379)
        minio_port = _published_port(minio_name, 9000)
        mongo_uri = f"mongodb://127.0.0.1:{mongo_port}/"
        redis_url = f"redis://127.0.0.1:{redis_port}/0"

        def mongo_probe() -> None:
            probe = MongoClient(mongo_uri, serverSelectionTimeoutMS=500)
            try:
                probe.admin.command("ping")
            finally:
                probe.close()

        def redis_probe() -> None:
            probe = Redis.from_url(redis_url, socket_connect_timeout=1, socket_timeout=1)
            try:
                probe.ping()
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
        _wait_until_ready(redis_probe, "Redis")
        _wait_until_ready(minio_probe, "MinIO")

        mongo_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
        redis_client = Redis.from_url(redis_url, decode_responses=True)
        minio_client = Minio(
            f"127.0.0.1:{minio_port}",
            access_key=access_key,
            secret_key=secret_key,
            secure=False,
        )
        yield {
            "mongodb_uri": mongo_uri,
            "mongodb_database": database_name,
            "minio_endpoint": f"127.0.0.1:{minio_port}",
            "minio_access_key": access_key,
            "minio_secret_key": secret_key,
            "minio_bucket": bucket,
            "redis_url": redis_url,
            "ledger_path": tmp_path_factory.mktemp("service-integration-ledger") / "jobs.db",
            "work_root": tmp_path_factory.mktemp("service-integration-work"),
            "mongo": mongo_client,
            "minio": minio_client,
            "redis": redis_client,
        }
    finally:
        if redis_client is not None:
            with suppress(Exception):
                redis_client.close()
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


def _tool_call(name: str, args: dict[str, Any], index: int) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": f"integration-call-{index}", "type": "tool_call"}],
    )


def _service_settings(isolated_services: dict[str, Any], token: str) -> ServiceSettings:
    return ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{isolated_services['ledger_path']}",
        redis_url=isolated_services["redis_url"],
        mongodb_uri=isolated_services["mongodb_uri"],
        mongodb_database=isolated_services["mongodb_database"],
        minio_endpoint=isolated_services["minio_endpoint"],
        minio_access_key=isolated_services["minio_access_key"],
        minio_secret_key=isolated_services["minio_secret_key"],
        minio_secure=False,
        minio_bucket=isolated_services["minio_bucket"],
        work_root=isolated_services["work_root"],
        api_tokens={"integration": token},
        vlm_api_key=None,
        sandbox_domain=None,
        sandbox_key=None,
        otel_enabled=False,
    )


def _install_worker(
    monkeypatch: pytest.MonkeyPatch,
    settings: ServiceSettings,
    runtime: Any,
) -> None:
    dependencies = worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=Repository,
        storage_factory=Storage,
        runtime=runtime,
        redis_factory=lambda url: Redis.from_url(url, decode_responses=True),
    )
    monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", dependencies)
    cel_conf = worker.celery_app.conf.changes
    monkeypatch.setitem(cel_conf, "task_always_eager", True)
    monkeypatch.setitem(cel_conf, "task_eager_propagates", True)
    monkeypatch.setitem(cel_conf, "broker_url", settings.redis_url)
    monkeypatch.setitem(cel_conf, "result_backend", settings.redis_url)


def _api_snapshot(
    client: TestClient,
    job_id: str,
    headers: dict[str, str],
    suffix: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    response = client.get(f"/jobs/{job_id}{suffix}", headers=headers, **kwargs)
    return {
        "status": response.status_code,
        "json": response.json(),
        "content": response.content,
        "headers": dict(response.headers),
    }


def _observing_progress(
    progress: Any,
    context: dict[str, Any],
    job_id: str,
    headers: dict[str, str],
) -> tuple[Any, dict[str, Any]]:
    observed: dict[str, Any] = {"before_preview": None, "previews": []}

    def observe(status: str, data: dict[str, Any]) -> None:
        progress(status, data)
        client = context.get("client")
        if client is None or not isinstance(data, dict):
            return
        if (
            observed["before_preview"] is None
            and not observed["previews"]
            and not data.get("preview_task_id")
        ):
            observed["before_preview"] = {
                "job": _api_snapshot(client, job_id, headers),
                "preview": _api_snapshot(client, job_id, headers, "/preview"),
                "preview_download": _api_snapshot(client, job_id, headers, "/preview/download"),
            }
        if data.get("preview_task_id"):
            observed["previews"].append({
                "job": _api_snapshot(client, job_id, headers),
                "preview": _api_snapshot(
                    client, job_id, headers, "/preview", params={"page": 1, "page_size": 10}
                ),
                "preview_download": _api_snapshot(client, job_id, headers, "/preview/download"),
                "results": _api_snapshot(client, job_id, headers, "/results"),
                "download": _api_snapshot(client, job_id, headers, "/download"),
            })

    return observe, observed
