import logging
from dataclasses import dataclass, field

from claw.llm.client import OllamaClient
from claw.llm.types import ChatMessage, ChatRequest

logger = logging.getLogger(__name__)

CLASSIFIER_PROMPT = (
    "You are a task complexity classifier. Given a user message, determine if it requires:\n"
    '- "simple": A direct answer, single lookup, or straightforward response\n'
    '- "complex": Multiple steps, tool usage across files/systems, research + synthesis, '
    "or multi-part tasks\n\n"
    'Respond with ONLY "simple" or "complex".'
)

PLANNER_PROMPT = (
    "You are a task planner. Given a user's request, break it down into "
    "numbered steps.\n\n"
    "Each step should be:\n"
    "- Concrete and actionable\n"
    "- Small enough for a single tool interaction\n"
    "- Include what tool(s) would be needed\n\n"
    "Format your plan as:\n"
    "GOAL: <one-line goal>\n"
    "1. <step description> [tools: shell, read_file, etc.]\n"
    "2. <step description> [tools: ...]\n"
    "...\n"
    "DONE\n\n"
    "Keep plans concise (3-7 steps). Don't over-decompose simple sub-tasks."
)


@dataclass
class PlanStep:
    index: int
    description: str
    tools_needed: list[str] = field(default_factory=list)
    status: str = "pending"  # pending, running, completed, failed
    result: str | None = None


@dataclass
class Plan:
    goal: str
    steps: list[PlanStep]
    current_step: int = 0


async def classify_task(llm: OllamaClient, model: str, message: str) -> str:
    """Classify whether a task is simple or complex."""
    response = await llm.chat(
        ChatRequest(
            model=model,
            messages=[
                ChatMessage(role="system", content=CLASSIFIER_PROMPT),
                ChatMessage(role="user", content=message),
            ],
            stream=False,
        )
    )
    content = response.message.content.strip().lower()
    return "complex" if "complex" in content else "simple"


async def generate_plan(
    llm: OllamaClient, model: str, message: str, available_tools: list[str]
) -> Plan:
    """Generate an execution plan for a complex task."""
    tools_str = ", ".join(available_tools)
    response = await llm.chat(
        ChatRequest(
            model=model,
            messages=[
                ChatMessage(role="system", content=PLANNER_PROMPT),
                ChatMessage(
                    role="user",
                    content=f"Available tools: {tools_str}\n\nTask: {message}",
                ),
            ],
            stream=False,
        )
    )
    return parse_plan(response.message.content)


def parse_plan(text: str) -> Plan:
    """Parse LLM plan output into structured Plan."""
    lines = text.strip().split("\n")
    goal = ""
    steps = []

    for line in lines:
        line = line.strip()
        if line.upper().startswith("GOAL:"):
            goal = line[5:].strip()
        elif line and line[0].isdigit() and "." in line[:4]:
            # Parse "1. description [tools: shell, read_file]"
            rest = line.split(".", 1)[1].strip()
            tools = []
            if "[tools:" in rest.lower():
                parts = rest.rsplit("[tools:", 1)
                rest = parts[0].strip()
                tools_str = parts[1].rstrip("]").strip()
                tools = [t.strip() for t in tools_str.split(",")]
            steps.append(
                PlanStep(
                    index=len(steps) + 1,
                    description=rest,
                    tools_needed=tools,
                )
            )

    return Plan(goal=goal or "Execute task", steps=steps)


async def verify_step(
    llm: OllamaClient, model: str, step: PlanStep, result: str
) -> tuple[bool, str]:
    """Verify if a step completed successfully."""
    response = await llm.chat(
        ChatRequest(
            model=model,
            messages=[
                ChatMessage(
                    role="system",
                    content="Did the following step succeed? "
                    "Answer YES or NO, then explain briefly.",
                ),
                ChatMessage(
                    role="user",
                    content=f"Step: {step.description}\n\nResult:\n{result[:2000]}",
                ),
            ],
            stream=False,
        )
    )
    content = response.message.content.strip()
    success = content.upper().startswith("YES")
    return success, content


def format_plan(plan: Plan) -> str:
    """Format plan for display as a status message."""
    lines = [f"\U0001f4cb Plan: {plan.goal}", ""]
    for step in plan.steps:
        status_icons = {
            "pending": "\u25cb",
            "running": "\u25c9",
            "completed": "\u25cf",
            "failed": "\u2715",
        }
        icon = status_icons.get(step.status, "\u25cb")
        lines.append(f"  {icon} {step.index}. {step.description}")
    return "\n".join(lines)
