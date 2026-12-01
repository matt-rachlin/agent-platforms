from unittest.mock import AsyncMock, MagicMock

import pytest

from claw.agent.base import AgentDefinition
from claw.agent.registry import AgentRegistry
from claw.tools.agent import MAX_DEPTH, AgentTool
from claw.tools.registry import ToolRegistry


def _make_agent_tool(*, depth=0, agent_exists=True):
    registry = AsyncMock(spec=AgentRegistry)
    llm = AsyncMock()
    pool = AsyncMock()
    tool_registry = ToolRegistry()

    if agent_exists:
        defn = AgentDefinition(
            id="test-agent",
            name="Test Agent",
            model="test-model",
            system_prompt="You are a test agent.",
        )
        registry.get = AsyncMock(return_value=defn)
    else:
        registry.get = AsyncMock(return_value=None)
        registry.list_ids = MagicMock(return_value=["general"])

    return AgentTool(registry, llm, pool, tool_registry, current_depth=depth)


@pytest.mark.asyncio
async def test_delegate_unknown_agent():
    tool = _make_agent_tool(agent_exists=False)
    result = await tool.execute({"agent_id": "nonexistent", "message": "hello"})
    assert not result.success
    assert "not found" in result.error


@pytest.mark.asyncio
async def test_delegate_missing_params():
    tool = _make_agent_tool()
    result = await tool.execute({"agent_id": "", "message": ""})
    assert not result.success
    assert "required" in result.error


@pytest.mark.asyncio
async def test_delegate_depth_limit():
    tool = _make_agent_tool(depth=MAX_DEPTH)
    result = await tool.execute({"agent_id": "general", "message": "hello"})
    assert not result.success
    assert "depth" in result.error.lower()


def test_child_registry_has_delegate():
    tool = _make_agent_tool(depth=0)
    child = tool._build_child_registry("test-agent")
    assert child.get("delegate") is not None


def test_child_registry_increments_depth():
    tool = _make_agent_tool(depth=1)
    child = tool._build_child_registry("test-agent")
    delegate = child.get("delegate")
    assert isinstance(delegate, AgentTool)
    assert delegate._depth == 2


def test_tool_spec():
    tool = _make_agent_tool()
    spec = tool.to_spec()
    assert spec.function.name == "delegate"
    assert "agent_id" in spec.function.parameters["properties"]
    assert "message" in spec.function.parameters["properties"]
