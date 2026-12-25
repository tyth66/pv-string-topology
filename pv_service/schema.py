"""Apply ordered Alembic migrations to the SQL service schemas."""
from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.engine import Connection

MIGRATIONS_ROOT = Path(__file__).resolve().parent / "migrations"
BASELINE_REVISION = "0001_initial"


def _config(connection: Connection) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_ROOT))
    config.attributes["connection"] = connection
    return config


def upgrade_schema(connection: Connection) -> None:
    """Create a fresh schema or advance an existing schema to the migration head."""
    inspector = inspect(connection)
    versioned = inspector.has_table("alembic_version")
    initialized = inspector.has_table("jobs")
    if connection.in_transaction():
        connection.commit()
    config = _config(connection)
    if initialized and not versioned:
        # Deployments created before migrations were introduced already hold the baseline schema.
        command.stamp(config, BASELINE_REVISION)
        if connection.in_transaction():
            connection.commit()
    command.upgrade(config, "head")
    if connection.in_transaction():
        connection.commit()
