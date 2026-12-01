import logging

from claw.llm.types import ToolSpec

from .base import Tool, ToolResult

logger = logging.getLogger(__name__)


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool
        logger.info("Registered tool: %s", tool.name)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def get_specs(self, allowed: list[str] | None = None) -> list[ToolSpec]:
        tools = self._tools.values()
        if allowed is not None:
            tools = [t for t in tools if t.name in allowed]
        return [t.to_spec() for t in tools]

    async def execute(self, name: str, params: dict) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(success=False, output="", error=f"Unknown tool: {name}")
        try:
            return await tool.execute(params)
        except Exception as e:
            logger.exception("Tool %s failed", name)
            return ToolResult(success=False, output="", error=str(e))

    def list_names(self) -> list[str]:
        return list(self._tools.keys())
