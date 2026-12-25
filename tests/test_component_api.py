"""HTTP access to versioned image and defect links for station components."""

from pathlib import Path

import pytest
from pydantic import SecretStr

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from pv_service.api import create_app
from pv_service.components import ComponentRegistry
from pv_service.database import Repository
from pv_service.settings import ServiceSettings
from test_component_bindings import _snapshot


def _settings(tmp_path: Path) -> ServiceSettings:
    return ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'components.db'}",
        redis_url="redis://localhost:6379/0",
        mongodb_uri="mongodb://localhost:27017",
        minio_endpoint="localhost:9000",
        minio_access_key="test-access",
        minio_secret_key=SecretStr("test-secret"),
        minio_secure=False,
        minio_bucket="pv-results",
        work_root=tmp_path / "work",
        api_tokens={"alice": "alice-token", "bob": "bob-token"},
    )


ALICE = {"Authorization": "Bearer alice-token"}
BOB = {"Authorization": "Bearer bob-token"}


def test_component_link_endpoint_is_versioned_scoped_and_immutable(tmp_path):
    settings = _settings(tmp_path)
    repository = Repository(settings)
    registry = ComponentRegistry(repository.engine)
    component_id = registry.bind(
        "alice", "plant-1", "drawing-v1",
        _snapshot("a" * 64, [("M1", [[0.0, 0.0], [4.0, 0.0], [4.0, 2.0], [0.0, 2.0]])]),
    )["M1"]
    app = create_app(settings, repository=repository)
    url = f"/plants/plant-1/components/{component_id}/links"
    payload = {
        "kind": "image", "version": "ortho-v1", "reference_id": "P5",
        "evidence": {"registration": "verified-control-points", "overlap": 0.99},
    }

    with TestClient(app) as client:
        created = client.post(url, headers=ALICE, json=payload)
        assert created.status_code == 201, created.text
        binding = created.json()
        assert (binding["component_id"], binding["kind"], binding["version"], binding["reference_id"]) == (
            component_id, "image", "ortho-v1", "P5",
        )
        assert client.post(url, headers=ALICE, json=payload).json() == binding

        defect = client.post(
            url, headers=ALICE,
            json={"kind": "defect", "version": "inspection-1", "reference_id": "D9",
                  "evidence": {"image_version": "ortho-v1", "image_component_id": "P5"}},
        )
        assert defect.status_code == 201, defect.text
        assert client.post(
            url, headers=ALICE,
            json={**payload, "evidence": {"registration": "different"}},
        ).status_code == 409
        assert client.post("/plants/plant-1/components/missing/links", headers=ALICE, json=payload).status_code == 404
        assert client.post(
            f"/plants/plant-2/components/{component_id}/links", headers=ALICE, json=payload,
        ).status_code == 404
        assert client.post(url, headers=BOB, json=payload).status_code == 404
        assert client.post(url, headers=ALICE, json={**payload, "kind": "video"}).status_code == 422
        assert client.post(url, headers=ALICE, json={**payload, "extra": True}).status_code == 422

        record = client.get(f"/plants/plant-1/components/{component_id}", headers=ALICE)
        assert record.status_code == 200
        history = record.json()["history"]
        assert any(row["kind"] == "image" and row["version"] == "ortho-v1" for row in history)
        assert any(row["kind"] == "defect" and row["reference_id"] == "D9" for row in history)
