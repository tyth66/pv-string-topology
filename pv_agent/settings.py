from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing_extensions import Self


if TYPE_CHECKING:
    from pv_topology.contracts.fact_revision import FactParent


class AgentSettings(BaseSettings):
    # Assigned from the worker's verified publication, never from environment settings.
    _fact_parent: "FactParent | None" = PrivateAttr(default=None)
    _recovery_start_calls: dict[str, int] | None = PrivateAttr(default=None)
    model_config = SettingsConfigDict(env_prefix="PV_", env_file=".env", extra="ignore")

    booklet_runtime: Literal["pi"] = "pi"
    vlm_base_url: str = "https://api.deepseek.com"
    vlm_model: str = "deepseek-flash"
    vlm_api_key: SecretStr | None = None
    vlm_timeout: float = Field(default=120.0, gt=0)
    vlm_max_retries: int = Field(default=3, ge=0)
    vlm_max_tokens: int = Field(default=8192, ge=1)
    max_model_calls: int = Field(default=200, ge=1)
    max_tool_calls: int = Field(default=500, ge=1)
    model_retries: int = Field(default=2, ge=0)
    skill_max_bytes: int = Field(default=512 * 1024, ge=1)
    skill_max_count: int = Field(default=32, ge=1)
    review_max_units: int = Field(default=64, ge=1)
    sandbox_domain: str | None = None
    sandbox_key: SecretStr | None = None
    sandbox_image: str = "python:3.12-slim"
    sandbox_protocol: str = "http"
    sandbox_idle_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    sandbox_timeout: int = Field(default=60, ge=1, le=600)
    label_pattern: str | None = None
    revision_finding: dict[str, Any] | None = None
    task_timeout_seconds: float = Field(default=3600.0, ge=0, allow_inf_nan=False)
    job_started_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    recovery_max_attempts: int = Field(default=1, ge=0, le=5)
    recovery_round: int = Field(default=0, ge=0)
    experience_dir: Path | None = None
    otel_enabled: bool = True

    @field_validator("revision_finding")
    @classmethod
    def _validate_revision_finding(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("revision_finding must not be empty")
        source_version = value.get("source_version")
        if not isinstance(source_version, str) or not source_version.strip():
            raise ValueError("revision_finding requires source_version")
        reason = value.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("revision_finding requires reason")
        units = value.get("unit_uids")
        if (
            not isinstance(units, list)
            or not units
            or not all(isinstance(unit, str) and unit.strip() for unit in units)
        ):
            raise ValueError("revision_finding requires reviewed unit_uids")
        return value

    @model_validator(mode="after")
    def _resolve_legacy_model_retries(self) -> Self:
        if "model_retries" not in self.model_fields_set and "vlm_max_retries" in self.model_fields_set:
            self.model_retries = self.vlm_max_retries
        return self
