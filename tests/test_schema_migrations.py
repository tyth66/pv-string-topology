"""Schema creation and upgrade paths for the SQL service and component tables."""

from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect

pytest.importorskip("sqlalchemy")
pytest.importorskip("alembic")
pytest.importorskip("pydantic_settings")

from pv_service.components import _RegistryBase
from pv_service.database import Base, JobIdempotency, Repository
from pv_service.settings import ServiceSettings


def _settings(tmp_path: Path, name: str) -> ServiceSettings:
    return ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / name}",
        redis_url="redis://localhost:6379/0",
        mongodb_uri="mongodb://localhost:27017",
        minio_endpoint="localhost:9000",
        minio_access_key="test-access",
        minio_secret_key=SecretStr("test-secret"),
        minio_secure=False,
        minio_bucket="pv-results",
        work_root=tmp_path / "work",
        api_tokens={"alice": "token"},
    )


def test_fresh_database_is_created_at_migration_head(tmp_path):
    settings = _settings(tmp_path, "fresh.db")
    repository = Repository(settings)
    inspector = inspect(repository.engine)
    assert inspector.has_table("jobs")
    assert inspector.has_table("station_components")
    assert inspector.has_table("job_idempotency")
    assert not inspector.has_table("project_permissions")
    with repository.engine.connect() as connection:
        assert connection.exec_driver_sql("select version_num from alembic_version").scalar() == "0003_drop_project_permissions"
    repository.close()
    # Reopening an already migrated database is a no-op.
    Repository(settings).close()


def test_existing_create_all_database_is_stamped_and_upgraded(tmp_path):
    settings = _settings(tmp_path, "legacy.db")
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    _RegistryBase.metadata.create_all(engine)
    JobIdempotency.__table__.drop(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE project_permissions (owner VARCHAR(128) NOT NULL, "
            "project VARCHAR(255) NOT NULL, username VARCHAR(128) NOT NULL, "
            "role VARCHAR(32) NOT NULL, created_at DATETIME NOT NULL, "
            "PRIMARY KEY (owner, project, username))"
        )
    assert inspect(engine).has_table("project_permissions")
    assert not inspect(engine).has_table("alembic_version")
    repository = Repository(settings)
    with repository.engine.connect() as connection:
        assert connection.exec_driver_sql("select version_num from alembic_version").scalar() == "0003_drop_project_permissions"
    assert inspect(repository.engine).has_table("jobs")
    assert inspect(repository.engine).has_table("job_idempotency")
    assert inspect(repository.engine).has_table("station_component_bindings")
    assert not inspect(repository.engine).has_table("project_permissions")
    repository.close()
