from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# Public alias. Deployment flags are read outside Settings too — a backend decides
# its own posture before the settings object exists — and they must agree on what
# counts as true rather than each re-implementing the truth set.
env_flag = _bool


def _csv(name: str, default: str) -> tuple[str, ...]:
    raw = os.getenv(name, default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _path_list(name: str) -> tuple[Path, ...]:
    raw = os.getenv(name, "")
    return tuple(
        Path(item).expanduser().resolve() for item in raw.split(os.pathsep) if item.strip()
    )


@dataclass(frozen=True, slots=True)
class Settings:
    mode: str
    runtime: str
    team_planner: str
    host: str
    port: int
    log_level: str
    data_dir: Path
    workspace_root: Path
    workspace_allowed_roots: tuple[Path, ...]
    artifact_root: Path
    db_url: str
    nats_url: str | None
    lancedb_uri: str | None
    public_base_url: str
    cors_origins: tuple[str, ...]
    auth_required: bool
    operator_token: str | None
    session_ttl_seconds: int
    store_pool_size: int
    max_request_bytes: int
    rate_limit_rps: float
    rate_limit_burst: int
    demo_seed: bool
    fake_model_enabled: bool
    local_executor_enabled: bool
    local_executor_max_seconds: int
    podman_executor_enabled: bool
    podman_image: str
    podman_user: str
    static_app_dir: Path
    schema_dir: Path
    examples_dir: Path
    openai_base_url: str
    ollama_base_url: str
    ollama_model: str | None
    ollama_model_vram_mib: int
    openai_compatible_base_url: str
    openai_compatible_model: str | None
    openai_compatible_api_key_env: str
    anthropic_model: str | None
    openai_model: str | None
    google_model: str | None
    bedrock_model: str | None
    gpu_lease_enabled: bool
    gpu_lease_max_concurrent: int
    gpu_lease_mode: str
    gpu_lease_vram_budget_mib: int | None
    gpu_lease_headroom_mib: int
    gpu_lease_default_model_vram_mib: int
    gpu_lease_queue_timeout_seconds: float
    scheduler_enabled: bool
    scheduler_poll_seconds: float
    scheduler_batch_size: int
    scheduler_claim_lease_seconds: float

    @property
    def database_backend(self) -> str:
        """``"postgresql"`` when PUNTY_DB_URL points at a server, else ``"sqlite"``."""
        if self.db_url.startswith(("postgres://", "postgresql://", "postgresql+")):
            return "postgresql"
        return "sqlite"

    @property
    def git_worktree_root(self) -> Path:
        """Exact harness-owned root for governed linked Git worktrees."""
        return self.data_dir / "worktrees"

    @property
    def database_path(self) -> Path:
        prefix = "sqlite:///"
        if not self.db_url.startswith(prefix):
            raise RuntimeError("The bootstrap LocalStore requires a sqlite:/// database URL")
        return Path(self.db_url[len(prefix) :]).resolve()

    @property
    def database_display(self) -> str:
        """Human-readable database location with any credentials redacted."""
        if self.database_backend == "sqlite":
            return str(self.database_path)
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(self.db_url)
        netloc = parts.netloc
        if parts.password:
            netloc = netloc.replace(f":{parts.password}", ":***")
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))

    def ensure_directories(self) -> None:
        for path in (
            self.data_dir,
            self.workspace_root,
            self.artifact_root,
            self.git_worktree_root,
        ):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    root = Path.cwd()
    # The Electron workbench is the operator UI. The API no longer builds or serves a
    # React browser app; the zero-build workbench remains for bare installations and
    # for operators who want a browser view without installing a desktop client.
    # PUNTY_STATIC_APP_DIR still overrides this for a custom browser surface.
    default_static_app = root / "apps/static-demo"
    data_dir = Path(os.getenv("PUNTY_DATA_DIR", ".local/data")).expanduser().resolve()
    workspace_root = (
        Path(os.getenv("PUNTY_WORKSPACE_ROOT", ".local/workspaces")).expanduser().resolve()
    )
    artifact_root = (
        Path(os.getenv("PUNTY_ARTIFACT_ROOT", ".local/artifacts")).expanduser().resolve()
    )
    configured_workspace_roots = _path_list("PUNTY_WORKSPACE_ALLOWED_ROOTS")
    settings = Settings(
        mode=os.getenv("PUNTY_MODE", "demo"),
        # "demo" stays the default: the offline vertical slice must keep working on a
        # bare install where the 'agents' extra is absent.
        runtime=os.getenv("PUNTY_RUNTIME", "demo").strip().lower(),
        # Which team planner the LangGraph runtime compiles into its durable root
        # graph. "none" is the default and means model-driven delegation only: the
        # root agent decides, via agent.spawn, whether a team is warranted, and the
        # durable graph is entered only to resume a checkpointed thread. Setting
        # "default_team" opts a deployment into the built-in template team, which is
        # what makes the plan/fan-out/review/finish graph the live path for ordinary
        # execute turns.
        team_planner=os.getenv("PUNTY_TEAM_PLANNER", "none").strip().lower(),
        host=os.getenv("PUNTY_HOST", "127.0.0.1"),
        port=int(os.getenv("PUNTY_PORT", "8000")),
        log_level=os.getenv("PUNTY_LOG_LEVEL", "INFO"),
        data_dir=data_dir,
        workspace_root=workspace_root,
        workspace_allowed_roots=tuple(dict.fromkeys((workspace_root, *configured_workspace_roots))),
        artifact_root=artifact_root,
        db_url=os.getenv("PUNTY_DB_URL", f"sqlite:///{data_dir / 'harness.db'}"),
        nats_url=os.getenv("NATS_URL") or None,
        lancedb_uri=os.getenv("LANCEDB_URI") or None,
        public_base_url=os.getenv("PUNTY_PUBLIC_BASE_URL", "http://127.0.0.1:8000"),
        cors_origins=_csv(
            "PUNTY_CORS_ORIGINS",
            "app://punty",
        ),
        auth_required=_bool("PUNTY_AUTH_REQUIRED", True),
        operator_token=os.getenv("PUNTY_OPERATOR_TOKEN") or None,
        session_ttl_seconds=int(os.getenv("PUNTY_SESSION_TTL_SECONDS", "43200")),
        # A JSON endpoint has no business buffering more than this. Streaming
        # uploads enforce their own, larger bound while reading.
        # Database pool size, and therefore the store executor width.
        store_pool_size=int(os.getenv("PUNTY_STORE_POOL_SIZE", "10")),
        max_request_bytes=int(os.getenv("PUNTY_MAX_REQUEST_BYTES", str(8 * 1024 * 1024))),
        # 0 disables inbound limiting. The default is generous for an operator UI
        # driving SSE and Git views, and still bounds an unauthenticated flood.
        rate_limit_rps=float(os.getenv("PUNTY_RATE_LIMIT_RPS", "50")),
        rate_limit_burst=int(os.getenv("PUNTY_RATE_LIMIT_BURST", "200")),
        demo_seed=_bool("PUNTY_DEMO_SEED", True),
        fake_model_enabled=_bool("PUNTY_FAKE_MODEL_ENABLED", True),
        local_executor_enabled=_bool("PUNTY_LOCAL_EXECUTOR_ENABLED", True),
        local_executor_max_seconds=int(os.getenv("PUNTY_LOCAL_EXECUTOR_MAX_SECONDS", "30")),
        podman_executor_enabled=_bool("PUNTY_PODMAN_EXECUTOR_ENABLED", False),
        podman_image=os.getenv("PUNTY_PODMAN_IMAGE", "localhost/punty-worker:dev"),
        podman_user=os.getenv("PUNTY_PODMAN_USER", "10001:10001"),
        static_app_dir=Path(os.getenv("PUNTY_STATIC_APP_DIR", default_static_app)).resolve(),
        schema_dir=Path(os.getenv("PUNTY_SCHEMA_DIR", root / "schemas")).resolve(),
        examples_dir=Path(os.getenv("PUNTY_EXAMPLES_DIR", root / "examples")).resolve(),
        openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
        ollama_model=os.getenv("OLLAMA_MODEL", "qwen3:8b") or None,
        ollama_model_vram_mib=int(os.getenv("OLLAMA_MODEL_VRAM_MIB", "6144")),
        # An OpenAI-wire-format endpoint that is not api.openai.com: LiteLLM,
        # llama-swap, vLLM, OpenRouter, or Ollama's own /v1 surface. Registered as a
        # route only once the operator names a model, so an unreachable default
        # cannot silently become a candidate.
        openai_compatible_base_url=os.getenv(
            "PUNTY_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:14000/v1"
        ),
        openai_compatible_model=os.getenv("PUNTY_OPENAI_COMPATIBLE_MODEL") or None,
        openai_compatible_api_key_env=os.getenv(
            "PUNTY_OPENAI_COMPATIBLE_API_KEY_ENV", "PUNTY_OPENAI_COMPATIBLE_API_KEY"
        ),
        anthropic_model=os.getenv("ANTHROPIC_MODEL") or None,
        openai_model=os.getenv("OPENAI_MODEL") or None,
        google_model=os.getenv("GOOGLE_MODEL") or None,
        bedrock_model=os.getenv("BEDROCK_MODEL") or None,
        gpu_lease_enabled=_bool("PUNTY_GPU_LEASE_ENABLED", True),
        gpu_lease_max_concurrent=max(1, int(os.getenv("PUNTY_GPU_LEASE_MAX_CONCURRENT", "1"))),
        gpu_lease_mode=os.getenv("PUNTY_GPU_LEASE_MODE", "refuse").strip().lower(),
        gpu_lease_vram_budget_mib=(
            int(os.environ["PUNTY_GPU_LEASE_VRAM_BUDGET_MIB"])
            if os.getenv("PUNTY_GPU_LEASE_VRAM_BUDGET_MIB")
            else None
        ),
        gpu_lease_headroom_mib=int(os.getenv("PUNTY_GPU_LEASE_HEADROOM_MIB", "512")),
        gpu_lease_default_model_vram_mib=int(
            os.getenv("PUNTY_GPU_LEASE_DEFAULT_MODEL_VRAM_MIB", "6144")
        ),
        gpu_lease_queue_timeout_seconds=float(
            os.getenv("PUNTY_GPU_LEASE_QUEUE_TIMEOUT_SECONDS", "120")
        ),
        scheduler_enabled=_bool("PUNTY_SCHEDULER_ENABLED", True),
        scheduler_poll_seconds=max(0.1, float(os.getenv("PUNTY_SCHEDULER_POLL_SECONDS", "1"))),
        scheduler_batch_size=max(1, int(os.getenv("PUNTY_SCHEDULER_BATCH_SIZE", "25"))),
        scheduler_claim_lease_seconds=max(
            1.0, float(os.getenv("PUNTY_SCHEDULER_CLAIM_LEASE_SECONDS", "300"))
        ),
    )
    settings.ensure_directories()
    return settings
