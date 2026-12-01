from unittest.mock import AsyncMock

import pytest

from claw.agent.planner import Plan, PlanStep, classify_task, format_plan, parse_plan
from claw.llm.types import ChatMessage, ChatResponse

SAMPLE_PLAN_TEXT = """GOAL: Deploy the application to staging
1. Check current git status [tools: shell]
2. Run the test suite [tools: shell]
3. Build the Docker image [tools: shell]
4. Push to container registry [tools: shell]
5. Update the staging deployment config [tools: read_file, write_file]
DONE"""


def test_parse_plan():
    plan = parse_plan(SAMPLE_PLAN_TEXT)

    assert plan.goal == "Deploy the application to staging"
    assert len(plan.steps) == 5
    assert plan.steps[0].index == 1
    assert plan.steps[0].description == "Check current git status"
    assert plan.steps[0].tools_needed == ["shell"]
    assert plan.steps[4].index == 5
    assert plan.steps[4].tools_needed == ["read_file", "write_file"]
    assert all(s.status == "pending" for s in plan.steps)


def test_parse_plan_no_goal():
    text = "1. Do something [tools: shell]\n2. Do another thing [tools: read_file]"
    plan = parse_plan(text)

    assert plan.goal == "Execute task"
    assert len(plan.steps) == 2


def test_parse_plan_no_tools():
    text = "GOAL: Simple task\n1. Just do this thing\n2. Then do that"
    plan = parse_plan(text)

    assert plan.goal == "Simple task"
    assert len(plan.steps) == 2
    assert plan.steps[0].tools_needed == []
    assert plan.steps[1].tools_needed == []


def test_format_plan():
    plan = Plan(
        goal="Test goal",
        steps=[
            PlanStep(index=1, description="First step", status="completed"),
            PlanStep(index=2, description="Second step", status="running"),
            PlanStep(index=3, description="Third step", status="pending"),
            PlanStep(index=4, description="Fourth step", status="failed"),
        ],
    )

    output = format_plan(plan)
    lines = output.split("\n")

    assert "Test goal" in lines[0]
    # completed = filled circle
    assert "\u25cf" in lines[2]
    # running = circle with dot
    assert "\u25c9" in lines[3]
    # pending = empty circle
    assert "\u25cb" in lines[4]
    # failed = X
    assert "\u2715" in lines[5]


@pytest.mark.asyncio
async def test_classify_simple():
    mock_llm = AsyncMock()
    mock_llm.chat.return_value = ChatResponse(
        message=ChatMessage(role="assistant", content="simple"),
        model="test",
    )

    result = await classify_task(mock_llm, "test-model", "What time is it?")

    assert result == "simple"
    mock_llm.chat.assert_called_once()


@pytest.mark.asyncio
async def test_classify_complex():
    mock_llm = AsyncMock()
    mock_llm.chat.return_value = ChatResponse(
        message=ChatMessage(role="assistant", content="complex"),
        model="test",
    )

    result = await classify_task(
        mock_llm, "test-model", "Refactor the auth module and update all tests"
    )

    assert result == "complex"
    mock_llm.chat.assert_called_once()


@pytest.mark.asyncio
async def test_classify_defaults_to_simple():
    mock_llm = AsyncMock()
    mock_llm.chat.return_value = ChatResponse(
        message=ChatMessage(role="assistant", content="I'm not sure, maybe medium?"),
        model="test",
    )

    result = await classify_task(mock_llm, "test-model", "Hello")

    assert result == "simple"
