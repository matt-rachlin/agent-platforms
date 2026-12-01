import logging
import time
from pathlib import Path

import asyncpg

from claw.agent.registry import AgentRegistry
from claw.agent.runner import AgentRunner
from claw.llm.client import OllamaClient
from claw.observe import AgentEvent, Observer
from claw.tools.browser import BrowserTool
from claw.tools.filesystem import ListDirTool, ReadFileTool, WriteFileTool
from claw.tools.shell import ShellTool

from .base import Tool, ToolResult
from .registry import ToolRegistry

logger = logging.getLogger(__name__)

MAX_DEPTH = 3


class AgentTool(Tool):
    def __init__(
        self,
        registry: AgentRegistry,
        llm: OllamaClient,
        pool: asyncpg.Pool,
        tool_registry: ToolRegistry,
        current_depth: int = 0,
        *,
        workspaces_dir: Path = Path("agents"),
        observer: Observer | None = None,
    ):
        self._registry = registry
        self._llm = llm
        self._pool = pool
        self._tool_registry = tool_registry
        self._depth = current_depth
        self._workspaces_dir = workspaces_dir
        self._observer = observer
        # Span context threaded in by the parent runner before each execute()
        self._run_id: str | None = None
        self._parent_span_id: str | None = None

    @property
    def name(self) -> str:
        return "delegate"

    @property
    def description(self) -> str:
        return (
            "Delegate a task to another registered agent by ID and return their complete "
            "response. Use this tool when the current task requires specialized capabilities "
            "that another agent provides, or when you want to decompose work across multiple "
            "agents. The target agent runs in its own sandboxed workspace with its own tool "
            "set. Delegation depth is limited to 3 levels to prevent infinite recursion. "
            "Returns a ToolResult with the agent's full text response on success, or "
            "success=false if the agent_id is not found (the error lists available agents), "
            "the maximum depth is exceeded, or the delegated agent fails."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": (
                        "The unique identifier of the agent to delegate to. Must match a "
                        "registered agent ID exactly. If the ID is not found, the error "
                        "message lists all available agent IDs."
                    ),
                },
                "message": {
                    "type": "string",
                    "description": (
                        "The task description or question to send to the target agent. This "
                        "becomes the agent's input prompt. Should be self-contained with "
                        "enough context for the agent to complete the task independently."
                    ),
                },
            },
            "required": ["agent_id", "message"],
        }

    def set_run_context(self, run_id: str | None, parent_span_id: str | None) -> None:
        """Called by the parent runner to thread span context into delegation."""
        self._run_id = run_id
        self._parent_span_id = parent_span_id

    async def execute(self, params: dict) -> ToolResult:
        agent_id = params.get("agent_id", "")
        message = params.get("message", "")

        if not agent_id or not message:
            return ToolResult(success=False, output="", error="agent_id and message are required")

        if self._depth >= MAX_DEPTH:
            return ToolResult(
                success=False,
                output="",
                error=f"Maximum delegation depth ({MAX_DEPTH}) reached",
            )

        defn = await self._registry.get(agent_id)
        if defn is None:
            available = self._registry.list_ids()
            return ToolResult(
                success=False,
                output="",
                error=f"Agent '{agent_id}' not found. Available: {', '.join(available)}",
            )

        # Build per-agent tool registry sandboxed to the target agent's directory
        child_tool_registry = self._build_child_registry(agent_id)

        runner = AgentRunner(
            defn, self._llm, self._pool, child_tool_registry, observer=self._observer
        )

        # Create a delegate span; the sub-runner's root span will nest under it
        delegate_span_id = None
        if self._observer and self._run_id:
            delegate_event = AgentEvent(
                "delegate.started",
                agent_id,
                "",
                {"target": agent_id, "depth": self._depth + 1, "message": message[:200]},
                run_id=self._run_id,
                parent_span_id=self._parent_span_id,
            )
            delegate_span_id = delegate_event.span_id
            await self._observer.emit(delegate_event)
            self._observer.start_span(self._run_id, delegate_event)
            # Thread the delegate span as the parent for the sub-runner's root span
            runner._parent_span_id = delegate_span_id
        else:
            if self._observer:
                await self._observer.emit(
                    AgentEvent(
                        "delegate.started",
                        agent_id,
                        "",
                        {"target": agent_id, "depth": self._depth + 1, "message": message[:200]},
                    )
                )

        t0 = time.monotonic()
        try:
            _conv_id, stream = await runner.run(
                message,
                source="agent",
            )

            chunks: list[str] = []
            async for chunk in stream:
                chunks.append(chunk.content)
                if chunk.done:
                    break

            response = "".join(chunks)
            duration_ms = int((time.monotonic() - t0) * 1000)

            if self._observer and self._run_id and delegate_span_id:
                completed_event = AgentEvent(
                    "delegate.completed",
                    agent_id,
                    str(_conv_id),
                    {"target": agent_id, "success": bool(response), "duration_ms": duration_ms},
                    run_id=self._run_id,
                    parent_span_id=self._parent_span_id,
                )
                await self._observer.emit(completed_event)
                self._observer.end_span(delegate_span_id)
            elif self._observer:
                await self._observer.emit(
                    AgentEvent(
                        "delegate.completed",
                        agent_id,
                        str(_conv_id),
                        {
                            "target": agent_id,
                            "success": bool(response),
                            "duration_ms": duration_ms,
                        },
                    )
                )

            if not response:
                return ToolResult(success=False, output="", error="Agent returned empty response")

            return ToolResult(success=True, output=response)

        except Exception as e:
            duration_ms = int((time.monotonic() - t0) * 1000)
            logger.exception("Delegation to '%s' failed", agent_id)

            if self._observer and self._run_id and delegate_span_id:
                failed_event = AgentEvent(
                    "delegate.completed",
                    agent_id,
                    "",
                    {"target": agent_id, "success": False, "duration_ms": duration_ms},
                    run_id=self._run_id,
                    parent_span_id=self._parent_span_id,
                )
                await self._observer.emit(failed_event)
                self._observer.end_span(delegate_span_id)
            elif self._observer:
                await self._observer.emit(
                    AgentEvent(
                        "delegate.completed",
                        agent_id,
                        "",
                        {"target": agent_id, "success": False, "duration_ms": duration_ms},
                    )
                )

            return ToolResult(success=False, output="", error=str(e))

    def _build_child_registry(self, target_agent_id: str) -> ToolRegistry:
        child = ToolRegistry()

        # Workspace tools sandboxed to the target agent's directory
        agent_dir = str(self._workspaces_dir / target_agent_id)
        child.register(ShellTool(working_dir=agent_dir))
        child.register(ReadFileTool(root_dir=agent_dir))
        child.register(WriteFileTool(root_dir=agent_dir))
        child.register(ListDirTool(root_dir=agent_dir))
        child.register(BrowserTool(screenshot_dir=agent_dir))

        # Add delegate tool with incremented depth
        child.register(
            AgentTool(
                self._registry,
                self._llm,
                self._pool,
                child,
                current_depth=self._depth + 1,
                workspaces_dir=self._workspaces_dir,
                observer=self._observer,
            )
        )

        return child
