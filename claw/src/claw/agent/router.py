import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import redis.asyncio as aioredis

from claw.llm.client import OllamaClient
from claw.llm.types import StreamChunk
from claw.memory.manager import MemoryManager
from claw.observe import Observer
from claw.tools.browser import BrowserTool
from claw.tools.filesystem import ListDirTool, ReadFileTool, WriteFileTool
from claw.tools.memory import MemoryTool
from claw.tools.registry import ToolRegistry
from claw.tools.shell import ShellTool

from .registry import AgentRegistry
from .runner import AgentRunner

logger = logging.getLogger(__name__)

DEFAULT_AGENT = "ada"


class RouterAgent:
    def __init__(
        self,
        registry: AgentRegistry,
        llm: OllamaClient,
        pool: asyncpg.Pool,
        tool_registry: ToolRegistry | None = None,
        *,
        workspaces_dir: Path = Path("workspaces"),
        observer: Observer | None = None,
        memory: MemoryManager | None = None,
        redis: aioredis.Redis | None = None,
    ):
        self.registry = registry
        self.llm = llm
        self.pool = pool
        self.global_tools = tool_registry
        self.workspaces_dir = workspaces_dir
        self.observer = observer
        self.memory = memory
        self.redis = redis

    def _build_agent_tools(self, agent_id: str) -> ToolRegistry:
        """Build a per-agent ToolRegistry sandboxed to the agent's workspace."""
        workspace = str(self.workspaces_dir / agent_id)
        reg = ToolRegistry()
        reg.register(ShellTool(working_dir=workspace))
        reg.register(ReadFileTool(root_dir=workspace))
        reg.register(WriteFileTool(root_dir=workspace))
        reg.register(ListDirTool(root_dir=workspace))
        reg.register(BrowserTool(screenshot_dir=workspace))

        # Memory tool (if memory system available)
        if self.memory:
            reg.register(MemoryTool(self.memory, agent_id=agent_id))

        # Add global tools (e.g., delegate)
        if self.global_tools:
            for name in self.global_tools.list_names():
                tool = self.global_tools.get(name)
                if tool and name not in reg.list_names():
                    reg.register(tool)

        return reg

    async def route(
        self,
        user_message: str,
        *,
        agent_id: str | None = None,
        conversation_id: uuid.UUID | None = None,
        source: str = "cli",
        external_id: str | None = None,
        images: list[str] | None = None,
    ) -> tuple[str, uuid.UUID, AsyncIterator[StreamChunk]]:
        agent_id = agent_id or DEFAULT_AGENT

        defn = await self.registry.get(agent_id)
        if defn is None:
            logger.warning("Agent %s not found, falling back to %s", agent_id, DEFAULT_AGENT)
            defn = await self.registry.get(DEFAULT_AGENT)
            if defn is None:
                raise RuntimeError("No agents available")

        agent_tools = self._build_agent_tools(defn.id)

        runner = AgentRunner(
            defn, self.llm, self.pool, agent_tools,
            observer=self.observer, memory=self.memory, redis=self.redis,
        )

        # Use PlanRunner if planning is enabled for this agent
        actual_runner = runner
        if defn.metadata.get("planning_enabled", False):
            from claw.agent.plan_runner import PlanRunner

            actual_runner = PlanRunner(agent_runner=runner, llm=self.llm, pool=self.pool)

        conv_id, stream = await actual_runner.run(
            user_message,
            conversation_id=conversation_id,
            source=source,
            external_id=external_id,
            images=images,
        )
        return defn.id, conv_id, stream
