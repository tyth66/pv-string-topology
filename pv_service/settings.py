"""Service configuration loaded from the shared ``PV_`` environment."""

from pathlib import Path

from pydantic import Field, SecretStr, field_validator

from pv_agent.settings import AgentSettings


class ServiceSettings(AgentSettings):
    database_url: str
    redis_url: str
    mongodb_uri: str
    mongodb_database: str = "pv_topology"
    minio_endpoint: str
    minio_access_key: str
    minio_secret_key: SecretStr
    minio_secure: bool
    minio_bucket: str
    work_root: Path
    device_dir: Path | None = None
    api_tokens: dict[str, str]
    max_upload_bytes: int = Field(default=64 * 1024 * 1024, ge=1)
    max_references: int = Field(default=16, ge=0)
    max_station_files: int = Field(default=64, ge=1)
    max_page_size: int = Field(default=200, ge=1)
    recovery_delay_seconds: float = Field(default=5.0, ge=0, le=300)

    @field_validator("device_dir", mode="before")
    @classmethod
    def _blank_device_dir_is_unset(cls, value):
        return None if isinstance(value, str) and not value.strip() else value
