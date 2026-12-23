"""Cross-layer service tests from FastAPI through Celery to the real agent runtime."""

from __future__ import annotations
from contextlib import suppress

import json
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
pytest.importorskip("langgraph.checkpoint.mongodb")
pytest.importorskip("deepagents")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("httpx")
pytest.importorskip("multipart")
pymupdf = pytest.importorskip("pymupdf")

from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from minio import Minio
from pymongo import MongoClient
from redis import Redis

from pv_agent.runtime import run_booklet
from pv_service import worker
from pv_service.api import create_app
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


def _message_payloads(messages: list[Any]) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
        if isinstance(content, dict):
            payloads.append(content)
            continue
        texts: list[str] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        texts.append(block["text"])
                elif getattr(block, "type", None) == "text":
                    text = getattr(block, "text", None)
                    if isinstance(text, str):
                        texts.append(text)
        for text in texts:
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
    return payloads


def _booklet_responses() -> list[AIMessage]:
    return [
        _tool_call("view_unit", {"unit_id": "P1"}, 1),
        _tool_call("view_unit", {"unit_id": "ref1-P1"}, 2),
        _tool_call("classify_units", {"units": {
            "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible modules and cable"},
            "ref1-P1": {
                "decision": "reference",
                "roles": ["access"],
                "access": {
                    "row_tolerance_pt": 6,
                    "column_tolerance_pt": 8,
                    "inverter_id_pattern": r"Q[0-9]+",
                },
                "reason": "access table with Q1 rows",
            },
        }}, 3),
        _tool_call("extract", {}, 4),
        _tool_call("read_artifact", {"role": "topology"}, 5),
    ]


def _confirmation_tool_call(messages: list[Any], index: int) -> AIMessage:
    payloads = _message_payloads(messages)
    topology = next(
        (payload for payload in reversed(payloads)
         if isinstance(payload.get("relations"), dict)),
        None,
    )
    if topology is None:
        raise AssertionError("topology artifact was not visible to the scripted model")
    refs: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        unit_id = payload.get("unit_id")
        reference = payload.get("source_ref")
        if isinstance(unit_id, str) and isinstance(reference, dict):
            if reference.get("coordinate_frame"):
                refs.setdefault(unit_id, reference)
    expected_units = set(refs)
    if not expected_units:
        raise AssertionError("missing original view refs for confirmation")
    relations = topology.get("relations") or {}
    decisions: list[dict[str, Any]] = []

    def add_decision(row: dict[str, Any], field: str) -> None:
        assessment = row.get(field) if isinstance(row.get(field), dict) else {}
        actual = assessment.get("status")
        if actual == "unresolved":
            status, evidence_class = "unresolved", "unresolved"
        elif actual == "inferred":
            status, evidence_class = "inferred", "inferred"
        else:
            status, evidence_class = "confirmed", "direct"
        decisions.append({
            "target_object": row["uid"], "field": field, "status": status,
            "evidence_class": evidence_class,
            "reason": "scripted integration observation matching compiled relation status",
        })

    for row in relations.get("series") or []:
        for field in ("membership", "order"):
            add_decision(row, field)
    for row in relations.get("string_connections") or []:
        for field in ("inverter", "mppt", "terminal"):
            add_decision(row, field)
        if "connection_order" in row:
            add_decision(row, "connection_order")
    for name in ("terminal_mppts", "mppt_inverters"):
        for row in relations.get(name) or []:
            add_decision(row, "target")
    region_ids = sorted({
        item.get("region_id")
        for string in topology.get("strings") or []
        for item in string.get("source_refs") or []
        if isinstance(item, dict) and isinstance(item.get("region_id"), str)
    })
    return _tool_call("confirm_booklet", {
        "unit_ids": sorted(expected_units),
        "region_ids": region_ids,
        "source_refs": [refs[unit_id] for unit_id in sorted(expected_units)],
        "observation": "整页原图确认可见组件、串联路径与接入表对应关系。",
        "decisions": decisions,
    }, index)


class ScriptedBookletModel(BaseChatModel):
    """Deterministic LangChain chat model that drives the real Deep Agents graph."""

    responses: list[AIMessage]
    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "pv-integration-scripted"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> ScriptedBookletModel:
        return self

    def _generate(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.index < len(self.responses):
            message = self.responses[self.index]
        elif self.index == len(self.responses):
            message = _confirmation_tool_call(messages, 6)
        elif self.index == len(self.responses) + 1:
            message = _tool_call("request_delivery", {"decision": "validated synthetic booklet"}, 7)
        else:
            raise AssertionError("Scripted model received an unexpected extra model call")
        self.index += 1
        return ChatResult(generations=[ChatGeneration(message=message)])


class DeferUnresolvedBookletModel(BaseChatModel):
    """Drive the real graph to defer the three real missing-field issues."""

    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "pv-integration-defer-unresolved"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> DeferUnresolvedBookletModel:
        return self

    def _generate(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        stage = self.index
        self.index += 1
        payloads = _message_payloads(messages)
        if stage == 0:
            message = _tool_call("view_unit", {"unit_id": "P1"}, 1)
        elif stage == 1:
            message = _tool_call("classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible modules and cable"},
            }}, 2)
        elif stage == 2:
            message = _tool_call("extract", {}, 3)
        elif stage == 3:
            message = _tool_call("read_artifact", {"role": "issues"}, 4)
        elif stage == 4:
            view_ref = next(
                (
                    dict(payload["source_ref"])
                    for payload in reversed(payloads)
                    if payload.get("unit_id") == "P1" and isinstance(payload.get("source_ref"), dict)
                ),
                None,
            )
            issues = next(
                (
                    payload["issues"]
                    for payload in reversed(payloads)
                    if isinstance(payload.get("issues"), list) and payload["issues"]
                ),
                None,
            )
            assert view_ref is not None, payloads
            assert issues is not None and len(issues) == 3, payloads
            assert {item.get("type") for item in issues} == {"missing_inverter", "missing_mppt", "missing_terminal"}
            assert all(item.get("status") == "open" and item.get("can_defer") is True for item in issues)
            corrections = [
                {
                    "type": "unresolved",
                    "issue_id": item["issue_id"],
                    "reason": f"checked original for {item['type']}",
                    "checked_refs": [view_ref],
                }
                for item in issues
            ]
            message = _tool_call("extract", {"extraction_config": {"corrections": corrections}}, 5)
        elif stage == 5:
            message = _tool_call("read_artifact", {"role": "topology"}, 6)
        elif stage == 6:
            message = _confirmation_tool_call(messages, 7)
        elif stage == 7:
            message = _tool_call("request_delivery", {"decision": "checked the three unresolved fields"}, 8)
        else:
            raise AssertionError("DeferUnresolvedBookletModel received an unexpected extra model call")
        return ChatResult(generations=[ChatGeneration(message=message)])


def _wiring_pdf_bytes() -> bytes:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((25, 45), (84, 45), color=(0, 0.5, 0), width=0.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        return document.tobytes()


def _access_table_pdf_bytes() -> bytes:
    with pymupdf.open() as document:
        page = document.new_page(width=220, height=200)
        for text, x, y in (
            ("逆变器接入表格", 5, 10),
            ("Q1", 12, 20),
            ("MPPT编号", 5, 35),
            ("MPPT端子编号", 5, 47),
            ("组串编号", 5, 58),
            ("组串块数", 5, 69),
            ("MPPT1", 55, 35),
            ("1", 55, 47),
            ("01", 55, 58),
            ("2", 55, 69),
        ):
            page.insert_text((x, y), text, fontsize=6, fontname="china-s")
        cell = next(word for word in page.get_text("words") if word[4] == "MPPT1")
        centre = (cell[1] + cell[3]) / 2
        for x in (cell[0] - 3, cell[2] + 3):
            page.draw_rect(pymupdf.Rect(x, centre - 2, x + 0.2, centre + 2), fill=(0, 0, 0), color=None)
        return document.tobytes()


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


@pytest.mark.parametrize("unresolved", [False, True])
def test_default_upload_runs_celery_and_shared_model_to_immutable_bundle(isolated_services, monkeypatch, unresolved):
    from pv_topology.contracts.bundle import read_bundle

    token = f"integration-token-{uuid4().hex}"
    settings = _service_settings(isolated_services, token)

    seen = {}

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        observe, seen["live"] = _observing_progress(progress, {"client": client}, thread_id, {})
        model = DeferUnresolvedBookletModel() if unresolved else ScriptedBookletModel(responses=_booklet_responses())
        return await run_booklet(root, source, references, agent_settings, expected, thread_id,
                                 checkpointer, observe, model=model, freeze_after_delivery=False)

    _install_worker(monkeypatch, settings, runtime)
    repo = Repository(settings)
    storage = Storage(settings)
    app = create_app(settings, repository=repo, storage=storage)
    files = [("source", ("drawing.pdf", _wiring_pdf_bytes(), "application/pdf")),
             ("references", ("access-table.pdf", _access_table_pdf_bytes(), "application/pdf"))]
    if unresolved:
        files.pop()
    data = {"project": "integration", "expected": "1"}
    old = {"Accept": "application/json;version=1.0"}
    try:
        with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
            assert client.post("/jobs", headers=old, data=data, files=files).status_code == 406
            response = client.post("/jobs", data=data, files=files)
            assert response.status_code == 202, response.text
            job = response.json()
            assert job["status"] == ("completed_with_unresolved" if unresolved else "completed"), job
            job_id = job["job_id"]
            assert client.get(f"/jobs/{job_id}/download", headers=old).status_code == 406
            assert client.get(f"/jobs/{job_id}", headers=old).status_code == 406
            result = client.get(f"/jobs/{job_id}/results").json()
            assert result["version"] == job["version"]
            bundle = client.get(f"/jobs/{job_id}/download").json()
            assert bundle["manifest.json"]["version"] == job["version"]
            snapshot = read_bundle(bundle)
            assert snapshot.strings(1, 1)["items"] == result["items"]
            assert snapshot.report["summary"]["series_edge_count"] == 1
            assert not (settings.work_root / job_id).exists()
            assert repo.recovery_point(job_id) is None
            assert "published_versions" not in storage._db.list_collection_names()
            if unresolved:
                assert len(bundle["issues.json"]["issues"]) >= 3
            assert seen["live"]["before_preview"]["preview"]["status"] == 409
            assert seen["live"]["previews"]
            for live in seen["live"]["previews"]:
                assert live["download"]["status"] == live["results"]["status"] == 409
                preview = read_bundle(live["preview_download"]["json"], preview=True)
                assert preview.strings(1, 10)["items"] == live["preview"]["json"]["items"]
                assert live["job"]["json"]["preview_version"] == live["preview"]["json"]["version"]
            assert client.get(f"/jobs/{job_id}/preview").status_code == 409
            assert isolated_services["redis"].get(worker.lock_key(job_id)) is None
    finally:
        storage.close()
        repo.engine.dispose()
