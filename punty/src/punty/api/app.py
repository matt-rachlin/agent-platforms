from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from punty.agents.factory import AgentFactory
from punty.agents.registry import AgentRegistry
from punty.api.auth import (
    OperatorAuth,
    require_operator,
)
from punty.api.auth import (
    router as auth_router,
)
from punty.api.guards import BodySizeLimitMiddleware, RateLimitMiddleware
from punty.api.routers.core import router as core_router
from punty.api.routers.hooks import router as hooks_router
from punty.api.routers.pty import router as pty_router
from punty.api.routers.pty import websocket_router as pty_websocket_router
from punty.api.routers.skills import router as skills_router
from punty.api.routers.tools_admin import router as tools_admin_router
from punty.api.routers.workspace_files import router as workspace_files_router
from punty.api.routers.workspace_git import router as workspace_git_router
from punty.app_state import AppState
from punty.artifacts.store import ArtifactStore
from punty.config import Settings, get_settings
from punty.context.engine import ContextEngine
from punty.control.service import ControlService
from punty.domain import EVENT_SNAPSHOT_HEADERS, ProblemDetails
from punty.errors import PuntyError
from punty.events.hub import EventHub
from punty.events.journal import EventJournal
from punty.events.vocabulary import EventVocabulary
from punty.execution.backends.connector import ConnectorExecutor
from punty.execution.backends.local_dev import LocalDevExecutor
from punty.execution.backends.native import NativeToolExecutor
from punty.execution.backends.podman import PodmanExecutor
from punty.execution.manager import ExecutionManager
from punty.execution.pty import PtyLimits, PtySessionManager
from punty.hooks.builtins import (
    WORKSPACE_TRUST_GATE_ID,
    workspace_trust_gate_manifest,
)
from punty.hooks.compiler import HookCompiler
from punty.hooks.executors import (
    BrokeredHookRunner,
    BuiltinHookExecutor,
    IsolatedHookExecutor,
)
from punty.hooks.models import ExecutionMode, HookInvocationContext, HookResult
from punty.hooks.pinning import pin_workspace_handler
from punty.hooks.repository import HookRepository
from punty.hooks.service import HookService
from punty.ids import new_id
from punty.integrations.external_adapters import external_handlers
from punty.integrations.nats import NatsOutboxRelay
from punty.memory.lance import LanceMemoryIndex
from punty.memory.store import MemoryStore
from punty.messaging.service import AgentMessageBus
from punty.models.base import ModelCatalogEntry
from punty.models.budget import resolve_context_budget
from punty.models.discovery import apply_context_window, probe_ollama_context_window
from punty.models.gateway import ModelGateway
from punty.models.leases import LeaseMode, LeaseSettings, nvidia_smi_probe
from punty.models.providers.fake import FakeModelProvider
from punty.models.providers.langchain_chat import (
    LangChainChatProvider,
    provider_credential_configured,
)
from punty.models.providers.ollama import OllamaProvider, is_cloud_alias
from punty.models.providers.openai_compatible import (
    OpenAICompatibleProvider,
    endpoint_class,
)
from punty.models.reasoning import (
    langchain_profile_reasoning_metadata,
    ollama_reasoning_metadata,
)
from punty.models.redaction import install_redacting_log_filter
from punty.observability import bound_correlation, configure_logging
from punty.policy.engine import PolicyEngine
from punty.policy.models import GrantSet
from punty.runtime import RuntimeAdapter
from punty.runtime.demo import DemoRuntime
from punty.runtime.plan import TeamPlanner
from punty.scheduling.runner import ScheduleRunner
from punty.scheduling.service import ScheduleService
from punty.skills.composition import build_skill_platform
from punty.store.base import SqlStore
from punty.store.executor import configure_store_executor, shutdown_store_executor
from punty.store.factory import create_store
from punty.store.projector import ReadModelProjectorService
from punty.system.sandbox_probe import require_sandbox
from punty.tools.broker import ToolBroker
from punty.tools.builtins import builtin_tools
from punty.tools.connectors import ConnectorHandler
from punty.tools.external_catalog import external_tools
from punty.tools.platform import ToolPlatformService
from punty.tools.registry import ToolRegistry
from punty.tools.vault import SecretVault
from punty.workspace.git_models import GitActor, GitActorRole
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager

#: Stable machine-readable codes for transport-level refusals, so a client can branch
#: on ``code`` for both domain and HTTP errors.
_PROBLEM_CODES = {
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "content_too_large",
    429: "rate_limited",
    503: "unavailable",
    504: "upstream_timeout",
}

logger = logging.getLogger(__name__)

CORRELATION_HEADER = "X-Punty-Correlation-Id"


def _contained_static_file(static_root: Path, requested_path: str) -> Path | None:
    """Resolve a SPA asset only when its real target remains below the static root."""

    root = static_root.resolve()
    candidate = (root / requested_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def langgraph_runtime_available() -> bool:
    """Whether the optional LangGraph runtime path can be mounted on this install."""
    from punty.runtime.checkpoints import CheckpointBackend
    from punty.runtime.langgraph_adapter import LangGraphRuntimeAdapter

    return LangGraphRuntimeAdapter.available() and CheckpointBackend.available()


def build_runtime(
    settings: Settings,
    *,
    store: SqlStore,
    journal: EventJournal,
    factory: AgentFactory,
    registry: AgentRegistry,
    policy: PolicyEngine,
    context: ContextEngine,
    models: ModelGateway,
    tools: ToolBroker,
    messaging: AgentMessageBus,
    artifacts: ArtifactStore,
    operator_grants: GrantSet | None = None,
) -> RuntimeAdapter:
    """Mount the runtime named by ``PUNTY_RUNTIME``.

    ``demo`` is the default and never imports LangGraph. ``langgraph`` is an explicit
    opt-in and fails loudly rather than silently degrading to the demo path, so an
    operator who asked for the production runtime never gets the fixture by accident.
    """
    if settings.runtime == "demo":
        return DemoRuntime(
            store,
            journal,
            factory,
            context,
            models,
            tools,
            messaging,
            artifacts,
            operator_grants,
        )
    if settings.runtime != "langgraph":
        raise RuntimeError(
            f"Unknown PUNTY_RUNTIME {settings.runtime!r}; expected 'demo' or 'langgraph'."
        )
    if not langgraph_runtime_available():
        raise RuntimeError(
            "PUNTY_RUNTIME=langgraph requires the 'agents' optional dependency group "
            "(langgraph, langgraph-checkpoint-sqlite)."
        )
    from punty.runtime.checkpoints import CheckpointBackend
    from punty.runtime.graph_runtime import LangGraphRuntime

    return LangGraphRuntime(
        store,
        journal,
        factory,
        registry,
        policy,
        context,
        models,
        tools,
        messaging,
        CheckpointBackend(store),
        artifacts,
        planner=team_planner(settings),
        operator_grants=operator_grants,
    )


def team_planner(settings: Settings) -> TeamPlanner:
    """Resolve ``PUNTY_TEAM_PLANNER`` to the planner the root graph compiles.

    ``none`` (the default) leaves ``default_team_plan`` in place, which the runtime
    treats as "no configured planner": ordinary execute turns are answered by the
    root agent and any team is created by its own ``agent.spawn`` calls. Only an
    explicitly configured planner makes the durable plan/fan-out/review/finish graph
    the live path for a new turn.
    """
    from punty.runtime.plan import default_team_plan

    choice = settings.team_planner
    if choice in {"", "none", "off", "disabled"}:
        return default_team_plan
    if choice in {"default_team", "default"}:
        # A distinct function object: ``LangGraphRuntime`` discriminates on identity,
        # so wrapping is what turns the graph path on.
        def configured_default_team(run: Any, goal: str) -> Any:
            return default_team_plan(run, goal)

        return cast(TeamPlanner, configured_default_team)
    raise RuntimeError(
        f"Unknown PUNTY_TEAM_PLANNER {settings.team_planner!r}; expected 'none' or 'default_team'."
    )


def build_state() -> AppState:
    settings = get_settings()
    store = create_store(settings)
    vocabulary = EventVocabulary(settings.schema_dir / "event-vocabulary.json")
    hub = EventHub()
    journal = EventJournal(store, vocabulary, hub)
    hook_compiler = HookCompiler()
    hook_repository = HookRepository(store, hook_compiler)
    try:
        hook_repository.get(WORKSPACE_TRUST_GATE_ID)
    except PuntyError as error:
        if error.code != "not_found":
            raise
        trust_manifest, trust_hash = hook_compiler.compile(workspace_trust_gate_manifest())
        hook_repository.create(trust_manifest, trust_hash)
    builtin_hooks = BuiltinHookExecutor()

    def workspace_trust_gate(context: HookInvocationContext) -> HookResult:
        if context.payload.get("decision") != "trust":
            return HookResult(decision="deny", reason="Operator trust confirmation is required")
        return HookResult(
            annotations={"trust_gate": "operator_confirmed"},
            evidence_refs=[str(item) for item in context.payload.get("evidence_refs", [])],
        )

    builtin_hooks.register("harness.hooks.workspace_trust", workspace_trust_gate)
    hooks = HookService(
        store,
        journal,
        hook_repository,
        hook_compiler,
        builtin_executor=builtin_hooks,
    )
    workspace = WorkspaceManager(
        settings.workspace_root,
        (*settings.workspace_allowed_roots, settings.git_worktree_root),
        hooks=hooks,
    )
    hooks.bind_handler_pinner(
        lambda manifest, workspace_id: pin_workspace_handler(
            store,
            manifest,
            workspace_id,
        )
    )
    git = GitWorkspaceService(
        store=store,
        workspace_manager=workspace,
        worktree_root=settings.git_worktree_root,
        event_sink=journal,
    )
    artifacts = ArtifactStore(settings.artifact_root, store)
    memory_index = LanceMemoryIndex(settings.lancedb_uri)
    memory = MemoryStore(store, memory_index, hooks=hooks, journal=journal)
    nats = NatsOutboxRelay(store, settings.nats_url)
    messaging = AgentMessageBus(store, journal)
    context = ContextEngine(store, journal, memory, workspace, hooks=hooks)
    tool_registry = ToolRegistry()
    tool_registry.register_many([*builtin_tools(), *external_tools()])
    tool_platform = ToolPlatformService(
        store,
        tool_registry,
        SecretVault.from_environment_or_file(settings.data_dir / "tool-secrets.key"),
    )
    connector_handlers = external_handlers()
    for adapter_name, handler in connector_handlers.items():
        tool_platform.register_handler(adapter_name, cast(ConnectorHandler, handler))
    database_handler = connector_handlers.get("development.database")
    database_health = getattr(database_handler, "health", None)
    if callable(database_health):
        tool_platform.register_connection_health("postgres", database_health)
        tool_platform.register_connection_health("postgresql", database_health)
    tool_platform.hydrate_registry()
    connections = store.list_tool_connections()
    global_ceiling = GrantSet(
        tools={
            tool.name
            for tool in tool_registry.list()
            if tool.enabled and tool.metadata.get("platform_internal") is not True
        },
        mcp_servers={server.id for server in store.list_mcp_servers() if server.enabled},
        api_scopes={scope for item in connections if item.enabled for scope in item.scopes},
        connection_ids={item.id for item in connections if item.enabled},
        max_side_effect="destructive",
        allow_network=True,
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=32,
    )
    tool_platform.bind_global_ceiling(global_ceiling)
    policy = PolicyEngine(global_ceiling)
    agent_registry = AgentRegistry(store, settings.schema_dir)
    agent_factory = AgentFactory(
        store,
        agent_registry,
        policy,
        journal,
        workspace,
        git,
        hooks=hooks,
    )
    # Credentials must not reach logs. The filter is installed on the root logger's
    # handlers before any provider adapter exists, so an adapter cannot log ahead of it.
    install_redacting_log_filter()
    lease_manager = LeaseSettings(
        enabled=settings.gpu_lease_enabled,
        max_concurrent=settings.gpu_lease_max_concurrent,
        vram_budget_mib=settings.gpu_lease_vram_budget_mib,
        headroom_mib=settings.gpu_lease_headroom_mib,
        default_model_vram_mib=settings.gpu_lease_default_model_vram_mib,
        mode=LeaseMode(settings.gpu_lease_mode)
        if settings.gpu_lease_mode in tuple(LeaseMode)
        else LeaseMode.REFUSE,
        queue_timeout_seconds=settings.gpu_lease_queue_timeout_seconds,
    ).build(probe=nvidia_smi_probe if settings.gpu_lease_enabled else None)
    models = ModelGateway(store, journal, leases=lease_manager, hooks=hooks)
    models.register_provider(FakeModelProvider())
    # Registering the hosted OpenAI adapter makes /models/health probe api.openai.com on
    # every call. Its catalog entry is disabled until an operator configures a model, so
    # the probe could only ever leave the host to learn nothing. Register it once there
    # is a credential to authenticate with.
    if os.getenv("OPENAI_API_KEY"):
        models.register_provider(
            OpenAICompatibleProvider("openai-compatible", settings.openai_base_url)
        )
    models.register_provider(
        OpenAICompatibleProvider(
            "openai-compatible-local",
            settings.openai_compatible_base_url,
            settings.openai_compatible_api_key_env,
        )
    )
    models.register_provider(OllamaProvider(settings.ollama_base_url))
    models.register_provider(
        OllamaProvider("https://ollama.com", name="ollama-cloud", api_key_env="OLLAMA_API_KEY")
    )
    models.register_provider(
        OpenAICompatibleProvider("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY")
    )
    if os.getenv("OPENAI_API_KEY"):
        models.register_provider(OpenAICompatibleProvider("openai", settings.openai_base_url))
    for provider_name in ("anthropic", "openai", "google_genai", "bedrock_converse"):
        provider = LangChainChatProvider(provider_name)
        # A dependency install must not silently change which implementation owns an
        # existing provider ID. The direct OpenAI-wire adapter wins when configured.
        if provider.available and provider_name not in models.providers:
            models.register_provider(provider)
    models.register_model(
        ModelCatalogEntry(
            provider="fake",
            model="demo-reasoning",
            profiles={
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
                "logical/general",
            },
            capabilities={"tools", "structured_output"},
            context_tokens=128_000,
            local=True,
            enabled=settings.fake_model_enabled,
            priority=1,
            metadata={"vram_mib": 0, "privacy_class": "restricted", "accelerator": "none"},
        )
    )
    if settings.ollama_model:
        ollama_reasoning = (
            ollama_reasoning_metadata(settings.ollama_model, native_capabilities={"thinking"})
            if settings.ollama_model.lower().rsplit("/", 1)[-1].startswith("gpt-oss")
            else {}
        )
        # A loopback daemon serves hosted aliases too. Configuring one here must not
        # advertise on-host inference: it may not claim the local-private profile,
        # the local flag, or the restricted privacy class.
        on_host_ollama = not is_cloud_alias(settings.ollama_model)
        models.register_model(
            ModelCatalogEntry(
                provider="ollama",
                model=settings.ollama_model,
                profiles={
                    "logical/general",
                    "logical/reasoning-large",
                    "logical/reasoning-medium",
                    "logical/coding-large",
                    *({"logical/local-private"} if on_host_ollama else set()),
                },
                capabilities={
                    "tools",
                    "structured_output",
                    *({"reasoning"} if ollama_reasoning else set()),
                },
                context_tokens=32_000,
                local=on_host_ollama,
                priority=10,
                metadata={
                    "vram_mib": settings.ollama_model_vram_mib,
                    "privacy_class": "restricted" if on_host_ollama else "workspace",
                    "endpoint_class": "loopback",
                    **ollama_reasoning,
                },
            )
        )
    models.register_model(
        ModelCatalogEntry(
            provider="openai-compatible",
            model="configured-by-operator",
            profiles={"logical/reasoning-large", "logical/general"},
            capabilities={"tools", "structured_output"},
            context_tokens=128_000,
            local=False,
            enabled=False,
            priority=20,
        )
    )
    if settings.openai_compatible_model:
        # `local=False` is deliberate even when the endpoint is on loopback: the
        # gateway must treat an OpenAI-wire route as remote-shaped for policy
        # purposes. The measured endpoint class is recorded separately so the route
        # explanation states where the traffic actually went.
        compatible_endpoint_class = endpoint_class(settings.openai_compatible_base_url)
        models.register_model(
            ModelCatalogEntry(
                provider="openai-compatible-local",
                model=settings.openai_compatible_model,
                profiles={"logical/reasoning-large", "logical/general"},
                capabilities={"tools", "structured_output"},
                context_tokens=32_000,
                local=False,
                enabled=True,
                priority=25,
                metadata={
                    "endpoint_class": compatible_endpoint_class,
                    "privacy_class": "sensitive"
                    if compatible_endpoint_class == "loopback"
                    else "workspace",
                    "base_url": settings.openai_compatible_base_url,
                },
            )
        )
    configured_cloud = [
        ("anthropic", settings.anthropic_model, "logical/reasoning-large"),
        ("openai", settings.openai_model, "logical/reasoning-large"),
        ("google_genai", settings.google_model, "logical/general"),
        ("bedrock_converse", settings.bedrock_model, "logical/reasoning-large"),
    ]
    for provider_name, model_name, profile in configured_cloud:
        if model_name:
            reasoning_metadata = langchain_profile_reasoning_metadata(provider_name, model_name)
            metadata: dict[str, Any] = {
                "configured_from_environment": True,
                **reasoning_metadata,
            }
            if provider_name == "bedrock_converse":
                region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
                if region:
                    metadata["model_kwargs"] = {"region_name": region}
            models.register_model(
                ModelCatalogEntry(
                    provider=provider_name,
                    model=model_name,
                    profiles={profile, "logical/general"},
                    capabilities={
                        "tools",
                        "structured_output",
                        *({"reasoning"} if reasoning_metadata else set()),
                    },
                    context_tokens=128_000,
                    local=False,
                    enabled=provider_name in models.providers,
                    priority=10,
                    metadata=metadata,
                )
            )
    operator_catalog = settings.data_dir / "model-catalog.json"
    if operator_catalog.exists():
        try:
            for saved_entry in json.loads(operator_catalog.read_text(encoding="utf-8")):
                entry = ModelCatalogEntry.model_validate(saved_entry)
                if entry.provider in {"ollama", "ollama-cloud"}:
                    # A mutable Ollama tag may now point at different model facts.
                    # Hide persisted reasoning controls until this startup's /api/show
                    # refresh re-proves them.
                    entry = entry.model_copy(
                        update={
                            "capabilities": set(entry.capabilities) - {"reasoning"},
                            "metadata": {
                                key: value
                                for key, value in entry.metadata.items()
                                if not key.startswith("reasoning_")
                            },
                        }
                    )
                requires_api_key = entry.provider in {
                    "ollama-cloud",
                    "openrouter",
                    "openai",
                    "anthropic",
                    "google_genai",
                }
                configured = (
                    provider_credential_configured(entry.provider)
                    if entry.provider in {"openai", "anthropic", "google_genai"}
                    else bool(
                        os.getenv(
                            {
                                "ollama-cloud": "OLLAMA_API_KEY",
                                "openrouter": "OPENROUTER_API_KEY",
                            }.get(entry.provider, "")
                        )
                    )
                )
                if requires_api_key and not configured:
                    entry = entry.model_copy(update={"enabled": False, "healthy": False})
                if entry.provider in models.providers:
                    models.register_model(entry)
        except (OSError, ValueError, TypeError):
            logging.getLogger(__name__).warning("Ignoring invalid operator model catalog")
    # Backstop for any caller that assembles context without resolving a budget of its
    # own: the window still comes from a real catalog entry rather than a constant.
    context.bind_budget_resolver(lambda profile: resolve_context_budget(models, profile=profile))
    execution = ExecutionManager(store, journal, hooks=hooks)
    execution.register_backend(
        LocalDevExecutor(
            settings.local_executor_enabled and settings.mode != "production",
            settings.local_executor_max_seconds,
        )
    )
    # An operator who asked for the sandboxed executor never silently gets a weaker one.
    # The probe starts real containers and reads the cgroup ceilings back from inside
    # them, because a host that accepts --memory/--cpus/--pids-limit and then ignores
    # them (a nested container with a read-only cgroup tree) would otherwise let every
    # ExecutionEnvelope advertise limits that do not exist. Same rule as build_runtime:
    # refuse to start rather than degrade. See ADR-020.
    if settings.podman_executor_enabled:
        require_sandbox(settings.podman_image, settings.podman_user)
    execution.register_backend(
        PodmanExecutor(
            settings.podman_executor_enabled,
            settings.podman_image,
            settings.podman_user,
            allowed_mount_roots=(
                settings.workspace_root,
                settings.artifact_root,
                settings.git_worktree_root,
            ),
        )
    )
    native_executor = NativeToolExecutor(
        store,
        workspace,
        memory,
        agent_registry,
        agent_factory,
        git=git,
        hooks=hooks,
        # API-host execution is a conspicuous operator escape hatch, never implied by
        # demo mode and never present in built-in agent grants.
        allow_development_host_execution=os.getenv("PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION", "false")
        .strip()
        .lower()
        in {"1", "true", "yes", "on"},
        allow_container_control=settings.podman_executor_enabled,
    )
    execution.register_backend(native_executor)
    execution.register_backend(ConnectorExecutor(tool_registry, tool_platform))
    # LocalDevExecutor remains useful for direct developer diagnostics, but it is not
    # an isolation boundary and must never receive a model-authored tool envelope.
    sandbox_backend = "podman"
    tool_broker = ToolBroker(
        store,
        journal,
        tool_registry,
        policy,
        execution,
        sandbox_backend=sandbox_backend,
        platform=tool_platform,
        hooks=hooks,
    )
    hooks.bind_executor(
        ExecutionMode.SANDBOXED,
        IsolatedHookExecutor(BrokeredHookRunner(tool_broker)),
    )
    hooks.bind_capability_provider(
        lambda context: (
            tool_broker.current_agent_grants(context.agent_instance_id).tools
            if context.agent_instance_id is not None
            else set()
        )
    )
    runtime = build_runtime(
        settings,
        store=store,
        journal=journal,
        factory=agent_factory,
        registry=agent_registry,
        policy=policy,
        context=context,
        models=models,
        tools=tool_broker,
        messaging=messaging,
        artifacts=artifacts,
        operator_grants=global_ceiling,
    )

    async def dispatch_tool_continuation(invocation: Any) -> None:
        # Await processing instead of merely scheduling an in-memory task. The
        # invocation row remains a leased durable inbox until the review turn
        # completes. Once dispatch has begun, an expired lease is quarantined as
        # indeterminate and is never replayed automatically: repeating an external
        # write is less safe than requiring explicit operator reconciliation.
        await runtime.process_message(
            invocation.run_id,
            "Continue the interrupted review from governed tool result reference "
            f"tool_invocation:{invocation.id}. Summarize its terminal outcome. "
            "Do not repeat the write or destructive action.",
            "review",
            addressed_agent_id=invocation.agent_instance_id,
            continuation_id=f"turn_{invocation.id}",
        )

    tool_broker.bind_continuation_dispatcher(dispatch_tool_continuation)
    skill_platform = build_skill_platform(
        store=store,
        journal=journal,
        policy=policy,
        hooks=hooks,
        agents=agent_registry,
        factory=agent_factory,
        models=models,
        runtime=runtime,
        tool_broker=tool_broker,
        global_ceiling=global_ceiling,
    )
    control = ControlService(store, journal, runtime, agent_registry, workspace, hooks, git)
    control.bind_approval_continuation("tool", tool_broker.resume_by_approval)
    control.bind_approval_continuation("hook", hooks.resume_command_approval)
    control.bind_approval_continuation("skill", skill_platform.resolve_approval)
    native_executor.bind_control_service(control)
    schedules = ScheduleService(store, journal, control, agent_registry, models)
    native_executor.bind_schedule_service(schedules)
    scheduler = ScheduleRunner(
        store,
        schedules,
        enabled=settings.scheduler_enabled,
        poll_seconds=settings.scheduler_poll_seconds,
        batch_size=settings.scheduler_batch_size,
        claim_lease_seconds=settings.scheduler_claim_lease_seconds,
    )
    return AppState(
        settings=settings,
        store=store,
        vocabulary=vocabulary,
        hub=hub,
        journal=journal,
        hooks=hooks,
        workspace=workspace,
        git=git,
        artifacts=artifacts,
        memory=memory,
        memory_index=memory_index,
        nats=nats,
        messaging=messaging,
        context=context,
        policy=policy,
        agent_registry=agent_registry,
        agent_factory=agent_factory,
        models=models,
        tool_registry=tool_registry,
        tool_platform=tool_platform,
        execution=execution,
        tool_broker=tool_broker,
        runtime=runtime,
        skill_platform=skill_platform,
        control=control,
        schedules=schedules,
        scheduler=scheduler,
    )


async def refresh_ollama_model_capabilities(app_state: AppState) -> None:
    """Enrich configured/persisted Ollama routes from authoritative ``/api/show``.

    Startup configuration only names a model ID; it cannot truthfully infer whether
    that concrete tag supports boolean thinking or levels.  A failed local/cloud
    probe leaves the existing route usable and simply keeps the control unavailable.
    """

    changed = False

    async def refresh(entry: ModelCatalogEntry) -> None:
        nonlocal changed
        provider = app_state.models.providers.get(entry.provider)
        if not isinstance(provider, OllamaProvider):
            return
        try:
            details = await provider.show_model(entry.model, timeout_seconds=5.0)
        except Exception:  # noqa: BLE001 - optional discovery must not block startup
            return
        reasoning_metadata = ollama_reasoning_metadata(
            entry.model, native_capabilities=details.get("capabilities") or []
        )
        capabilities = set(entry.capabilities)
        metadata = {
            key: value for key, value in entry.metadata.items() if not key.startswith("reasoning_")
        }
        if reasoning_metadata:
            capabilities.add("reasoning")
            metadata.update(reasoning_metadata)
        else:
            capabilities.discard("reasoning")
        updated = entry.model_copy(update={"capabilities": capabilities, "metadata": metadata})
        # The window is re-proved on every start for the same reason the reasoning
        # controls are: the tag is mutable. Only ``/api/show`` runs here — measuring the
        # slot divisor costs an inference call, which startup must not spend. The
        # divisor carries over from whatever the route already knows, and the gateway
        # corrects it from observed usage if it turns out to be wrong.
        with contextlib.suppress(Exception):
            updated = apply_context_window(
                updated,
                await probe_ollama_context_window(
                    provider, entry.model, measure_slots=False, known_slots=entry.context_slots
                ),
            )
        if updated != entry:
            app_state.models.register_model(updated)
            changed = True

    await asyncio.gather(
        *(
            refresh(entry)
            for entry in app_state.models.list_catalog()
            if entry.provider in {"ollama", "ollama-cloud"}
        )
    )
    if changed:
        catalog_path = app_state.settings.data_dir / "model-catalog.json"
        saved = [
            entry.model_dump(mode="json")
            for entry in app_state.models.list_catalog()
            if entry.metadata.get("operator_registered")
        ]
        catalog_path.write_text(json.dumps(saved, indent=2, sort_keys=True), encoding="utf-8")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # First statement in the process's life: everything below this line logs, and
    # until it runs those records go to an unconfigured root logger.
    configure_logging(get_settings().log_level)
    # Sized to the database pool: a store thread beyond that count can only queue
    # on a connection, so extra workers buy latency rather than throughput.
    configure_store_executor(get_settings().store_pool_size)
    logger = logging.getLogger(__name__)
    logger.info(
        "control plane starting",
        extra={
            "version": app.version,
            # Sessions and the event hub are process-local; running more than one
            # replica against the same clients silently breaks both.
            "single_instance": True,
        },
    )
    app.state.harness = build_state()
    app.state.harness.control.ensure_trusted_git_repositories()
    await app.state.harness.hub.drain_observers()
    await app.state.harness.hooks.recover_event_observers()
    app.state.harness.git.recover_all(
        actor=GitActor(role=GitActorRole.SYSTEM, actor_id="startup_recovery")
    )
    await app.state.harness.control.recover_approval_continuations()
    await app.state.harness.tool_broker.recover()
    await refresh_ollama_model_capabilities(app.state.harness)
    await app.state.harness.nats.start()
    # The read models are a projection of the canonical journal, so the projector
    # has to run for the whole life of the service. It consumes its own outbox
    # delivery rows under a lease, independently of the NATS relay above.
    app.state.projector = ReadModelProjectorService(app.state.harness.store)
    await app.state.projector.start()
    # Interactive managed shells. The manager holds live container sessions, so it is
    # created per running application and torn down with it; it is not part of AppState.
    app.state.pty = PtySessionManager(
        store=app.state.harness.store,
        journal=app.state.harness.journal,
        backend=cast(PodmanExecutor, app.state.harness.execution.backends["podman"]),
        authorize_workspace_root=app.state.harness.workspace.authorize_workspace_root,
        limits=PtyLimits.from_env(),
    )
    if app.state.harness.settings.demo_seed:
        await app.state.harness.control.seed_demo()
    app.state.harness.scheduler.start()
    try:
        yield
    finally:
        # Each step is isolated. As a bare sequence of awaits, the first teardown to
        # raise skipped every later one: a NatsOutboxRelay.close() that failed
        # because the database had already gone away took the runtime drain with it,
        # abandoning in-flight runs with no terminal event — the exact failure the
        # drain exists to prevent — and left the store executor's worker threads
        # holding open transactions. Failures are collected, logged with the step
        # that produced them, and re-raised together once the sequence has finished,
        # so a broken teardown is loud without being able to truncate the rest.
        failures: list[Exception] = []

        async def teardown(label: str, step: Callable[[], Awaitable[Any]] | None) -> None:
            if step is None:
                return
            try:
                await step()
            except Exception as error:  # noqa: BLE001 - one bad step must not skip the rest
                failures.append(error)
                logger.exception("teardown step failed", extra={"teardown_step": label})

        try:
            # Before anything else: an interactive session owns a live container, and
            # a shutdown that left one running would be exactly the orphan this
            # feature must never create. Read defensively so a startup that failed
            # earlier still reports its own error rather than an AttributeError here.
            pty_sessions = getattr(app.state, "pty", None)
            if pty_sessions is not None:
                await teardown("pty", lambda: pty_sessions.close_all("server_shutdown"))
            await teardown("scheduler", app.state.harness.scheduler.close)
            projector = getattr(app.state, "projector", None)
            if projector is not None:
                await teardown("projector", projector.close)
            await teardown("nats", app.state.harness.nats.close)
            # Drain in-flight runs before the loop goes away. Without this the
            # runtime's tasks are abandoned by process exit: no terminal event, no
            # checkpoint flush, and the run is left ``running`` in the journal.
            close = getattr(app.state.harness.runtime, "close", None)
            await teardown("runtime", close if callable(close) else None)
            # Publication is closed before Hook work so no new event observer can race
            # the final Hook drain. Both ports cancel only overdue observer work.
            await teardown("event_observers", app.state.harness.hub.close_observers)
            await teardown("hooks", app.state.harness.hooks.close)
        finally:
            # Last and unconditional: a store call in flight holds a connection and
            # usually an open transaction, so the worker threads are joined rather
            # than dropped no matter what failed above.
            #
            # Collected like every other step rather than left to raise. This is the
            # last statement of a `finally`, so an exception escaping it aborts the
            # block and skips the `raise ExceptionGroup` below -- the shutdown would
            # then report only "the pool would not join" and say nothing about the
            # runtime drain or the NATS close that had already failed. `join(wait=True)`
            # on a worker still inside a store call is exactly the step most likely
            # to raise or hang in the failure modes that get here.
            try:
                shutdown_store_executor()
            except Exception as error:  # noqa: BLE001 - collected below, not swallowed
                failures.append(error)
                logger.exception("teardown step failed", extra={"teardown_step": "store_executor"})
        if failures:
            raise ExceptionGroup("control plane teardown failed", failures)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Punty API",
        version="0.1.0",
        description="Authority, event, agent, model, tool, and execution APIs for Punty.",
        lifespan=lifespan,
    )
    app.state.operator_auth = OperatorAuth.build(
        enabled=settings.auth_required,
        host=settings.host,
        public_base_url=settings.public_base_url,
        data_dir=settings.data_dir,
        configured_token=settings.operator_token,
        session_ttl_seconds=settings.session_ttl_seconds,
        cors_origins=settings.cors_origins,
    )
    # Ordering note: add_middleware wraps outermost-last, so these are declared
    # before CORS and therefore run *outside* it. A refusal that never reaches the
    # application still needs CORS headers to be readable by a browser client, which
    # is why CORS remains the outermost layer.
    # The limiter keys on the session cookie only when the cookie names a session
    # this process actually issued. Without the resolver every forged cookie value
    # minted its own full-burst bucket, so any unauthenticated client bypassed the
    # limit entirely. ``operator_auth`` is captured directly rather than read off
    # ``app.state`` per request because the middleware runs outside the request
    # scope and must not depend on route wiring.
    operator_auth = app.state.operator_auth

    def _session_is_live(session_id: str) -> bool:
        return operator_auth.get_session(session_id) is not None

    app.add_middleware(
        RateLimitMiddleware,
        requests_per_second=settings.rate_limit_rps,
        burst=settings.rate_limit_burst,
        session_lookup=_session_is_live,
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # Snapshot pagination state travels in headers; without this a browser client
        # cannot read them and truncation becomes silent again.
        expose_headers=[*EVENT_SNAPSHOT_HEADERS, CORRELATION_HEADER],
    )

    @app.middleware("http")
    async def correlate(request: Request, call_next: Any) -> Response:
        """Give every request an id that appears on all of its log records.

        An operator reporting "this failed at 14:02" can hand back the header and
        get exactly the lines that belong to it. An inbound value is honoured so a
        correlation id survives a proxy hop, but it is length-capped and stripped
        of control characters: it is attacker-controlled and ends up in log lines.
        """

        supplied = (request.headers.get(CORRELATION_HEADER) or "").strip()
        safe = "".join(ch for ch in supplied if ch.isprintable())[:128]
        identifier = safe or new_id("req")
        with bound_correlation(correlation=identifier):
            response: Response = await call_next(request)
        response.headers[CORRELATION_HEADER] = identifier
        return response

    app.include_router(auth_router)
    protected = [Depends(require_operator)]
    app.include_router(core_router, dependencies=protected)
    app.include_router(hooks_router, dependencies=protected)
    app.include_router(skills_router, dependencies=protected)
    app.include_router(tools_admin_router, dependencies=protected)
    app.include_router(workspace_files_router, dependencies=protected)
    app.include_router(workspace_git_router, dependencies=protected)
    app.include_router(pty_router, dependencies=protected)
    # The PTY WebSocket router is mounted without `protected` because `require_operator`
    # declares a `Request` parameter that FastAPI cannot inject into a WebSocket scope:
    # the dependency would raise TypeError rather than authenticate. That route
    # authenticates explicitly against the same OperatorAuth before accepting the
    # handshake, and `tests/test_pty_api.py` asserts both the refusal and that this
    # router carries WebSocket routes only.
    app.include_router(pty_websocket_router)

    @app.exception_handler(PuntyError)
    async def harness_error_handler(request: Request, exc: PuntyError) -> JSONResponse:
        problem = ProblemDetails(
            title=exc.title,
            status=exc.status_code,
            detail=exc.detail,
            code=exc.code,
            instance=str(request.url.path),
            extra=exc.extra,
        )
        return JSONResponse(
            problem.model_dump(mode="json"),
            status_code=exc.status_code,
            media_type="application/problem+json",
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Answer transport-level refusals in the same problem+json shape.

        Authentication (401/403), payload ceilings (413), and upstream Git timeouts
        raised ``HTTPException``, which Starlette renders as a bare ``{"detail": ...}``
        body. Clients get one error contract instead of two; ``detail`` keeps its
        meaning, and response headers such as ``WWW-Authenticate`` are preserved.
        """

        problem = ProblemDetails(
            title=HTTPStatus(exc.status_code).phrase
            if exc.status_code in {status.value for status in HTTPStatus}
            else "Request failed",
            status=exc.status_code,
            detail=exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail),
            code=_PROBLEM_CODES.get(exc.status_code, "request_failed"),
            instance=str(request.url.path),
        )
        return JSONResponse(
            problem.model_dump(mode="json"),
            status_code=exc.status_code,
            headers=exc.headers,
            media_type="application/problem+json",
        )

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
        problem = ProblemDetails(
            title="Invalid request",
            status=422,
            detail=str(exc),
            code="invalid_request",
            instance=str(request.url.path),
        )
        return JSONResponse(
            problem.model_dump(mode="json"), status_code=422, media_type="application/problem+json"
        )

    @app.exception_handler(JsonSchemaValidationError)
    async def tool_schema_validation_handler(
        request: Request, exc: JsonSchemaValidationError
    ) -> JSONResponse:
        # jsonschema's ValidationError derives from Exception, not ValueError, so tool
        # manifest/argument validation escaped every handler and surfaced as an untyped
        # text/plain 500. Schema-invalid arguments are a client error.
        problem = ProblemDetails(
            title="Invalid request",
            status=422,
            detail=exc.message,
            code="invalid_request",
            instance=str(request.url.path),
            extra={"path": [str(part) for part in exc.absolute_path]},
        )
        return JSONResponse(
            problem.model_dump(mode="json"), status_code=422, media_type="application/problem+json"
        )

    @app.exception_handler(FileNotFoundError)
    async def file_not_found_handler(request: Request, exc: FileNotFoundError) -> JSONResponse:
        # A missing file is a client-visible 404, not a server fault. Without this the
        # domain exception escapes to Starlette as an untyped text/plain 500, which
        # both breaks the problem+json contract and hides real faults in the logs.
        problem = ProblemDetails(
            title="Not found",
            status=404,
            detail="The requested path does not exist",
            code="not_found",
            instance=str(request.url.path),
        )
        return JSONResponse(
            problem.model_dump(mode="json"), status_code=404, media_type="application/problem+json"
        )

    @app.exception_handler(NotADirectoryError)
    @app.exception_handler(IsADirectoryError)
    async def directory_kind_handler(request: Request, exc: OSError) -> JSONResponse:
        problem = ProblemDetails(
            title="Invalid path",
            status=422,
            detail="The requested path does not name the expected kind of entry",
            code="invalid_path",
            instance=str(request.url.path),
        )
        return JSONResponse(
            problem.model_dump(mode="json"), status_code=422, media_type="application/problem+json"
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # FastAPI's default handler echoes the rejected `input` verbatim, which reflects
        # submitted secrets (for example a tool-connection secret value or an operator
        # token candidate) straight back to the caller. Report only where the error is
        # and what was wrong with it.
        errors = [
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        problem = ProblemDetails(
            title="Invalid request",
            status=422,
            detail="Request validation failed",
            code="invalid_request",
            instance=str(request.url.path),
            extra={"errors": errors},
        )
        return JSONResponse(
            problem.model_dump(mode="json"), status_code=422, media_type="application/problem+json"
        )

    if settings.static_app_dir.exists():
        static_root = settings.static_app_dir.resolve()
        index_file = _contained_static_file(static_root, "index.html")
        assets = (static_root / "assets").resolve()
        try:
            assets.relative_to(static_root)
            assets_contained = assets.is_dir()
        except ValueError:
            assets_contained = False
        if assets_contained:
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        if index_file is not None:

            @app.get("/", include_in_schema=False)
            async def root() -> FileResponse:
                return FileResponse(index_file)

            @app.get("/{path:path}", include_in_schema=False)
            async def spa_fallback(path: str) -> FileResponse:
                target = _contained_static_file(static_root, path)
                if target is not None:
                    return FileResponse(target)
                return FileResponse(index_file)

    return app
