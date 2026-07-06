from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENTHUB_", env_file=".env", extra="ignore")

    # Roles: agenthub_app is RLS-subject; agenthub_ro can only read the `sample` schema.
    database_url: str = "postgresql://agenthub_app:agenthub_app@localhost:5440/agenthub"
    readonly_database_url: str = "postgresql://agenthub_ro:agenthub_ro@localhost:5440/agenthub"
    admin_database_url: str = "postgresql://postgres:postgres@localhost:5440/agenthub"
    app_password: str = "agenthub_app"
    ro_password: str = "agenthub_ro"
    redis_url: str | None = None  # wake-up hint only; Postgres is the source of truth
    lease_seconds: int = 30
    poll_seconds: float = 1.0
    worker_metrics_port: int = 9100
    tool_output_max_chars: int = 4000
    http_timeout_seconds: float = 5.0
    http_max_bytes: int = 100_000
    sql_row_limit: int = 100
    sql_timeout_ms: int = 3000
    code_tool: str = "off"  # "off" | "docker"
    code_image: str = "python:3.12-slim"
    code_timeout_seconds: int = 10
    # Named secrets handed to tools by the runner; the model never sees them.
    tool_secrets: dict[str, str] = Field(default_factory=dict)
    # Test hook: "after_tool_effect" or "after_step:N" SIGKILLs the worker at that point.
    fault: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
