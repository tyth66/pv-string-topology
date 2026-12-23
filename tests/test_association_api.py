"""Association service workflow: uploads, published drawings, rematch and reads."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")
pytest.importorskip("httpx")
pytest.importorskip("multipart")
pytest.importorskip("celery")
pytest.importorskip("redis")

from fastapi.testclient import TestClient

from pv_service import worker
from pv_service.api import create_app
from pv_service.database import Repository
from pv_service.settings import ServiceSettings


ALICE = "alice-token"
BOB = "bob-token"
ALICE_HEADERS = {"Authorization": f"Bearer {ALICE}"}
BOB_HEADERS = {"Authorization": f"Bearer {BOB}"}


def _settings(tmp_path: Path) -> ServiceSettings:
    return ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'association.db'}",
        redis_url="redis://localhost:6379/0",
        mongodb_uri="mongodb://localhost:27017",
        minio_endpoint="localhost:9000",
        minio_access_key="test-access",
        minio_secret_key=SecretStr("test-secret"),
        minio_secure=False,
        minio_bucket="pv-results",
        work_root=tmp_path / "work",
        api_tokens={"alice": ALICE, "bob": BOB},
    )


class FakeStorage:
    def __init__(self) -> None:
        self.inputs: dict[str, dict[str, bytes]] = {}
        self.snapshots: dict[str, Any] = {}
        self.originals: dict[str, dict[str, bytes]] = {}
        self.deleted: list[str] = []

    def put_input_files(self, job_id: str, files, *, contract) -> dict[str, str]:
        assert contract["schema_version"] == "2.0"
        stored = {name: Path(path).read_bytes() for name, path in files.items()}
        self.inputs[job_id] = stored
        return {name: hashlib.sha256(data).hexdigest() for name, data in stored.items()}

    def delete_inputs(self, job_id: str) -> None:
        self.deleted.append(job_id)
        self.inputs.pop(job_id, None)

    def cleanup_pending_inputs(self, limit: int = 50) -> dict[str, Any]:
        return {"scanned": 0, "cleaned": [], "failed": []}

    def published_snapshot(self, job_id: str, index: dict[str, Any]) -> Any:
        assert index["job_id"] == job_id
        if job_id not in self.snapshots:
            raise FileNotFoundError(job_id)
        return self.snapshots[job_id]

    def original_inputs(self, job_id: str) -> dict[str, bytes]:
        return dict(self.originals[job_id])

    def close(self) -> None:
        return None


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def set(self, name, value, nx=False, px=None, ex=None):
        if nx and name in self.values:
            return None
        self.values[name] = value
        return True

    def eval(self, script, numkeys, key, *args):
        assert numkeys == 1
        if "pexpire" in script:
            return int(self.values.get(key) == args[0])
        if "del" in script:
            if self.values.get(key) != args[0]:
                return 0
            self.values.pop(key, None)
            return 1
        raise AssertionError("Unexpected Redis script")

    def close(self) -> None:
        return None


def _published_drawing(
    repo: Repository,
    storage: FakeStorage,
    *,
    drawing_id: str = "drawing-1",
    owner: str = "alice",
    plant_id: str = "plant-1",
) -> dict[str, Any]:
    repo.create(owner, "site-a", drawing_id, {"main.pdf": "a" * 64}, None, plant_id=plant_id)
    assert repo.claim(drawing_id, "drawing-attempt") is not None
    index = {
        "schema_version": "2.0",
        "job_id": drawing_id,
        "version": "drawing-v1",
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish(drawing_id, "drawing-attempt", "completed", {"version": "drawing-v1"}, index=index)
    storage.snapshots[drawing_id] = SimpleNamespace(plant_id=plant_id, drawing_id=drawing_id)
    storage.originals[drawing_id] = {"main.pdf": b"%PDF-1.7 original"}
    return index


def _install_contract_fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {
        "associate": [],
        "bind": [],
        "get": [],
        "read_devices": [],
        "validate": [],
    }
    association_module = types.ModuleType("pv_topology.contracts.association")
    device_module = types.ModuleType("pv_topology.contracts.device_snapshot")
    components_module = types.ModuleType("pv_service.components")

    def associate(snapshot, devices, *, drawing_version, component_ids=None, observations=None):
        if calls.get("fail_associate"):
            calls["fail_associate"] = False
            raise RuntimeError("transient association failure")
        calls["associate"].append({
            "observations": deepcopy(observations),
            "drawing_version": drawing_version,
            "component_ids": deepcopy(component_ids),
        })
        review = observations is not None
        return {
            "mapping_id": "mapping-2" if review else "mapping-1",
            "status": "completed_with_unresolved" if review else "completed",
            "plant_id": snapshot.plant_id,
            "drawing_version": drawing_version,
            "device_version": "device-v1",
            "inverters": {"inv-drawing": {"id": "inv-device"}},
            "strings": {"string-1": {"status": "confirmed", "device_string_id": "dev-string-1"}},
            "component_ids": dict(component_ids or {}),
            "summary": {"confirmed": 1},
            "issues": [{"kind": "reviewed"}] if review else [],
        }

    def validate_mapping(mapping, snapshot, devices):
        calls["validate"].append(mapping["mapping_id"])

    def project(mapping, snapshot, devices):
        return {
            "inverters": deepcopy(mapping["inverters"]),
            "strings": deepcopy(mapping["strings"]),
            "summary": deepcopy(mapping["summary"]),
        }

    def lookup_module(mapping, snapshot, module_uid):
        if module_uid not in mapping["component_ids"]:
            raise KeyError(module_uid)
        return {
            "module_uid": module_uid,
            "component_id": mapping["component_ids"][module_uid],
            "device_string_id": "dev-string-1",
        }

    association_module.associate = associate
    association_module.project = project
    association_module.lookup_module = lookup_module
    association_module.validate_mapping = validate_mapping

    def read_devices(payload, plant_id):
        calls["read_devices"].append((deepcopy(payload), plant_id))
        return SimpleNamespace(plant_id=plant_id, payload=deepcopy(payload))

    device_module.read_devices = read_devices

    class ComponentRegistry:
        def __init__(self, engine):
            self.engine = engine

        def bind(self, owner, plant_id, drawing_version, snapshot):
            calls["bind"].append((owner, plant_id, drawing_version, snapshot.drawing_id))
            return {"mod-1": "comp-1"}

        def get(self, owner, plant_id, component_id):
            calls["get"].append((owner, plant_id, component_id))
            if component_id != "comp-1":
                return None
            return {"component_id": component_id, "refs": [{"kind": "drawing", "module_uid": "mod-1"}]}

    components_module.ComponentRegistry = ComponentRegistry

    contracts = importlib.import_module("pv_topology.contracts")
    services = importlib.import_module("pv_service")
    monkeypatch.setitem(sys.modules, association_module.__name__, association_module)
    monkeypatch.setitem(sys.modules, device_module.__name__, device_module)
    monkeypatch.setitem(sys.modules, components_module.__name__, components_module)
    monkeypatch.setattr(contracts, "association", association_module, raising=False)
    monkeypatch.setattr(contracts, "device_snapshot", device_module, raising=False)
    monkeypatch.setattr(services, "components", components_module, raising=False)
    return calls


def _worker_dependencies(
    settings: ServiceSettings,
    repo: Repository,
    storage: FakeStorage,
    *,
    fetcher=None,
    investigator=None,
) -> worker.WorkerDependencies:
    return worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _settings: repo,
        storage_factory=lambda _settings: storage,
        runtime=lambda *args, **kwargs: pytest.fail("Association jobs must not run booklet extraction"),
        redis_factory=lambda _url: FakeRedis(),
        association_fetcher=fetcher,
        association_investigator=investigator,
    )


def test_association_published_drawing_worker_persists_mapping_and_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    calls = _install_contract_fakes(monkeypatch)
    _published_drawing(repo, storage)
    queued: list[str] = []
    fetched: list[tuple[str, str]] = []

    def fixture_devices(owner: str, plant_id: str) -> dict[str, Any]:
        fetched.append((owner, plant_id))
        return {"plant_id": plant_id, "inverters": [{"id": "inv-device"}]}

    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    with TestClient(app) as client:
        response = client.post(
            "/plants/plant-1/associations",
            headers=ALICE_HEADERS,
            data={"drawing_job_id": "drawing-1"},
        )
        assert response.status_code == 202
        created = response.json()
        run_id = created["run_id"]
        assert created["status"] == "waiting_inputs"
        assert created["drawing_job_id"] == "drawing-1"
        assert queued == [run_id]
        assert "devices" not in repo.get(run_id, owner="alice")["inputs"]

        denied = client.post(
            "/plants/plant-1/associations",
            headers=BOB_HEADERS,
            data={"drawing_job_id": "drawing-1"},
        )
        assert denied.status_code == 404

        result = worker.execute_job(
            run_id,
            dependencies=_worker_dependencies(settings, repo, storage, fetcher=fixture_devices),
        )
        assert result["status"] == "completed"
        assert result["mapping_id"] == "mapping-1"
        assert fetched == [("alice", "plant-1")]
        assert calls["bind"][0][:3] == ("alice", "plant-1", "drawing-v1")
        assert calls["validate"] == ["mapping-1"]
        assert repo.get_mapping("mapping-1", owner="bob") is None

        run = client.get(f"/associations/{run_id}", headers=ALICE_HEADERS)
        assert run.status_code == 200
        assert run.json()["mapping_id"] == "mapping-1"
        assert run.json()["device_version"] == "device-v1"
        assert client.get(f"/associations/{run_id}", headers=BOB_HEADERS).status_code == 404

        mapping = client.get("/mappings/mapping-1", headers=ALICE_HEADERS)
        assert mapping.status_code == 200
        assert mapping.json()["inverters"]["inv-drawing"]["id"] == "inv-device"
        assert client.get("/mappings/mapping-1", headers=BOB_HEADERS).status_code == 404

        devices = client.get("/mappings/mapping-1/devices", headers=ALICE_HEADERS)
        assert devices.status_code == 200
        assert "inverters" in devices.json()
        filtered = client.get(
            "/mappings/mapping-1/devices", params={"inverter_id": "inv-drawing"}, headers=ALICE_HEADERS
        )
        assert filtered.status_code == 200
        assert list(filtered.json()["inverters"]) == ["inv-drawing"]

        module = client.get("/mappings/mapping-1/modules/mod-1", headers=ALICE_HEADERS)
        assert module.status_code == 200
        assert module.json()["component_id"] == "comp-1"
        assert client.get("/mappings/mapping-1/modules/missing", headers=ALICE_HEADERS).status_code == 404

        component = client.get("/plants/plant-1/components/comp-1", headers=ALICE_HEADERS)
        assert component.status_code == 200
        assert component.json()["component_id"] == "comp-1"
        component_with_mapping = client.get(
            "/plants/plant-1/components/comp-1", params={"mapping_id": "mapping-1"}, headers=ALICE_HEADERS
        )
        assert component_with_mapping.status_code == 200
        assert component_with_mapping.json()["electrical"][0]["module_uid"] == "mod-1"


def test_association_upload_creates_station_job_and_ignores_client_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queued: list[str] = []
    _install_contract_fakes(monkeypatch)
    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)

    with TestClient(app) as client:
        headers = {**ALICE_HEADERS, "Idempotency-Key": "upload-key"}
        response = client.post(
            "/plants/plant-1/associations",
            headers=headers,
            data={"project": "site-a", "devices": json.dumps({"inverters": ["client-supplied"]})},
            files=[("drawings", ("plan.pdf", b"%PDF-1.7 association", "application/pdf"))],
        )
        replayed = client.post(
            "/plants/plant-1/associations",
            headers=headers,
            data={"project": "site-a", "devices": json.dumps({"inverters": ["client-supplied"]})},
            files=[("drawings", ("plan.pdf", b"%PDF-1.7 association", "application/pdf"))],
        )
        conflict = client.post(
            "/plants/plant-1/associations",
            headers=headers,
            data={"project": "site-a"},
            files=[("drawings", ("plan.pdf", b"%PDF-1.7 changed", "application/pdf"))],
        )
    assert response.status_code == 202
    assert replayed.status_code == 202
    assert replayed.json()["run_id"] == response.json()["run_id"]
    assert replayed.headers["idempotency-replayed"] == "true"
    assert conflict.status_code == 409
    run_id = response.json()["run_id"]
    assert len(queued) == 2
    drawing_job_id = queued[0]
    assert queued[1] == run_id
    drawing_job = repo.get(drawing_job_id, owner="alice")
    assert drawing_job is not None
    assert "station_job" in storage.inputs[drawing_job_id] or "source.pdf" in storage.inputs[drawing_job_id]
    association_job = repo.get(run_id, owner="alice")
    assert association_job is not None
    assert association_job["inputs"]["kind"] == "association"
    assert association_job["inputs"]["drawing_job_id"] == drawing_job_id
    assert "devices" not in json.dumps(association_job["inputs"])
    assert len(storage.inputs) == 1


def test_association_waits_for_drawing_and_investigation_hook_reruns_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    calls = _install_contract_fakes(monkeypatch)
    queued: list[str] = []
    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)

    with TestClient(app) as client:
        response = client.post(
            "/plants/plant-1/associations",
            headers=ALICE_HEADERS,
            files=[("drawings", ("plan.pdf", b"%PDF-1.7 association", "application/pdf"))],
        )
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    drawing_job_id = queued[0]
    provider = lambda owner, plant_id: {"plant_id": plant_id, "owner": owner}

    waiting = worker.execute_job(
        run_id,
        dependencies=_worker_dependencies(settings, repo, storage, fetcher=provider),
    )
    assert waiting["status"] == "waiting_inputs"
    assert repo.get(run_id, owner="alice")["status"] == "waiting_inputs"

    assert repo.claim(drawing_job_id, "drawing-attempt") is not None
    index = {
        "schema_version": "2.0",
        "job_id": drawing_job_id,
        "version": "drawing-v1",
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish(drawing_job_id, "drawing-attempt", "completed", {"version": "drawing-v1"}, index=index)
    storage.snapshots[drawing_job_id] = SimpleNamespace(plant_id="plant-1", drawing_id=drawing_job_id)
    storage.originals[drawing_job_id] = {"source.pdf": b"%PDF-1.7 association"}
    investigated: list[dict[str, Any]] = []

    def investigator(context):
        investigated.append({
            "mapping_id": context.mapping["mapping_id"],
            "originals": dict(context.original_files),
            "component_ids": dict(context.component_ids),
        })
        return {"reviewed": True}

    result = worker.execute_job(
        run_id,
        dependencies=_worker_dependencies(
            settings, repo, storage, fetcher=provider, investigator=investigator
        ),
    )
    assert result["status"] == "completed_with_unresolved"
    assert result["mapping_id"] == "mapping-2"
    assert investigated == [{
        "mapping_id": "mapping-1",
        "originals": {"source.pdf": b"%PDF-1.7 association"},
        "component_ids": {"mod-1": "comp-1"},
    }]
    assert calls["associate"][-1]["observations"] == {"reviewed": True}
    run = repo.get(run_id, owner="alice")
    assert run is not None and run["status"] == "completed_with_unresolved"


def test_association_rematch_reuses_drawing_and_default_provider_fails_clearly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    _install_contract_fakes(monkeypatch)
    _published_drawing(repo, storage)
    queued: list[str] = []
    provider_calls: list[tuple[str, str]] = []

    def fixture_devices(owner: str, plant_id: str) -> dict[str, Any]:
        provider_calls.append((owner, plant_id))
        return {"plant_id": plant_id}

    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    with TestClient(app) as client:
        created = client.post(
            "/plants/plant-1/associations",
            headers=ALICE_HEADERS,
            data={"drawing_job_id": "drawing-1"},
        ).json()
        first_run = created["run_id"]
        assert worker.execute_job(
            first_run,
            dependencies=_worker_dependencies(settings, repo, storage, fetcher=fixture_devices),
        )["status"] == "completed"

        rematch = client.post(f"/associations/{first_run}/rematch", headers=ALICE_HEADERS)
        assert rematch.status_code == 202
        rematch_id = rematch.json()["run_id"]
        assert rematch_id != first_run
        assert rematch.json()["drawing_job_id"] == "drawing-1"
        assert repo.get(rematch_id, owner="alice")["inputs"]["own_drawing_job"] is False
        assert len(queued) == 2
        assert queue_count(queued, first_run) == 1

        rematched = worker.execute_job(
            rematch_id,
            dependencies=_worker_dependencies(settings, repo, storage, fetcher=fixture_devices),
        )
        assert rematched["status"] == "completed"
        assert provider_calls == [("alice", "plant-1"), ("alice", "plant-1")]

        unconfigured = client.post(
            "/plants/plant-1/associations",
            headers=ALICE_HEADERS,
            data={"drawing_job_id": "drawing-1"},
        ).json()["run_id"]
        failed = worker.execute_job(
            unconfigured,
            dependencies=_worker_dependencies(settings, repo, storage),
        )
        assert failed["status"] == "failed"
        view = client.get(f"/associations/{unconfigured}", headers=ALICE_HEADERS).json()
        assert view["status"] == "failed"
        assert "not configured" in view["error"]


def test_association_idempotency_scopes_owner_plant_and_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    _install_contract_fakes(monkeypatch)
    _published_drawing(repo, storage, drawing_id="drawing-1")
    _published_drawing(repo, storage, drawing_id="drawing-2")
    _published_drawing(repo, storage, drawing_id="drawing-3", plant_id="plant-2")
    _published_drawing(
        repo, storage, drawing_id="bob-drawing", owner="bob", plant_id="plant-1"
    )
    queued: list[str] = []
    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    headers = {**ALICE_HEADERS, "Idempotency-Key": "same-key"}

    with TestClient(app) as client:
        first = client.post(
            "/plants/plant-1/associations", headers=headers, data={"drawing_job_id": "drawing-1"}
        )
        replay = client.post(
            "/plants/plant-1/associations", headers=headers, data={"drawing_job_id": "drawing-1"}
        )
        changed = client.post(
            "/plants/plant-1/associations", headers=headers, data={"drawing_job_id": "drawing-2"}
        )
        other_plant = client.post(
            "/plants/plant-2/associations", headers=headers, data={"drawing_job_id": "drawing-3"}
        )
        bob = client.post(
            "/plants/plant-1/associations",
            headers={**BOB_HEADERS, "Idempotency-Key": "same-key"},
            data={"drawing_job_id": "bob-drawing"},
        )

        first_run = first.json()["run_id"]
        assert replay.json()["run_id"] == first_run
        assert replay.headers["idempotency-replayed"] == "true"
        assert changed.status_code == 409
        assert other_plant.status_code == 202
        assert other_plant.json()["run_id"] != first_run
        assert bob.status_code == 202
        assert bob.json()["run_id"] != first_run

        other_alice = client.post(
            "/plants/plant-1/associations",
            headers={**ALICE_HEADERS, "Idempotency-Key": "second-create"},
            data={"drawing_job_id": "drawing-1"},
        ).json()["run_id"]
        rematch_headers = {**ALICE_HEADERS, "Idempotency-Key": "same-rematch"}
        rematched = client.post(f"/associations/{first_run}/rematch", headers=rematch_headers)
        replay_rematch = client.post(f"/associations/{first_run}/rematch", headers=rematch_headers)
        changed_rematch = client.post(f"/associations/{other_alice}/rematch", headers=rematch_headers)
        assert rematched.status_code == 202
        assert replay_rematch.json()["run_id"] == rematched.json()["run_id"]
        assert replay_rematch.headers["idempotency-replayed"] == "true"
        assert changed_rematch.status_code == 409


def test_association_retry_reuses_frozen_device_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    calls = _install_contract_fakes(monkeypatch)
    _published_drawing(repo, storage)
    queued: list[str] = []
    fetched: list[tuple[str, str]] = []

    def fixture_devices(owner: str, plant_id: str) -> dict[str, Any]:
        fetched.append((owner, plant_id))
        return {"plant_id": plant_id, "fetch_count": len(fetched)}

    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    with TestClient(app) as client:
        run_id = client.post(
            "/plants/plant-1/associations",
            headers=ALICE_HEADERS,
            data={"drawing_job_id": "drawing-1"},
        ).json()["run_id"]

    calls["fail_associate"] = True
    with pytest.raises(worker.RetryableJobError):
        worker.execute_job(
            run_id,
            can_retry=True,
            dependencies=_worker_dependencies(settings, repo, storage, fetcher=fixture_devices),
        )
    frozen = repo.get_association_devices(run_id, owner="alice")
    assert frozen == {"plant_id": "plant-1", "fetch_count": 1}
    assert repo.get_association_devices(run_id, owner="bob") is None

    result = worker.execute_job(
        run_id,
        can_retry=False,
        dependencies=_worker_dependencies(settings, repo, storage, fetcher=fixture_devices),
    )
    assert result["status"] == "completed"
    assert fetched == [("alice", "plant-1")]
    assert calls["read_devices"][-1][0] == {"plant_id": "plant-1", "fetch_count": 1}


def test_association_cancel_cancels_owned_unfinished_drawing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queued: list[str] = []
    _install_contract_fakes(monkeypatch)
    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    with TestClient(app) as client:
        created = client.post(
            "/plants/plant-1/associations",
            headers=ALICE_HEADERS,
            files=[("drawings", ("plan.pdf", b"%PDF-1.7 association", "application/pdf"))],
        ).json()
        run_id = created["run_id"]
        drawing_job_id = queued[0]
        cancelled = client.post(f"/associations/{run_id}/cancel", headers=ALICE_HEADERS)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert repo.get(run_id, owner="alice")["status"] == "cancelled"
        assert repo.get(drawing_job_id, owner="alice")["status"] == "cancelled"
        assert drawing_job_id in storage.deleted


def queue_count(queued: list[str], item: str) -> int:
    return sum(value == item for value in queued)


def test_drawing_dispute_is_returned_to_owner_without_publishing_a_mapping(tmp_path, monkeypatch):
    from pv_agent.association_review import DrawingRevision

    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    _install_contract_fakes(monkeypatch)
    _published_drawing(repo, storage)

    def investigate(context):
        raise DrawingRevision("I", ["roof"], "接入表与屋面串号不一致", drawing_uids=["s1"],
                              evidence_uids=["e1"], source_version=context.drawing_version)

    app = create_app(settings, repository=repo, storage=storage, enqueue=[].append)
    with TestClient(app) as client:
        run_id = client.post("/plants/plant-1/associations", headers=ALICE_HEADERS,
                             data={"drawing_job_id": "drawing-1"}).json()["run_id"]
        result = worker.execute_job(run_id, dependencies=_worker_dependencies(
            settings, repo, storage, fetcher=lambda owner, plant: {"plant_id": plant}, investigator=investigate))
        assert result["status"] == "incomplete"
        body = client.get(f"/associations/{run_id}", headers=ALICE_HEADERS).json()
        assert body["status"] == "incomplete" and body["mapping_id"] is None
        assert body["drawing_revision"] == {
            "inverter_uid": "I", "unit_uids": ["roof"], "drawing_uids": ["s1"],
            "evidence_uids": ["e1"], "source_version": "drawing-v1", "reason": "接入表与屋面串号不一致",
        }


def test_reuse_requires_original_plant_even_with_same_project_and_idempotency_key(tmp_path):
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    queued = []
    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    with TestClient(app) as client:
        for station in ("00819", None):
            form = {"project": "819"}
            if station:
                form["plant_id"] = station
            upload = client.post("/jobs", headers=ALICE_HEADERS, data=form,
                                 files={"source": ("source.pdf", b"%PDF-1.7 drawing")})
            assert upload.status_code == 202
            drawing = upload.json()["job_id"]
            assert repo.claim(drawing, "attempt")
            index = dict(schema_version="2.0", job_id=drawing, version="drawing-v1", preview=False)
            assert repo.finish(drawing, "attempt", "completed", {}, index=index)
            before = list(queued)
            for other in ("788", "789") if station else ("819",):
                response = client.post(f"/plants/{other}/associations",
                                       headers={**ALICE_HEADERS, "Idempotency-Key": "same"},
                                       data={"drawing_job_id": drawing, "project": "819"})
                assert response.status_code == 409
                assert queued == before
            if station:
                response = client.post("/plants/819/associations", headers=ALICE_HEADERS,
                                       data={"drawing_job_id": drawing})
                assert response.status_code == 202
                assert repo.get(drawing)["plant_id"] == "819"


def test_legacy_unbound_drawing_stops_queued_worker_and_publication(tmp_path):
    from sqlalchemy.orm import Session
    from pv_service.association import DrawingPlantMismatch
    from pv_service.database import Job

    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = FakeStorage()
    _published_drawing(repo, storage)
    app = create_app(settings, repository=repo, storage=storage, enqueue=lambda *_: None)
    with TestClient(app) as client:
        runs = [client.post("/plants/plant-1/associations", headers=ALICE_HEADERS,
                            data={"drawing_job_id": "drawing-1"}).json()["run_id"] for _ in range(2)]
        assert repo.claim(runs[1], "claimed")
        with Session(repo.engine) as session, session.begin():
            session.get(Job, "drawing-1").inputs = {"main.pdf": "a" * 64}
        deps = _worker_dependencies(settings, repo, storage,
                                    fetcher=lambda *_: pytest.fail("unexpected device read"))
        worker.execute_job(runs[0], dependencies=deps)
        assert repo.get(runs[0])["status"] == "failed"
        with pytest.raises(DrawingPlantMismatch):
            repo.finish_association(runs[1], "claimed", "completed", {}, index={},
                                    mapping=dict(owner="alice", plant_id="plant-1", drawing_job_id="drawing-1",
                                                 payload={"plant_id": "plant-1"}))
        assert repo.get(runs[1])["status"] == "running"
