"""Cross-layer service tests from FastAPI through Celery to the real agent runtime."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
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
pytest.importorskip("fastmcp")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("httpx")
pytest.importorskip("multipart")
pymupdf = pytest.importorskip("pymupdf")

from celery.signals import task_postrun, task_prerun
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.mongodb import MongoDBSaver
from minio import Minio
from pymongo import MongoClient
from redis import Redis

from pv_agent.runtime import run_booklet
from pv_service import worker
from pv_service.api import create_app
from pv_service.database import Repository
from pv_service.settings import ServiceSettings
from pv_service.storage import Storage


MONGO_IMAGE = "mongo:8.0"
REDIS_IMAGE = "redis:7-alpine"
MINIO_IMAGE_CANDIDATES = (
    "harbor.djicorp.com/es310/public/minio:latest",
    "minio/minio:latest",
)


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
                MONGO_IMAGE, "--bind_ip_all", "--quiet",
            ), MONGO_IMAGE),
            ((
                "run", "--rm", "-d", "--name", redis_name,
                "--label", "pv-service-integration=1", "--publish", "127.0.0.1::6379",
                REDIS_IMAGE, "redis-server", "--appendonly", "no",
            ), REDIS_IMAGE),
        ):
            started = _docker(*arguments, check=False)
            if started.returncode != 0:
                pytest.skip(f"Could not start isolated {label} container")
            containers.append(arguments[4])

        started = _docker(
            "run", "--rm", "-d", "--name", minio_name,
            "--label", "pv-service-integration=1", "--publish", "127.0.0.1::9000",
            "--env", f"MINIO_ROOT_USER={access_key}",
            "--env", f"MINIO_ROOT_PASSWORD={secret_key}",
            minio_image, "server", "/data", "--console-address", ":9001",
            check=False,
        )
        if started.returncode != 0:
            pytest.skip("Could not start an isolated MinIO container")
        containers.append(minio_name)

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
            try:
                redis_client.close()
            except Exception:
                pass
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
        _tool_call("request_delivery", {"decision": "validated synthetic booklet"}, 5),
        AIMessage(content="delivered"),
    ]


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
        if self.index >= len(self.responses):
            raise AssertionError("Scripted model received an unexpected extra model call")
        message = self.responses[self.index]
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
            message = _tool_call("request_delivery", {"decision": "checked the three unresolved fields"}, 6)
        elif stage == 6:
            message = AIMessage(content="delivered")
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


def test_upload_runs_through_celery_and_real_agent_to_published_version(
    isolated_services: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [key for key in os.environ if key.startswith("PV_")]:
        monkeypatch.delenv(name, raising=False)

    token = f"integration-token-{uuid4().hex}"
    settings = _service_settings(isolated_services, token)
    seen: dict[str, Any] = {}

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        seen.update({
            "root": Path(root),
            "source": source,
            "references": dict(references),
            "settings": agent_settings,
            "expected": expected,
            "thread_id": thread_id,
            "checkpointer": checkpointer,
            "progress": progress,
        })
        model = ScriptedBookletModel(responses=_booklet_responses())
        review = await run_booklet(
            root,
            source,
            references,
            agent_settings,
            expected,
            thread_id,
            checkpointer,
            progress,
            model=model,
        )
        seen["model_calls"] = model.index
        return review

    _install_worker(monkeypatch, settings, runtime)

    celery_events: list[tuple[str, list[Any], str | None]] = []

    def on_prerun(task=None, args=None, kwargs=None, **extra: Any) -> None:
        if task is not None and task.name == worker.TASK_NAME:
            celery_events.append(("start", list(args or []), None))

    def on_postrun(task=None, args=None, kwargs=None, state=None, **extra: Any) -> None:
        if task is not None and task.name == worker.TASK_NAME:
            celery_events.append(("done", list(args or []), state))

    api_repo = Repository(settings)
    api_storage = Storage(settings)
    app = create_app(settings, repository=api_repo, storage=api_storage)
    main_pdf = _wiring_pdf_bytes()
    reference_pdf = _access_table_pdf_bytes()
    headers = {"Authorization": f"Bearer {token}"}
    task_prerun.connect(on_prerun, weak=False)
    task_postrun.connect(on_postrun, weak=False)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/jobs",
                headers=headers,
                data={"project": "station-143", "expected": "1"},
                files=[
                    ("source", ("drawing.pdf", main_pdf, "application/pdf")),
                    ("references", ("access-table.pdf", reference_pdf, "application/pdf")),
                ],
            )
            assert response.status_code == 202, response.text
            created = response.json()
            job_id = created["id"]

            assert created["status"] == "completed"
            assert created["owner"] == "integration"
            assert created["project"] == "station-143"
            assert created["expected"] == 1
            assert created["inputs"] == {
                "main.pdf": hashlib.sha256(main_pdf).hexdigest(),
                "ref1.pdf": hashlib.sha256(reference_pdf).hexdigest(),
            }
            assert celery_events == [
                ("start", [job_id], None),
                ("done", [job_id], "SUCCESS"),
            ]

            assert seen["source"] == "main.pdf"
            assert seen["references"] == {"ref1": "ref1.pdf"}
            assert seen["settings"] is settings
            assert seen["expected"] == 1
            assert seen["thread_id"] == job_id
            assert seen["root"] == (settings.work_root / job_id).resolve()
            assert isinstance(seen["checkpointer"], MongoDBSaver)
            assert callable(seen["progress"])
            assert seen["model_calls"] == 6

            job_response = client.get(f"/jobs/{job_id}", headers=headers)
            assert job_response.status_code == 200
            job = job_response.json()
            assert job["status"] == "completed"
            assert job["index"] is not None
            assert job["attempt"]
            assert job["progress"]["problems"] == []
            assert job["progress"]["decision"] == "validated synthetic booklet"
            index = job["index"]
            version = index["version"]

            results_response = client.get(f"/jobs/{job_id}/results", headers=headers, params={"page": 1, "page_size": 10})
            assert results_response.status_code == 200, results_response.text
            results = results_response.json()
            assert results["job_id"] == job_id
            assert results["version"] == version
            assert results["delivery_sha256"] == index["delivery_sha256"]
            assert results["status"] == "completed"
            assert results["decision"] == "validated synthetic booklet"
            assert results["total"] == 1
            assert results["summary"]["module_count"] == 2
            assert results["summary"]["string_count"] == 1
            assert results["summary"]["series_edge_count"] == 1
            assert results["result"]["open_issue_count"] == 0
            assert results["result"]["unresolved_issue_count"] == 0
            assert len(results["records"]) == 1
            record = results["records"][0]
            assert record["string_id"] == "Q1-01"
            assert len(record["string"]["member_ids"]) == 2
            assert len(record["string"]["edges"]) == 1
            assert record["connection"]["inverter_id"] == "Q1"
            assert record["connection"]["mppt"] == "MPPT1"
            assert record["connection"]["terminal"] == "1"
            assert record["connection"]["inverter_status"] == "confirmed"
            assert record["connection"]["mppt_status"] == "confirmed"
            assert record["connection"]["terminal_status"] == "confirmed"
            assert len(record["evidence"]["modules"]) == 2
            assert record["evidence"]["source_refs"]

            download_response = client.get(f"/jobs/{job_id}/download", headers=headers)
            assert download_response.status_code == 200, download_response.text
            assert hashlib.sha256(download_response.content).hexdigest() == index["delivery_sha256"]
            assert len(download_response.content) == index["result_size"]
            downloaded = json.loads(download_response.content)
            assert downloaded["version"] == version
            assert downloaded["status"] == "completed"
            assert downloaded["topology"]["summary"]["string_count"] == 1
            assert downloaded["topology"]["electrical_topology"]["string_connections"][0]["mppt"] == "MPPT1"
            assert downloaded["provenance"]["tool"] == "extract"
            assert downloaded["provenance"]["model"] == settings.vlm_model

        root = settings.work_root / job_id
        assert (root / "main.pdf").read_bytes() == main_pdf
        assert (root / "ref1.pdf").read_bytes() == reference_pdf
        assert (root / "booklet.json").is_file()
        assert (root / "selection.json").is_file()
        accepted = json.loads((root / "accepted.json").read_text(encoding="utf-8"))
        assert accepted == downloaded

        actions = [
            json.loads(line)
            for line in (root / "actions.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        lead_actions = [item for item in actions if item.get("role") == "lead"]
        assert [item["tool"] for item in lead_actions] == [
            "view_unit",
            "view_unit",
            "classify_units",
            "extract",
            "request_delivery",
        ]
        assert [item["args"]["unit_id"] for item in lead_actions[:2]] == ["P1", "ref1-P1"]
        assert lead_actions[-1]["problems"] == 0
        assert lead_actions[-1]["decision"] == "validated synthetic booklet"
        runtime_start = next(item for item in actions if item.get("tool") == "run_start")
        runtime_end = next(item for item in actions if item.get("tool") == "run_end")
        skills_loaded = next(item for item in actions if item.get("tool") == "skills_loaded")
        assert runtime_start["checkpointer"] == "MongoDBSaver"
        assert runtime_end["status"] == "delivered"
        assert runtime_end["delivery"] == version
        assert runtime_end["problems"] == 0
        assert skills_loaded["count"] == 1
        assert skills_loaded["warnings"] == 0

        database = isolated_services["mongo"][isolated_services["mongodb_database"]]
        published_meta = database["published_versions"].find_one({"job_id": job_id, "version": version})
        assert published_meta is not None
        assert published_meta["status"] == "completed"
        assert published_meta["string_count"] == 1
        assert published_meta["module_count"] == 2
        string_rows = list(database["published_strings"].find({"job_id": job_id, "version": version}))
        assert len(string_rows) == 1
        assert string_rows[0]["string_id"] == "Q1-01"
        assert string_rows[0]["body"]["connection"]["terminal"] == "1"
        assert database["checkpoints"].count_documents({"thread_id": job_id}) > 0
        assert database["checkpoint_writes"].count_documents({"thread_id": job_id}) > 0
        work_doc = database["service_work"].find_one({"_id": job_id})
        assert work_doc is not None
        assert {"main.pdf", "ref1.pdf"} <= set(work_doc["files"])
        assert database["service_artifacts"].count_documents({"job_id": job_id}) > 0

        stored = isolated_services["minio"].get_object(
            isolated_services["minio_bucket"], index["result_object"]
        )
        try:
            stored_bytes = stored.read()
        finally:
            close = getattr(stored, "close", None)
            if close:
                close()
            release = getattr(stored, "release_conn", None)
            if release:
                release()
        assert stored_bytes == download_response.content

        redis = isolated_services["redis"]
        assert redis.get(worker.lock_key(job_id)) is None
        cached = json.loads(redis.get(worker.cache_key(job_id, job["attempt"])))
        assert cached["job_id"] == job_id
        assert cached["attempt"] == job["attempt"]
        assert cached["status"] == "validating"

        persisted = api_repo.get(job_id, owner="integration")
        assert persisted is not None
        assert persisted["status"] == "completed"
        assert persisted["index"] == index
    finally:
        task_prerun.disconnect(on_prerun)
        task_postrun.disconnect(on_postrun)
        api_storage.close()
        api_repo.engine.dispose()


def test_positive_unresolved_issue_count_publishes_and_queries(
    isolated_services: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [key for key in os.environ if key.startswith("PV_")]:
        monkeypatch.delenv(name, raising=False)

    token = f"integration-token-{uuid4().hex}"
    settings = _service_settings(isolated_services, token)
    seen: dict[str, Any] = {}

    async def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        seen.update({
            "root": Path(root),
            "source": source,
            "references": dict(references),
            "settings": agent_settings,
            "expected": expected,
            "thread_id": thread_id,
            "checkpointer": checkpointer,
            "progress": progress,
        })
        model = DeferUnresolvedBookletModel()
        review = await run_booklet(
            root,
            source,
            references,
            agent_settings,
            expected,
            thread_id,
            checkpointer,
            progress,
            model=model,
        )
        seen["model_calls"] = model.index
        return review

    _install_worker(monkeypatch, settings, runtime)
    celery_events: list[tuple[str, list[Any], str | None]] = []

    def on_prerun(task=None, args=None, kwargs=None, **extra: Any) -> None:
        if task is not None and task.name == worker.TASK_NAME:
            celery_events.append(("start", list(args or []), None))

    def on_postrun(task=None, args=None, kwargs=None, state=None, **extra: Any) -> None:
        if task is not None and task.name == worker.TASK_NAME:
            celery_events.append(("done", list(args or []), state))

    api_repo = Repository(settings)
    api_storage = Storage(settings)
    app = create_app(settings, repository=api_repo, storage=api_storage)
    main_pdf = _wiring_pdf_bytes()
    headers = {"Authorization": f"Bearer {token}"}
    task_prerun.connect(on_prerun, weak=False)
    task_postrun.connect(on_postrun, weak=False)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/jobs",
                headers=headers,
                data={"project": "station-143", "expected": "1"},
                files=[("source", ("drawing.pdf", main_pdf, "application/pdf"))],
            )
            assert response.status_code == 202, response.text
            created = response.json()
            job_id = created["id"]
            assert created["status"] == "completed_with_unresolved"
            assert created["owner"] == "integration"
            assert created["inputs"] == {"main.pdf": hashlib.sha256(main_pdf).hexdigest()}
            assert celery_events == [
                ("start", [job_id], None),
                ("done", [job_id], "SUCCESS"),
            ]
            assert seen["source"] == "main.pdf"
            assert seen["references"] == {}
            assert seen["thread_id"] == job_id
            assert isinstance(seen["checkpointer"], MongoDBSaver)
            assert seen["model_calls"] == 7

            job_response = client.get(f"/jobs/{job_id}", headers=headers)
            assert job_response.status_code == 200
            job = job_response.json()
            assert job["status"] == "completed_with_unresolved"
            assert job["index"] is not None
            assert job["progress"]["problems"] == []
            assert job["progress"]["decision"] == "checked the three unresolved fields"
            index = job["index"]
            version = index["version"]

            results_response = client.get(
                f"/jobs/{job_id}/results", headers=headers, params={"page": 1, "page_size": 10}
            )
            assert results_response.status_code == 200, results_response.text
            results = results_response.json()
            assert results["status"] == "completed_with_unresolved"
            assert results["version"] == version
            assert results["summary"]["module_count"] == 2
            assert results["summary"]["string_count"] == 1
            assert results["summary"]["series_edge_count"] == 1
            assert results["result"]["open_issue_count"] == 0
            assert results["result"]["unresolved_issue_count"] == 3
            assert results["issues"]["open"] == 0
            assert results["issues"]["unresolved"] == 3
            assert len(results["issues"]["page_unresolved"]) == 3
            assert len(results["records"]) == 1
            record = results["records"][0]
            assert record["string_id"] == "Q1-01"
            assert len(record["string"]["member_ids"]) == 2
            assert len(record["string"]["edges"]) == 1
            assert len(record["issues"]) == 3
            assert len(record["unresolved"]) == 3
            assert record["connection"]["inverter_id"] is None
            assert record["connection"]["mppt"] is None
            assert record["connection"]["terminal"] is None
            assert record["connection"]["inverter_status"] == "unresolved"
            assert record["connection"]["mppt_status"] == "unresolved"
            assert record["connection"]["terminal_status"] == "unresolved"
            assert len(record["evidence"]["modules"]) == 2

            download_response = client.get(f"/jobs/{job_id}/download", headers=headers)
            assert download_response.status_code == 200, download_response.text
            assert hashlib.sha256(download_response.content).hexdigest() == index["delivery_sha256"]
            downloaded = json.loads(download_response.content)
            assert downloaded["status"] == "completed_with_unresolved"
            assert downloaded["result"]["open_issues"] == 0
            assert downloaded["result"]["unresolved_issues"] == 3
            assert downloaded["topology"]["summary"]["module_count"] == 2
            assert downloaded["topology"]["summary"]["string_count"] == 1
            assert downloaded["topology"]["summary"]["series_edge_count"] == 1
            assert len(downloaded["topology"]["unresolved"]) == 3
            assert all(item["status"] == "unresolved" for item in downloaded["topology"]["unresolved"])

        root = settings.work_root / job_id
        accepted = json.loads((root / "accepted.json").read_text(encoding="utf-8"))
        assert accepted == downloaded
        actions = [
            json.loads(line)
            for line in (root / "actions.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        lead_actions = [item for item in actions if item.get("role") == "lead"]
        assert [item["tool"] for item in lead_actions] == [
            "view_unit",
            "classify_units",
            "extract",
            "read_artifact",
            "extract",
            "request_delivery",
        ]
        corrected = next(item for item in lead_actions if item["tool"] == "extract" and item.get("args", {}).get("config"))
        assert len(corrected["args"]["config"]["corrections"]) == 3
        assert all(item["type"] == "unresolved" for item in corrected["args"]["config"]["corrections"])
        assert lead_actions[-1]["problems"] == 0
        runtime_end = next(item for item in actions if item.get("tool") == "run_end")
        assert runtime_end["status"] == "delivered"
        assert runtime_end["delivery"] == version
        assert runtime_end["problems"] == 0

        database = isolated_services["mongo"][isolated_services["mongodb_database"]]
        published_meta = database["published_versions"].find_one({"job_id": job_id, "version": version})
        assert published_meta is not None
        assert published_meta["status"] == "completed_with_unresolved"
        assert published_meta["string_count"] == 1
        assert published_meta["module_count"] == 2
        string_rows = list(database["published_strings"].find({"job_id": job_id, "version": version}))
        assert len(string_rows) == 1
        assert len(string_rows[0]["body"]["unresolved"]) == 3

        redis = isolated_services["redis"]
        assert redis.get(worker.lock_key(job_id)) is None
        persisted = api_repo.get(job_id, owner="integration")
        assert persisted is not None
        assert persisted["status"] == "completed_with_unresolved"
        assert persisted["index"] == index
    finally:
        task_prerun.disconnect(on_prerun)
        task_postrun.disconnect(on_postrun)
        api_storage.close()
        api_repo.engine.dispose()
