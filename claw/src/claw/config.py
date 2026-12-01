import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CLAW_")

    database_url: str = "postgresql:///m?host=/var/run/postgresql"
    redis_url: str = "redis://localhost:6379/0"
    ollama_url: str = "http://localhost:11434"
    default_model: str = "qwen3-coder:30b"
    telegram_token: str = ""
    agents_dir: Path = Path("agents")
    workspaces_dir: Path = Path("workspaces")
    host: str = "0.0.0.0"
    port: int = 8100
    api_key: str = ""

    # OpenTelemetry
    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4317"

    # MCP
    mcp_config_path: Path = Path(".mcp.json")

    # Memory
    embedding_model: str = "all-minilm"


settings = Settings()


def redis_password() -> str | None:
    """Host Valkey/Redis password from env ``LAB_VALKEY_PASSWORD``, or None.

    The host valkey on :6379 enforces ``requirepass``; None keeps open setups working.
    """
    return os.environ.get("LAB_VALKEY_PASSWORD") or None
