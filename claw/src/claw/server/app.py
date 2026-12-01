import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from fastapi import Depends, FastAPI

from claw.agent.registry import AgentRegistry
from claw.agent.router import RouterAgent
from claw.config import redis_password, settings
from claw.db.pool import create_pool
from claw.llm.client import OllamaClient
from claw.memory.embeddings import EmbeddingClient
from claw.memory.manager import MemoryManager
from claw.messaging.bus import MessageBus
from claw.observe import Observer
from claw.scheduler import run_scheduler
from claw.server.auth import verify_api_key
from claw.telemetry import init_telemetry, instrument_fastapi, instrument_httpx
from claw.tools.agent import AgentTool
from claw.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # OpenTelemetry (before anything else so spans capture startup)
    init_telemetry(
        service_name="claw",
        endpoint=settings.otel_endpoint,
        enabled=settings.otel_enabled,
    )
    instrument_httpx()

    # Startup
    pool = await create_pool(settings.database_url)
    redis = aioredis.from_url(settings.redis_url, password=redis_password())
    llm = OllamaClient(settings.ollama_url)
    bus = MessageBus(redis)
    observer = Observer(redis_client=redis)

    # Memory system
    embeddings = EmbeddingClient(
        base_url=settings.ollama_url, model=settings.embedding_model
    )
    memory = MemoryManager(pool, embeddings)

    # Global tool registry (non-workspace tools only)
    tool_registry = ToolRegistry()

    registry = AgentRegistry(pool, settings.agents_dir, settings.workspaces_dir)
    await registry.load_all()
    logger.info("Loaded agents: %s", registry.list_ids())

    # Agent delegation tool
    tool_registry.register(
        AgentTool(
            registry,
            llm,
            pool,
            tool_registry,
            workspaces_dir=settings.workspaces_dir,
            observer=observer,
        )
    )

    # MCP client — connect to configured external MCP servers
    mcp_manager = None
    try:
        from claw.mcp.client import MCPClientManager
        from claw.mcp.config import load_mcp_configs

        configs = load_mcp_configs(settings.mcp_config_path)
        if configs:
            mcp_manager = MCPClientManager()
            for config in configs:
                try:
                    tools = await mcp_manager.connect(config)
                    for tool in tools:
                        tool_registry.register(tool)
                    logger.info("MCP server '%s': %d tools registered", config.name, len(tools))
                except Exception:
                    logger.exception("Failed to connect to MCP server '%s'", config.name)
    except Exception:
        logger.exception("MCP client initialization failed")

    router_agent = RouterAgent(
        registry,
        llm,
        pool,
        tool_registry,
        workspaces_dir=settings.workspaces_dir,
        observer=observer,
        memory=memory,
        redis=redis,
    )

    app.state.pool = pool
    app.state.redis = redis
    app.state.llm = llm
    app.state.bus = bus
    app.state.observer = observer
    app.state.registry = registry
    app.state.router_agent = router_agent
    app.state.tool_registry = tool_registry
    app.state.memory = memory
    app.state.embeddings = embeddings

    # Start Telegram bot if token is configured
    tg_app = None
    if settings.telegram_token:
        try:
            from claw.telegram.bot import create_telegram_app

            tg_app = create_telegram_app(settings.telegram_token, router_agent, pool)
            await tg_app.initialize()
            await tg_app.start()
            await tg_app.updater.start_polling()
            logger.info("Telegram bot started")
        except Exception:
            logger.exception("Failed to start Telegram bot")
            tg_app = None

    # Start cron scheduler
    scheduler_task = asyncio.create_task(run_scheduler(pool, router_agent))

    yield

    # Shutdown
    scheduler_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await scheduler_task

    if tg_app:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()

    if mcp_manager:
        await mcp_manager.disconnect_all()

    await embeddings.close()
    await llm.close()
    await redis.aclose()
    await pool.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title="claw",
        lifespan=lifespan,
        dependencies=[Depends(verify_api_key)],
    )

    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    instrument_fastapi(app)

    from claw.server.routes import activity, agents, approvals, chat, conversations, cost, cron, health, memory, search, sessions, topology, workspace

    app.include_router(health.router)
    app.include_router(chat.router, prefix="/chat", tags=["chat"])
    app.include_router(agents.router, tags=["agents"])
    app.include_router(activity.router, tags=["activity"])
    app.include_router(conversations.router, tags=["conversations"])
    app.include_router(cost.router)
    app.include_router(cron.router, tags=["cron"])
    app.include_router(memory.router, tags=["memory"])
    app.include_router(workspace.router, tags=["workspace"])
    app.include_router(approvals.router, tags=["approvals"])
    app.include_router(topology.router)
    app.include_router(search.router)
    app.include_router(sessions.router)

    return app


app = create_app()
