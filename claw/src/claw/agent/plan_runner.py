import logging
import uuid
from collections.abc import AsyncIterator

import asyncpg

from claw.db.tasks import create_task, update_task
from claw.llm.client import OllamaClient
from claw.llm.types import StreamChunk

from .planner import classify_task, format_plan, generate_plan, verify_step
from .runner import AgentRunner

logger = logging.getLogger(__name__)


class PlanRunner:
    """Wraps AgentRunner with plan-and-execute for complex tasks."""

    def __init__(
        self,
        agent_runner: AgentRunner,
        llm: OllamaClient,
        pool: asyncpg.Pool,
    ):
        self.runner = agent_runner
        self.llm = llm
        self.pool = pool

    async def run(
        self,
        user_message: str,
        *,
        conversation_id: uuid.UUID | None = None,
        source: str = "cli",
        external_id: str | None = None,
        images: list[str] | None = None,
    ) -> tuple[uuid.UUID, AsyncIterator[StreamChunk]]:
        model = self.runner.definition.model

        # Classify task complexity
        task_type = await classify_task(self.llm, model, user_message)

        if task_type == "simple":
            # Delegate directly to AgentRunner
            return await self.runner.run(
                user_message,
                conversation_id=conversation_id,
                source=source,
                external_id=external_id,
                images=images,
            )

        # Complex task — plan and execute
        # Create conversation if needed
        if conversation_id is None:
            from claw.db.conversations import create_conversation

            conversation_id = await create_conversation(
                self.pool, self.runner.definition.id, source=source, external_id=external_id
            )

        return conversation_id, self._plan_and_execute(
            user_message, conversation_id, source, images
        )

    async def _plan_and_execute(
        self,
        user_message: str,
        conversation_id: uuid.UUID,
        source: str,
        images: list[str] | None,
    ) -> AsyncIterator[StreamChunk]:
        model = self.runner.definition.model
        agent_id = self.runner.definition.id
        available_tools = self.runner.definition.allowed_tools or []

        # Generate plan
        yield StreamChunk(content="Planning...", type="status")
        plan = await generate_plan(self.llm, model, user_message, available_tools)
        yield StreamChunk(content=format_plan(plan), type="status")

        # Create tasks in DB
        task_ids = []
        for step in plan.steps:
            task_id = await create_task(self.pool, conversation_id, agent_id, step.description)
            task_ids.append(task_id)

        # Execute each step
        results = []
        for i, step in enumerate(plan.steps):
            step.status = "running"
            yield StreamChunk(content=format_plan(plan), type="status")

            await update_task(self.pool, task_ids[i], status="running")

            # Execute step through the agent runner
            step_prompt = (
                f"Execute this specific step (step {step.index} of {len(plan.steps)}):\n"
                f"{step.description}\n\n"
                f"Context — overall goal: {plan.goal}"
            )

            # Run step through existing runner
            _conv_id, stream = await self.runner.run(
                step_prompt,
                conversation_id=conversation_id,
                source=source,
            )

            # Collect result
            chunks = []
            async for chunk in stream:
                chunks.append(chunk.content)
                if chunk.done:
                    break

            step_result = "".join(chunks)
            results.append(step_result)

            # Verify step
            success, verification = await verify_step(self.llm, model, step, step_result)

            if success:
                step.status = "completed"
                step.result = step_result
                await update_task(
                    self.pool, task_ids[i], status="completed", result=step_result[:1000]
                )
            else:
                step.status = "failed"
                step.result = f"Failed: {verification}"
                await update_task(
                    self.pool, task_ids[i], status="failed", result=verification[:1000]
                )
                logger.warning("Step %d failed: %s", step.index, verification[:200])
                # Continue with remaining steps anyway — don't abort the whole plan

            yield StreamChunk(content=format_plan(plan), type="status")

        # Final synthesis
        synthesis_prompt = (
            f"You completed a multi-step task. Here's what happened:\n\n"
            f"Goal: {plan.goal}\n\n"
            + "\n".join(
                f"Step {s.index} ({s.status}): {s.description}\nResult: {s.result or 'N/A'}"
                for s in plan.steps
            )
            + "\n\nProvide a concise summary of what was accomplished."
        )

        _conv_id, synth_stream = await self.runner.run(
            synthesis_prompt, conversation_id=conversation_id, source=source
        )
        async for chunk in synth_stream:
            yield chunk
            if chunk.done:
                break
