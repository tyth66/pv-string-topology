"""Directory-backed device provider for local and container deployments."""

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

pytest.importorskip("sqlalchemy")
pytest.importorskip("celery")
pytest.importorskip("redis")
pytest.importorskip("pydantic_settings")

from pv_service import worker
from pv_service.association import DeviceProviderUnavailable, device_directory_provider
from pv_service.settings import ServiceSettings


def _settings(tmp_path: Path, **overrides) -> ServiceSettings:
    values = {
        "database_url": f"sqlite:///{tmp_path / 'provider.db'}",
        "redis_url": "redis://localhost:6379/0",
        "mongodb_uri": "mongodb://localhost:27017",
        "minio_endpoint": "localhost:9000",
        "minio_access_key": "test-access",
        "minio_secret_key": SecretStr("test-secret"),
        "minio_secure": False,
        "minio_bucket": "pv-results",
        "work_root": tmp_path / "work",
        "api_tokens": {"alice": "token"},
    }
    values.update(overrides)
    return ServiceSettings(_env_file=None, **values)


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_directory_provider_selects_matching_plant(tmp_path):
    devices = tmp_path / "devices"
    first = {"plant_id": "819", "plant_name": "one", "result": {"ok": True}}
    second = {"plant_id": "227", "plant_name": "two", "result": {"ok": True}}
    _write_json(devices / "one" / "device.json", first)
    _write_json(devices / "two" / "device.json", second)
    _write_json(devices / "metadata.json", {"note": "not a device export"})
    (devices / "broken.json").write_text("{", encoding="utf-8")
    provider = device_directory_provider(devices)
    assert provider("alice", "0819") == first
    assert provider("bob", "227") == second


def test_directory_provider_rejects_missing_ambiguous_and_invalid_directories(tmp_path):
    with pytest.raises(DeviceProviderUnavailable, match="not configured"):
        device_directory_provider(tmp_path / "missing")("alice", "1")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(DeviceProviderUnavailable, match="no JSON"):
        device_directory_provider(empty)("alice", "1")
    duplicate = tmp_path / "duplicate"
    _write_json(duplicate / "a.json", {"plant_id": "1"})
    _write_json(duplicate / "b.json", {"plant_id": "01"})
    with pytest.raises(DeviceProviderUnavailable, match="multiple JSON"):
        device_directory_provider(duplicate)("alice", "1")


def test_worker_resolves_directory_provider_and_prefers_injected_provider(tmp_path):
    devices = tmp_path / "devices"
    payload = {"plant_id": "819", "result": {"ok": True}}
    _write_json(devices / "device.json", payload)
    settings = _settings(tmp_path, device_dir=devices)
    dependencies = worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _settings: None,
        storage_factory=lambda _settings: None,
        runtime=None,
        redis_factory=lambda _url: None,
    )
    fetcher = worker._association_fetcher(dependencies, settings)
    assert fetcher is not None
    assert fetcher("alice", "0819") == payload
    injected = lambda owner, plant_id: {"plant_id": plant_id}
    configured = worker.WorkerDependencies(
        settings_factory=lambda: settings,
        repository_factory=lambda _settings: None,
        storage_factory=lambda _settings: None,
        runtime=None,
        redis_factory=lambda _url: None,
        association_fetcher=injected,
    )
    assert worker._association_fetcher(configured, settings) is injected
    unset = _settings(tmp_path)
    assert worker._association_fetcher(dependencies, unset) is None


def test_empty_device_dir_environment_is_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("PV_DEVICE_DIR", "")
    assert _settings(tmp_path).device_dir is None
    monkeypatch.setenv("PV_DEVICE_DIR", str(tmp_path))
    assert _settings(tmp_path).device_dir == tmp_path
