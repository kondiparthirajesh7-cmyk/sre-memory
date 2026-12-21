"""Environment-driven application settings (no hardcoded secrets)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["dev", "demo", "eval", "development", "test", "production"]

_ENV_BANK_SUFFIX: dict[str, str] = {
    "dev": "dev",
    "development": "dev",
    "test": "dev",
    "demo": "demo",
    "production": "demo",
    "eval": "eval",
}


class Settings(BaseSettings):
    """Typed configuration read from environment variables or a local `.env` file.

    Hindsight defaults to Hindsight Cloud via `HINDSIGHT_BASE_URL` and `HINDSIGHT_API_KEY`.
    Switching to a self-hosted Hindsight server requires only changing `HINDSIGHT_BASE_URL`.
    Each environment (`dev`, `demo`, `eval`) resolves to its own isolated Hindsight bank.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: AppEnv = "dev"

    hindsight_base_url: str = "https://api.hindsight.ai"
    hindsight_api_key: SecretStr | None = None
    hindsight_bank_id: str = "sre-memory"
    hindsight_timeout_seconds: float = Field(default=30.0, gt=0.0)
    hindsight_max_retries: int = Field(default=2, ge=0)
    hindsight_retry_backoff_seconds: float = Field(default=0.5, ge=0.0)

    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_timeout_seconds: float = Field(default=20.0, gt=0.0)
    groq_max_retries: int = Field(default=2, ge=0, le=2)
    groq_max_tool_iterations: int = Field(default=4, ge=1, le=8)
    groq_retry_backoff_seconds: float = Field(default=0.25, ge=0.0)

    sqlite_db_path: str = "data/sre_memory.sqlite3"
    healthcheck_timeout_seconds: float = Field(default=5.0, gt=0.0)
    rate_limit_requests_per_minute: int = Field(default=30, ge=1)
    demo_reset_enabled: bool = False
    demo_reset_token: SecretStr | None = None
    cors_origins_raw: str = Field(
        default="http://localhost:5173",
        validation_alias="CORS_ORIGINS",
    )

    @property
    def bank_environment(self) -> Literal["dev", "demo", "eval"]:
        """Normalize runtime environment into one of the three isolated banks."""
        suffix = _ENV_BANK_SUFFIX[self.app_env]
        if suffix == "demo":
            return "demo"
        if suffix == "eval":
            return "eval"
        return "dev"

    @property
    def effective_bank_id(self) -> str:
        """Return environment-isolated Hindsight bank ID (never shares across dev/demo/eval)."""
        base = self.hindsight_bank_id.strip() or "sre-memory"
        env_suffix = f"-{self.bank_environment}"
        return base if base.endswith(env_suffix) else f"{base}{env_suffix}"

    @property
    def cors_origins(self) -> list[str]:
        """Parse comma-separated CORS origins into a clean list."""
        return [origin.strip() for origin in self.cors_origins_raw.split(",") if origin.strip()]

    @property
    def hindsight_configured(self) -> bool:
        """True when a base URL and non-empty API key are present."""
        return bool(
            self.hindsight_base_url.strip()
            and self.hindsight_api_key is not None
            and self.hindsight_api_key.get_secret_value().strip()
        )

    @property
    def groq_configured(self) -> bool:
        """True when a non-empty Groq API key and model name are present."""
        return bool(
            self.groq_api_key is not None
            and self.groq_api_key.get_secret_value().strip()
            and self.groq_model.strip()
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
