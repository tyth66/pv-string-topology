from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PV_", env_file=".env", extra="ignore")

    vlm_base_url: str = "https://api.deepseek.com"
    vlm_model: str = "deepseek-flash"
    vlm_api_key: SecretStr | None = None
    vlm_provider: str | None = None
    vlm_timeout: float = Field(default=120.0, gt=0)
    vlm_max_retries: int = Field(default=3, ge=0)
    vlm_max_tokens: int = Field(default=8192, ge=1)
    vlm_temperature: float | None = Field(default=None, ge=0, le=2)
    recursion_limit: int = Field(default=500, ge=10)
    max_model_calls: int = Field(default=200, ge=1)
    max_tool_calls: int = Field(default=500, ge=1)
    model_retries: int = Field(default=2, ge=0)
    tool_retries: int = Field(default=2, ge=0)
    skill_max_bytes: int = Field(default=512 * 1024, ge=1)
    skill_max_count: int = Field(default=32, ge=1)
    max_media_mb: int = Field(default=64, ge=1)
    review_max_units: int = Field(default=64, ge=1)
    sandbox_domain: str | None = None
    sandbox_key: SecretStr | None = None
    sandbox_image: str = "python:3.12-slim"
    sandbox_protocol: str = "http"
    sandbox_timeout: int = Field(default=60, ge=1, le=600)
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str | None = None
    otel_enabled: bool = True
