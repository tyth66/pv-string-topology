"""Service-layer regressions using SQLite and fake storage/queue boundaries."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import threading

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")
pytest.importorskip("httpx")
pytest.importorskip("multipart")

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import inspect, select

from pv_service.api import app as module_app
from pv_service.api import _job_view, create_app
from pv_service.database import Project, ProjectPermission, Repository, User
from pv_service.settings import ServiceSettings


ALICE = "alice-token"
BOB = "bob-token"
ALICE_HEADERS = {"Authorization": f"Bearer {ALICE}"}
BOB_HEADERS = {"Authorization": f"Bearer {BOB}"}


def _settings(tmp_path, tokens: dict[str, str] | None = None, **overrides) -> ServiceSettings:
    values = {
        "database_url": f"sqlite:///{tmp_path / 'service.db'}",
        "redis_url": "redis://localhost:6379/0",
        "mongodb_uri": "mongodb://localhost:27017",
        "minio_endpoint": "localhost:9000",
        "minio_access_key": "test-access",
        "minio_secret_key": SecretStr("test-minio-secret"),
        "minio_secure": False,
        "minio_bucket": "pv-results",
        "work_root": tmp_path / "work",
        "api_tokens": tokens or {"alice": ALICE, "bob": BOB},
    }
    values.update(overrides)
    return ServiceSettings(_env_file=None, **values)


def test_job_view_exposes_station_booklet_progress():
    view = _job_view({
        "id": "station-job",
        "project": "site",
        "status": "running",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "updated_at": "2026-12-20T00:01:00+00:00",
        "progress": {
            "phase": "running",
            "booklet_id": "ac",
            "booklets": {
                "dc": {"status": "completed", "version": "v-dc"},
                "ac": {"status": "running"},
            },
        },
    })

    assert view["progress"]["total_booklets"] == 2
    assert view["progress"]["completed_booklets"] == 1
    assert view["progress"]["failed_booklets"] == 0
    assert view["progress"]["current_booklet"] == "ac"
    assert view["progress"]["station_phase"] == "running"


def test_job_view_exposes_acceptance_recovery_and_problem_summary():
    acceptance = {
        "required_fields": 964,
        "reviewed_fields": 934,
        "confirmed_fields": 928,
        "inferred_fields": 0,
        "unresolved_fields": 6,
        "missing_fields": 30,
        "review_complete": False,
        "affected_strings": 5,
        "missing": [{
            "unit_id": "P10", "label": "N01ZC08", "bbox": [480, 520, 560, 550],
            "fields": ["membership", "order"], "targets": ["series-1"],
        }],
    }
    recovery = {"attempts": 1, "max_attempts": 1, "state": "exhausted", "reason": "missing_acceptance_fields"}
    view = _job_view({
        "id": "incomplete-job",
        "project": "site",
        "status": "incomplete",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "updated_at": "2026-12-20T00:01:00+00:00",
        "progress": {
            "open_issues": 0,
            "acceptance": acceptance,
            "recovery": recovery,
            "problems": [
                {"type": "model_timeout", "retryable": True, "detail": "x" * 600},
                "ignored",
            ],
        },
    })

    assert view["acceptance"] == acceptance
    assert view["recovery"] == recovery
    assert view["problems"] == [{"type": "model_timeout", "retryable": True, "detail": "x" * 500}]
    assert view["progress"]["open_issues"] == 0


def test_job_view_prefers_live_work_progress_over_preview_snapshot():
    view = _job_view({
        "id": "running-job",
        "project": "site",
        "status": "running",
        "expected": None,
        "created_at": "2026-12-20T00:00:00+00:00",
        "updated_at": "2026-12-20T00:01:00+00:00",
        "progress": {
            "coverage": {"total": 81, "classified": 80},
            "open_issues": 3,
            "preview": {
                "available": True,
                "first_available_at": "2026-12-20T00:00:30+00:00",
                "first_version": "preview-1",
                "version": "preview-2",
                "index": {
                    "schema_version": "2.0",
                    "version": "preview-2",
                    "preview": True,
                    "coverage": {"total_units": 81, "classified_units": 81},
                    "open_issues": 25,
                },
            },
        },
    })

    assert view["progress"]["total_units"] == 81
    assert view["progress"]["classified_units"] == 80
    assert view["progress"]["open_issues"] == 3
    assert view["preview_version"] == "preview-2"
    assert view["preview_available"] is True


class FakeStorage:
    def __init__(self) -> None:
        self.inputs: dict[str, dict[str, bytes]] = {}
        self.rows: dict[str, list[dict]] = {}
        self.download_payloads: dict[str, bytes] = {}
        self.result_calls: list[tuple] = []
        self.download_calls: list[tuple] = []
        self.preview_payloads: dict[str, dict] = {}
        self.preview_download_payloads: dict[str, bytes] = {}
        self.preview_calls: list[tuple] = []
        self.preview_download_calls: list[tuple] = []

    def put_inputs(self, job_id: str, files: dict[str, bytes], *, contract) -> dict[str, str]:
        assert contract["schema_version"] == "2.0"
        self.inputs[job_id] = {name: bytes(data) for name, data in files.items()}
        return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}

    def put_input_files(self, job_id: str, files, *, contract) -> dict[str, str]:
        return self.put_inputs(
            job_id,
            {name: Path(path).read_bytes() for name, path in files.items()},
            contract=contract,
        )

    def delete_inputs(self, job_id: str) -> None:
        self.inputs.pop(job_id, None)

    def result(self, job_id: str, index: dict, page: int | None = None, page_size: int = 50) -> dict:
        self.result_calls.append((job_id, dict(index), page, page_size))
        rows = self.rows.get(job_id)
        if rows is None:
            raise FileNotFoundError(job_id)
        current_page = 1 if page is None else page
        start = (current_page - 1) * page_size
        return {
            "items": rows[start:start + page_size],
            "page": current_page,
            "page_size": page_size,
            "total": len(rows),
            "version": index.get("version"),
        }

    def download(self, job_id: str, index: dict) -> bytes:
        self.download_calls.append((job_id, dict(index)))
        if job_id not in self.download_payloads:
            raise FileNotFoundError(job_id)
        return self.download_payloads[job_id]

    def preview(
        self,
        job_id: str,
        index: dict,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict:
        self.preview_calls.append((job_id, dict(index), page, page_size))
        if job_id not in self.preview_payloads:
            raise FileNotFoundError(job_id)
        return self.preview_payloads[job_id]

    def download_preview(self, job_id: str, index: dict) -> bytes:
        self.preview_download_calls.append((job_id, dict(index)))
        if job_id not in self.preview_download_payloads:
            raise FileNotFoundError(job_id)
        return self.preview_download_payloads[job_id]


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[str] = []

    def __call__(self, job_id: str) -> None:
        self.jobs.append(job_id)


def _upload(client: TestClient, token: str = ALICE, *, source: tuple[str, bytes] = ("drawing.PDF", b"%PDF-1.7\nbody"),
            references: list[tuple[str, bytes]] | None = None, project: str = "site-a",
            expected: int | None = 3):
    files = [("source", (source[0], source[1], "application/octet-stream"))]
    for name, data in references or []:
        files.append(("references", (name, data, "application/octet-stream")))
    data = {"project": project}
    if expected is not None:
        data["expected"] = str(expected)
    return client.post(
        "/jobs",
        headers={"Authorization": f"Bearer {token}"},
        data=data,
        files=files,
    )


def test_service_settings_reads_shared_pv_environment(monkeypatch, tmp_path):
    env = {
        "PV_DATABASE_URL": f"sqlite:///{tmp_path / 'env.db'}",
        "PV_REDIS_URL": "redis://cache:6379/2",
        "PV_MONGODB_URI": "mongodb://mongo:27017",
        "PV_MINIO_ENDPOINT": "minio:9000",
        "PV_MINIO_ACCESS_KEY": "access-key",
        "PV_MINIO_SECRET_KEY": "minio-secret-from-env",
        "PV_MINIO_SECURE": "false",
        "PV_MINIO_BUCKET": "bucket-a",
        "PV_WORK_ROOT": str(tmp_path / "work"),
        "PV_API_TOKENS": '{"alice":"token-a","bob":"token-b"}',
        "PV_MAX_UPLOAD_BYTES": "4096",
        "PV_MAX_REFERENCES": "2",
        "PV_MAX_PAGE_SIZE": "75",
        "PV_VLM_MODEL": "configured-model",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    settings = ServiceSettings(_env_file=None)

    assert settings.database_url.endswith("env.db")
    assert settings.redis_url == "redis://cache:6379/2"
    assert settings.mongodb_database == "pv_topology"
    assert settings.minio_secret_key.get_secret_value() == "minio-secret-from-env"
    assert settings.api_tokens == {"alice": "token-a", "bob": "token-b"}
    assert settings.max_upload_bytes == 4096
    assert settings.max_references == 2
    assert settings.max_page_size == 75
    assert settings.vlm_model == "configured-model"
    assert module_app.state.services.settings is None


def test_repository_owner_attempt_and_publication_guards(tmp_path):
    repo = Repository(_settings(tmp_path))
    tables = set(inspect(repo.engine).get_table_names())
    assert {"users", "projects", "project_permissions", "jobs"} <= tables

    inputs = {"main.pdf": "a" * 64}
    repo.create("alice", "site-a", "job-1", inputs, 12)
    job = repo.get("job-1", owner="alice")
    assert job is not None
    assert job["id"] == "job-1"
    assert job["owner"] == "alice"
    assert job["project"] == "site-a"
    assert job["status"] == "queued"
    assert job["inputs"] == inputs
    assert job["expected"] == 12
    assert job["progress"] == {}
    assert job["index"] is None
    assert repo.get("job-1", owner="bob") is None
    assert repo.get("missing", owner="alice") is None

    with repo.engine.connect() as connection:
        assert connection.scalar(select(User.username).where(User.username == "alice")) == "alice"
        assert connection.scalar(select(Project.name).where(Project.owner == "alice")) == "site-a"
        assert connection.scalar(
            select(ProjectPermission.role).where(
                ProjectPermission.owner == "alice",
                ProjectPermission.project == "site-a",
                ProjectPermission.username == "alice",
            )
        ) == "owner"

    claimed = repo.claim("job-1", "attempt-1")
    assert claimed is not None
    assert claimed["status"] == "running"
    assert claimed["attempt"] == "attempt-1"
    assert repo.claim("job-1", "attempt-2")["attempt"] == "attempt-2"
    assert not repo.progress("job-1", "attempt-1", "validating", {"done": 1})
    assert repo.progress("job-1", "attempt-2", "validating", {"regions_done": 2})
    assert repo.get("job-1", owner="alice")["status"] == "validating"
    assert not repo.finish("job-1", "attempt-1", "completed", {}, index={"version": "v1"})
    assert not repo.finish("job-1", "attempt-2", "failed", {"error": "x"}, index={"version": "v1"})
    assert repo.finish(
        "job-1",
        "attempt-2",
        "completed_with_unresolved",
        {"problems": 1},
        index={"version": "v1", "filename": "topology.json"},
    )
    finished = repo.get("job-1", owner="alice")
    assert finished["status"] == "completed_with_unresolved"
    assert finished["progress"] == {"problems": 1}
    assert finished["index"] == {"version": "v1", "filename": "topology.json"}
    assert not repo.progress("job-1", "attempt-2", "running", {"late": True})
    assert not repo.finish("job-1", "attempt-2", "completed", {}, index={"version": "v2"})
    assert not repo.cancel("job-1", "alice")
    assert repo.claim("job-1", "attempt-3") is None
    assert finished["index"] == repo.get("job-1", owner="alice")["index"]

    repo.create("alice", "site-a", "job-2", inputs, None)
    assert not repo.cancel("job-2", "bob")
    assert repo.cancel("job-2", "alice")
    cancelled = repo.get("job-2", owner="alice")
    assert cancelled["status"] == "cancelled"
    assert cancelled["index"] is None
    assert cancelled["attempt"] is None
    assert repo.claim("job-2", "attempt-x") is None
    assert not repo.progress("job-2", "attempt-x", "running", {})
    assert not repo.finish("job-2", "attempt-x", "completed", {}, index={"version": "v1"})
    assert not repo.cancel("job-2", "alice")

    repo.create("alice", "site-a", "job-3", inputs, None)
    assert not repo.abort_enqueue("job-3", "bob")
    assert repo.abort_enqueue("job-3", "alice")
    failed = repo.get("job-3", owner="alice")
    assert failed["status"] == "failed"
    assert failed["progress"] == {"error": "enqueue_failed", "cleanup_pending": True}
    assert failed["index"] is None

    repo.create("alice", "site-a", "job-4", inputs, None)
    repo.claim("job-4", "attempt-4")
    assert not repo.abort_enqueue("job-4", "alice")
    assert repo.get("job-4", owner="alice")["status"] == "running"


def test_cancel_and_publish_race_has_one_winner_and_never_publishes_cancelled(tmp_path):
    settings = _settings(tmp_path)
    repo_a = Repository(settings)
    repo_b = Repository(settings)
    for position in range(10):
        job_id = f"race-{position}"
        repo_a.create("alice", "site-a", job_id, {"main.pdf": "hash"}, None)
        assert repo_a.claim(job_id, "attempt") is not None
        barrier = threading.Barrier(2)
        outcome: dict[str, bool] = {}
        errors: list[BaseException] = []

        def cancel() -> None:
            barrier.wait(timeout=5)
            try:
                outcome["cancel"] = repo_a.cancel(job_id, "alice")
            except BaseException as exc:
                errors.append(exc)

        def publish() -> None:
            barrier.wait(timeout=5)
            try:
                outcome["publish"] = repo_b.finish(
                    job_id,
                    "attempt",
                    "completed",
                    {"published": True},
                    index={"version": f"v-{position}"},
                )
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=cancel), threading.Thread(target=publish)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not errors
        assert not any(thread.is_alive() for thread in threads)
        assert outcome["cancel"] != outcome["publish"]

        final = repo_a.get(job_id, owner="alice")
        if outcome["cancel"]:
            assert final["status"] == "cancelled"
            assert final["index"] is None
        else:
            assert final["status"] == "completed"
            assert final["index"] == {"version": f"v-{position}"}


def test_api_upload_status_results_download_and_ownership(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queue = FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)

    with TestClient(app) as client:
        unauthorized = client.get("/jobs/missing")
        assert unauthorized.status_code == 401
        assert unauthorized.headers["www-authenticate"] == "Bearer"
        invalid = client.get("/jobs/missing", headers={"Authorization": "Bearer wrong"})
        assert invalid.status_code == 401
        assert ALICE not in invalid.text

        rejected = _upload(client, source=("drawing.txt", b"not a drawing"))
        assert rejected.status_code == 400
        empty = _upload(client, source=("drawing.pdf", b""))
        assert empty.status_code == 400
        assert queue.jobs == []

        source_bytes = b"%PDF-1.7\nservice-test"
        response = _upload(
            client,
            source=("drawing.PDF", source_bytes),
            references=[("../../table.dxf", b"0\nEOF\n"), ("notes.dwg", b"AC1015")],
            project="  station-143  ",
            expected=2,
        )
        assert response.status_code == 202
        created = response.json()
        job_id = created["job_id"]
        assert response.headers["location"] == f"/jobs/{job_id}"
        assert {"owner", "inputs", "index"}.isdisjoint(created)
        stored = repo.get(job_id, owner="alice")
        assert stored["owner"] == "alice"
        assert created["project"] == "station-143"
        assert created["status"] == "queued"
        assert created["expected"] == 2
        assert created["execution_status"] == "queued"
        assert created["version"] is None
        assert set(stored["inputs"]) == {"main.pdf", "ref1.dxf", "ref2.dwg"}
        assert storage.inputs[job_id] == {
            "main.pdf": source_bytes,
            "ref1.dxf": b"0\nEOF\n",
            "ref2.dwg": b"AC1015",
        }
        assert stored["inputs"] == {
            name: hashlib.sha256(data).hexdigest() for name, data in storage.inputs[job_id].items()
        }
        assert queue.jobs == [job_id]

        status_response = client.get(f"/jobs/{job_id}", headers=ALICE_HEADERS)
        assert status_response.status_code == 200
        assert status_response.json()["status"] == "queued"

        for request in (
            lambda: client.get(f"/jobs/{job_id}", headers=BOB_HEADERS),
            lambda: client.post(f"/jobs/{job_id}/cancel", headers=BOB_HEADERS),
            lambda: client.get(f"/jobs/{job_id}/results", headers=BOB_HEADERS),
            lambda: client.get(f"/jobs/{job_id}/download", headers=BOB_HEADERS),
        ):
            denied = request()
            assert denied.status_code == 404
        assert repo.get(job_id, owner="alice")["status"] == "queued"

        not_ready = client.get(f"/jobs/{job_id}/results", headers=ALICE_HEADERS)
        assert not_ready.status_code == 409
        no_download = client.get(f"/jobs/{job_id}/download", headers=ALICE_HEADERS)
        assert no_download.status_code == 409
        assert storage.result_calls == []
        assert storage.download_calls == []

        claimed = repo.claim(job_id, "attempt-1")
        assert claimed["status"] == "running"
        assert repo.progress(job_id, "attempt-1", "validating", {"classified_units": 5})
        running = client.get(f"/jobs/{job_id}", headers=ALICE_HEADERS).json()
        assert running["status"] == "validating"
        assert running["progress"]["classified_units"] == 5
        assert {"inputs", "index", "owner"}.isdisjoint(running)

        index = {
            "version": "v1",
            "filename": "topology.json",
            "content_type": "application/json",
            "pages": 2,
        }
        storage.rows[job_id] = [{"string_id": "S1"}, {"string_id": "S2"}]
        storage.download_payloads[job_id] = b'{"strings":2}'
        assert repo.finish(job_id, "attempt-1", "completed", {"classified_units": 5}, index=index)

        page = client.get(
            f"/jobs/{job_id}/results",
            params={"page": 2, "page_size": 1},
            headers=ALICE_HEADERS,
        )
        assert page.status_code == 200
        assert page.json() == {
            "items": [{"string_id": "S2"}],
            "page": 2,
            "page_size": 1,
            "total": 2,
            "version": "v1",
        }
        assert storage.result_calls == [(job_id, index, 2, 1)]

        download = client.get(f"/jobs/{job_id}/download", headers=ALICE_HEADERS)
        assert download.status_code == 200
        assert download.content == b'{"strings":2}'
        assert download.headers["content-type"].startswith("application/json")
        assert 'filename="topology.json"' in download.headers["content-disposition"]
        assert storage.download_calls == [(job_id, index)]

        result_count = len(storage.result_calls)
        download_count = len(storage.download_calls)
        assert client.get(f"/jobs/{job_id}/results", headers=BOB_HEADERS).status_code == 404
        assert client.get(f"/jobs/{job_id}/download", headers=BOB_HEADERS).status_code == 404
        assert len(storage.result_calls) == result_count
        assert len(storage.download_calls) == download_count

        terminal_cancel = client.post(f"/jobs/{job_id}/cancel", headers=ALICE_HEADERS)
        assert terminal_cancel.status_code == 409
        assert repo.get(job_id, owner="alice")["status"] == "completed"


def test_api_enforces_upload_reference_and_page_size_limits(tmp_path):
    settings = _settings(tmp_path, max_upload_bytes=8, max_references=1, max_page_size=2)
    repo = Repository(settings)
    storage = FakeStorage()
    queue = FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)

    with TestClient(app) as client:
        too_large = _upload(client, source=("drawing.pdf", b"%PDF-1.7-too-long"), expected=None)
        assert too_large.status_code == 413
        assert "exceeds the 8-byte limit" in too_large.json()["detail"]

        too_many = _upload(
            client,
            source=("drawing.pdf", b"%PDF-1"),
            references=[("a.dxf", b"1"), ("b.dxf", b"2")],
            expected=None,
        )
        assert too_many.status_code == 413
        assert "maximum is 1" in too_many.json()["detail"]
        assert storage.inputs == {}
        assert queue.jobs == []

        created = _upload(
            client,
            source=("drawing.pdf", b"%PDF-1.7"),
            references=[("table.dxf", b"1")],
            expected=None,
        )
        assert created.status_code == 202
        job_id = created.json()["job_id"]
        assert queue.jobs == [job_id]

        limited = client.get(
            f"/jobs/{job_id}/results",
            params={"page_size": 3},
            headers=ALICE_HEADERS,
        )
        assert limited.status_code == 422
        assert "between 1 and 2" in limited.json()["detail"]
        assert storage.result_calls == []

        accepted = client.get(
            f"/jobs/{job_id}/results",
            params={"page_size": 2},
            headers=ALICE_HEADERS,
        )
        assert accepted.status_code == 409


def test_api_cleans_up_inputs_when_repository_create_fails(tmp_path):
    settings = _settings(tmp_path)
    storage = FakeStorage()
    queue = FakeQueue()
    repo = Repository(settings)

    def failing_create(*args, **kwargs):
        raise RuntimeError("database unavailable")

    repo.create = failing_create
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = _upload(client)

    assert response.status_code == 500
    assert storage.inputs == {}
    assert queue.jobs == []


def test_api_cancel_blocks_worker_publish_and_enqueue_failure_is_reported(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queue = FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)

    with TestClient(app) as client:
        job_id = _upload(client).json()["job_id"]
        assert repo.claim(job_id, "attempt-cancel") is not None
        cancelled = client.post(f"/jobs/{job_id}/cancel", headers=ALICE_HEADERS)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["version"] is None
        assert job_id in storage.inputs
        assert repo.get(job_id, owner="alice")["progress"]["cleanup_pending"] is True
        assert not repo.progress(job_id, "attempt-cancel", "validating", {"late": True})
        assert not repo.finish(job_id, "attempt-cancel", "completed", {}, index={"version": "v1"})
        assert client.get(f"/jobs/{job_id}/results", headers=ALICE_HEADERS).status_code == 409
        assert client.get(f"/jobs/{job_id}/download", headers=ALICE_HEADERS).status_code == 409
        again = client.post(f"/jobs/{job_id}/cancel", headers=ALICE_HEADERS)
        assert again.status_code == 200
        assert again.json()["status"] == "cancelled"

        queued_id = _upload(client).json()["job_id"]
        queued_cancel = client.post(f"/jobs/{queued_id}/cancel", headers=ALICE_HEADERS)
        assert queued_cancel.status_code == 200
        assert queued_id not in storage.inputs
        assert repo.get(queued_id, owner="alice")["progress"]["cleanup_pending"] is True
        assert repo.claim(queued_id, "attempt-late") is None

        def failing_enqueue(failed_job_id: str) -> None:
            raise RuntimeError(f"redis://user:broker-secret@cache/{failed_job_id}")

        failing_app = create_app(settings, repository=repo, storage=storage, enqueue=failing_enqueue)
        with TestClient(failing_app) as failing_client:
            failed_response = _upload(failing_client)
            assert failed_response.status_code == 503
            detail = failed_response.json()["detail"]
            failed_id = detail["job_id"]
            assert "broker-secret" not in failed_response.text
            failed_job = repo.get(failed_id, owner="alice")
            assert failed_job is not None
            assert failed_job["status"] == "failed"
            assert failed_job["progress"] == {"error": "enqueue_failed", "cleanup_pending": True}
            assert failed_job["index"] is None
            assert failed_id not in storage.inputs


def test_enqueue_ack_loss_after_worker_claims_preserves_active_inputs(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()

    def racing_enqueue(job_id: str) -> None:
        assert repo.claim(job_id, "attempt-delivered") is not None
        raise RuntimeError("broker ack lost after delivery")

    app = create_app(settings, repository=repo, storage=storage, enqueue=racing_enqueue)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = _upload(client)

    assert response.status_code == 503
    job_id = response.json()["detail"]["job_id"]
    job = repo.get(job_id, owner="alice")
    assert job["status"] == "running"
    assert job["attempt"] == "attempt-delivered"
    assert not job["progress"].get("cleanup_pending")
    assert job_id in storage.inputs


def test_api_preview_status_paging_download_and_invalidation(tmp_path):
    settings = _settings(tmp_path, max_page_size=2)
    repo = Repository(settings)
    storage = FakeStorage()
    app = create_app(settings, repository=repo, storage=storage, enqueue=FakeQueue())

    with TestClient(app) as client:
        created_response = _upload(client)
        assert created_response.status_code == 202
        created = created_response.json()
        job_id = created["job_id"]
        assert created["preview_available"] is False
        assert created["preview_first_available_at"] is None
        assert created["preview_first_version"] is None
        assert created["preview_version"] is None

        assert repo.claim(job_id, "attempt-preview") is not None
        first_available_at = "2026-01-01T00:00:00+00:00"
        preview_index = {
            "schema_version": "2.0",
            "job_id": job_id,
            "task_id": "a" * 32,
            "version": "workspace-v1",
            "sha256": "b" * 64,
            "object_key": f"jobs/{job_id}/previews/workspace-v1/manifest.json",
            "content_type": "application/json",
            "filename": f"{job_id}-preview.json",
            "preview": True,
        }
        assert repo.progress(
            job_id,
            "attempt-preview",
            "running",
            {
                "preview": {
                    "available": True,
                    "first_available_at": first_available_at,
                    "first_version": "workspace-v1",
                    "available_at": first_available_at,
                    "attempt": "attempt-preview",
                    "task_id": "a" * 32,
                    "version": "workspace-v1",
                    "index": preview_index,
                }
            },
        )

        running = client.get(f"/jobs/{job_id}", headers=ALICE_HEADERS).json()
        assert running["status"] == "running"
        assert running["preview_available"] is True
        assert running["preview_first_available_at"] == first_available_at
        assert running["preview_first_version"] == "workspace-v1"
        assert running["preview_version"] == "workspace-v1"
        for suffix, params in (("results", {"page_size": 2}), ("download", None)):
            blocked = client.get(
                f"/jobs/{job_id}/{suffix}", params=params, headers=ALICE_HEADERS
            )
            assert blocked.status_code == 409
            assert blocked.json()["detail"] == {
                "message": "Result is not published",
                "status": "running",
            }

        storage.preview_payloads[job_id] = {
            "schema_version": "2.0",
            "job_id": job_id,
            "version": "workspace-v1",
            "preview": True,
            "items": [{"string_id": "S1"}],
        }
        full = client.get(f"/jobs/{job_id}/preview", headers=ALICE_HEADERS)
        assert full.status_code == 200
        assert full.json()["preview"] is True
        assert storage.preview_calls[-1] == (job_id, preview_index, None, None)

        paged = client.get(
            f"/jobs/{job_id}/preview",
            params={"page": 1, "page_size": 1},
            headers=ALICE_HEADERS,
        )
        assert paged.status_code == 200
        assert storage.preview_calls[-1] == (job_id, preview_index, 1, 1)

        too_large = client.get(
            f"/jobs/{job_id}/preview",
            params={"page_size": 3},
            headers=ALICE_HEADERS,
        )
        assert too_large.status_code == 422
        assert "between 1 and 2" in too_large.json()["detail"]
        assert len(storage.preview_calls) == 2

        storage.preview_download_payloads[job_id] = b'{"preview":true}'
        download = client.get(f"/jobs/{job_id}/preview/download", headers=ALICE_HEADERS)
        assert download.status_code == 200
        assert download.content == b'{"preview":true}'
        assert download.headers["content-type"].startswith("application/json")
        assert f'filename="{job_id}-preview.json"' in download.headers["content-disposition"]
        assert storage.preview_download_calls[-1] == (job_id, preview_index)

        preview_call_count = len(storage.preview_calls)
        download_call_count = len(storage.preview_download_calls)
        for suffix in ("preview", "preview/download"):
            denied = client.get(f"/jobs/{job_id}/{suffix}", headers=BOB_HEADERS)
            assert denied.status_code == 404
        assert len(storage.preview_calls) == preview_call_count
        assert len(storage.preview_download_calls) == download_call_count

        assert repo.progress(
            job_id,
            "attempt-preview",
            "running",
            {
                "preview": {
                    "available": False,
                    "first_available_at": first_available_at,
                    "first_version": "workspace-v1",
                    "invalidated_at": "2026-01-01T00:01:00+00:00",
                    "attempt": "attempt-preview",
                }
            },
        )
        invalidated = client.get(f"/jobs/{job_id}", headers=ALICE_HEADERS).json()
        assert invalidated["preview_available"] is False
        assert invalidated["preview_first_available_at"] == first_available_at
        assert invalidated["preview_first_version"] == "workspace-v1"
        assert invalidated["preview_version"] is None
        for suffix in ("preview", "preview/download"):
            unavailable = client.get(f"/jobs/{job_id}/{suffix}", headers=ALICE_HEADERS)
            assert unavailable.status_code == 409
            assert unavailable.json()["detail"] == {
                "message": "Preview is not available",
                "status": "running",
            }
        assert len(storage.preview_calls) == preview_call_count
        assert len(storage.preview_download_calls) == download_call_count

        preview_index_v2 = {
            **preview_index,
            "version": "workspace-v2",
            "object_key": f"jobs/{job_id}/previews/workspace-v2/manifest.json",
        }
        assert repo.progress(
            job_id,
            "attempt-preview",
            "running",
            {
                "preview": {
                    "available": True,
                    "first_available_at": first_available_at,
                    "first_version": "workspace-v1",
                    "available_at": "2026-01-01T00:02:00+00:00",
                    "attempt": "attempt-preview",
                    "version": "workspace-v2",
                    "index": preview_index_v2,
                }
            },
        )
        current = client.get(f"/jobs/{job_id}", headers=ALICE_HEADERS).json()
        assert current["preview_version"] == "workspace-v2"
        assert current["preview_first_version"] == "workspace-v1"
        assert current["preview_first_available_at"] == first_available_at
        storage.preview_payloads[job_id] = {
            "schema_version": "2.0",
            "job_id": job_id,
            "version": "workspace-v2",
            "preview": True,
            "items": [{"string_id": "S2"}],
        }
        latest = client.get(f"/jobs/{job_id}/preview", headers=ALICE_HEADERS)
        assert latest.status_code == 200
        assert latest.json()["version"] == "workspace-v2"
        assert storage.preview_calls[-1] == (job_id, preview_index_v2, None, None)
        assert client.get(f"/jobs/{job_id}/preview", headers=BOB_HEADERS).status_code == 404


def test_api_preview_maps_storage_errors(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    app = create_app(settings, repository=repo, storage=storage, enqueue=FakeQueue())

    with TestClient(app, raise_server_exceptions=False) as client:
        job_id = _upload(client).json()["job_id"]
        assert repo.claim(job_id, "attempt-preview") is not None
        index = {
            "schema_version": "2.0",
            "job_id": job_id,
            "version": "workspace-v1",
            "sha256": "b" * 64,
        }
        assert repo.progress(
            job_id,
            "attempt-preview",
            "running",
            {"preview": {"available": True, "first_available_at": "2026-01-01T00:00:00+00:00", "index": index}},
        )

        for error, expected_status in (
            (FileNotFoundError("missing"), 502),
            (ValueError("bad page"), 400),
            (RuntimeError("storage down"), 502),
        ):
            def fail_preview(*args, _error=error, **kwargs):
                raise _error

            storage.preview = fail_preview
            response = client.get(f"/jobs/{job_id}/preview", headers=ALICE_HEADERS)
            assert response.status_code == expected_status

        def fail_download(*args, **kwargs):
            raise RuntimeError("storage down")

        storage.download_preview = fail_download
        response = client.get(f"/jobs/{job_id}/preview/download", headers=ALICE_HEADERS)
        assert response.status_code == 502


@pytest.mark.skipif(not os.environ.get("PV_TEST_MYSQL_URL"), reason="real MySQL URL not configured")
def test_real_mysql_concurrent_initialization_and_claim(tmp_path):
    pytest.importorskip("pymysql")
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import OperationalError

    base_url = make_url(os.environ["PV_TEST_MYSQL_URL"])
    database_name = f"pv_service_test_{os.urandom(8).hex()}"
    admin_engine = create_engine(base_url.set(database=None), pool_pre_ping=True)
    repositories: list[Repository] = []
    created_database = False
    try:
        try:
            with admin_engine.begin() as connection:
                connection.execute(text(f"CREATE DATABASE `{database_name}` CHARACTER SET utf8mb4"))
            created_database = True
        except OperationalError as exc:
            code = exc.orig.args[0] if getattr(exc, "orig", None) and exc.orig.args else None
            if code in {1044, 1227}:
                pytest.skip("MySQL user cannot create a temporary database")
            raise

        mysql_settings = _settings(tmp_path).model_copy(
            update={"database_url": base_url.set(database=database_name).render_as_string(hide_password=False)}
        )
        workers = 8
        barrier = threading.Barrier(workers)

        def initialize(_position: int) -> Repository:
            barrier.wait(timeout=10)
            return Repository(mysql_settings)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            repositories = list(pool.map(initialize, range(workers)))

        repository = repositories[0]
        tables = set(inspect(repository.engine).get_table_names())
        assert {"users", "projects", "project_permissions", "jobs"} <= tables

        repository.create("alice", "site-mysql", "mysql-job", {"main.pdf": "a" * 64}, 2)
        first = repository.claim("mysql-job", "attempt-old")
        assert first is not None and first["status"] == "running"
        second = repository.claim("mysql-job", "attempt-new")
        assert second is not None and second["attempt"] == "attempt-new"
        assert not repository.progress("mysql-job", "attempt-old", "validating", {"stale": True})
        assert repository.progress("mysql-job", "attempt-new", "validating", {"pages": 1})
        assert not repository.finish("mysql-job", "attempt-old", "completed", {}, index={"version": "v-old"})
        assert repository.finish("mysql-job", "attempt-new", "completed", {"pages": 1}, index={"version": "v-new"})
        assert repository.claim("mysql-job", "attempt-late") is None
    finally:
        for repository in repositories:
            repository.engine.dispose()
        if created_database:
            with admin_engine.begin() as connection:
                connection.execute(text(f"DROP DATABASE IF EXISTS `{database_name}`"))
        admin_engine.dispose()


def test_station_job_upload_persists_multiple_booklet_contract(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queue = FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)
    manifest = json.dumps({
        "booklets": [
            {"booklet_id": "dc", "source": "dc.pdf", "references": []},
            {"booklet_id": "ac", "source": "ac.dxf", "references": ["ac-table.pdf"]},
        ],
    }).encode()
    files = [
        ("manifest", ("station.json", manifest, "application/json")),
        ("drawings", ("dc.pdf", b"dc", "application/pdf")),
        ("drawings", ("ac.dxf", b"ac", "image/vnd.dxf")),
        ("drawings", ("ac-table.pdf", b"table", "application/pdf")),
    ]

    with TestClient(app) as client:
        response = client.post(
            "/station-jobs",
            headers=ALICE_HEADERS,
            data={"project": "station-a", "expected": "12"},
            files=files,
        )

    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert queue.jobs == [job_id]
    assert set(storage.inputs[job_id]) == {"dc.pdf", "ac.dxf", "ac-table.pdf"}
    stored = repo.get(job_id, owner="alice")
    assert stored is not None
    assert set(stored["inputs"]) == set(storage.inputs[job_id])
