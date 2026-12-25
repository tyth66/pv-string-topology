"""Idempotency-Key handling for ordinary drawing and station uploads."""

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")
pytest.importorskip("httpx")
pytest.importorskip("multipart")

from fastapi.testclient import TestClient

from pv_service.api import create_app
from pv_service.database import Repository
from test_service_api import ALICE_HEADERS, BOB_HEADERS, FakeQueue, FakeStorage, _settings


def test_job_upload_idempotency_replays_and_rejects_a_different_request(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queue = FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)
    headers = {**ALICE_HEADERS, "Idempotency-Key": "upload-1"}
    data = {"project": "site-a", "expected": "2"}
    source = ("drawing.pdf", b"%PDF-1.7\nidempotent", "application/pdf")

    with TestClient(app) as client:
        first = client.post("/jobs", headers=headers, data=data, files=[("source", source)])
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
        assert first.headers["location"] == f"/jobs/{job_id}"
        assert queue.jobs == [job_id]
        assert set(storage.inputs) == {job_id}

        replay = client.post("/jobs", headers=headers, data=data, files=[("source", source)])
        assert replay.status_code == 202
        assert replay.json()["job_id"] == job_id
        assert replay.headers["idempotency-replayed"] == "true"
        assert queue.jobs == [job_id]
        assert set(storage.inputs) == {job_id}

        changed = client.post(
            "/jobs", headers=headers, data=data,
            files=[("source", ("drawing.pdf", b"%PDF-1.7\nchanged", "application/pdf"))],
        )
        assert changed.status_code == 409
        assert queue.jobs == [job_id]
        assert set(storage.inputs) == {job_id}

        other_owner = client.post(
            "/jobs", headers={**BOB_HEADERS, "Idempotency-Key": "upload-1"},
            data=data, files=[("source", source)],
        )
        assert other_owner.status_code == 202
        assert other_owner.json()["job_id"] != job_id
        assert "idempotency-replayed" not in other_owner.headers

        without_key = [client.post("/jobs", headers=ALICE_HEADERS, data=data, files=[("source", source)])
                       for _ in range(2)]
        assert without_key[0].status_code == without_key[1].status_code == 202
        assert without_key[0].json()["job_id"] != without_key[1].json()["job_id"]
        assert len(queue.jobs) == 4
        assert len(storage.inputs) == 4


def test_station_job_upload_idempotency_replays_without_duplicate_inputs(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queue = FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)
    manifest = json.dumps({"booklets": [
        {"booklet_id": "main", "source": "drawing.pdf", "references": []},
    ]}).encode()
    files = [
        ("manifest", ("station.json", manifest, "application/json")),
        ("drawings", ("drawing.pdf", b"%PDF-1.7\nstation", "application/pdf")),
    ]
    headers = {**ALICE_HEADERS, "Idempotency-Key": "station-1"}
    data = {"project": "site-a", "expected": "1"}

    with TestClient(app) as client:
        first = client.post("/station-jobs", headers=headers, data=data, files=files)
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
        replay = client.post("/station-jobs", headers=headers, data=data, files=files)
        assert replay.status_code == 202
        assert replay.json()["job_id"] == job_id
        assert replay.headers["idempotency-replayed"] == "true"
        assert queue.jobs == [job_id]
        assert set(storage.inputs) == {job_id}
