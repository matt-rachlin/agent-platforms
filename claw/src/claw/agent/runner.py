from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from claw.memory.manager import MemoryManager

import asyncpg
import redis.asyncio as aioredis

from claw.compact import auto_compact_if_needed
from claw.cost import compute_cost
from claw.db.approvals import create_approval, respond_to_approval
from claw.db.conversations import add_message, create_conversation, get_messages
from claw.db.cost import insert_cost_entry
from claw.llm.client import OllamaClient
from claw.llm.types import ChatMessage, ChatRequest, StreamChunk
from claw.observe import AgentEvent, Observer
from claw.tools.registry import ToolRegistry

from .base import AgentDefinition

logger = logging.getLogger(__name__)

MAX_TOOL_ITERATIONS = 10


APPROVAL_TIMEOUT = 300


class AgentRunner:
    def __init__(
        self,
        definition: AgentDefinition,
        llm: OllamaClient,
        pool: asyncpg.Pool,
        tool_registry: ToolRegistry | None = None,
        *,
        observer: Observer | None = None,
        memory: MemoryManager | None = None,
        redis: aioredis.Redis | None = None,
    ):
        self.definition = definition
        self.llm = llm
        self.pool = pool
        self.tool_registry = tool_registry
        self.observer = observer
        self.memory = memory
        self.redis = redis
        # Set by AgentTool to nest this run's root span under a delegation span
        self._parent_span_id: str | None = None

    async def run(
        self,
        user_message: str,
        *,
        conversation_id: uuid.UUID | None = None,
        source: str = "cli",
        external_id: str | None = None,
        images: list[str] | None = None,
    ) -> tuple[uuid.UUID, AsyncIterator[StreamChunk]]:
        if conversation_id is None:
            conversation_id = await create_conversation(
                self.pool,
                self.definition.id,
                source=source,
                external_id=external_id,
            )

        conv_id = conversation_id
        return conv_id, self._run_stream(conv_id, user_message, source, images)

    async def _run_stream(
        self,
        conversation_id: uuid.UUID,
        user_message: str,
        source: str,
        images: list[str] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        conv_str = str(conversation_id)
        agent_id = self.definition.id
        model = self.definition.model

        # Start tracking — always generate a run_id for approval correlation
        run_id = str(uuid.uuid4())
        root_span_id = None
        if self.observer:
            run_id = self.observer.start_run(agent_id, conv_str)
            root_event = AgentEvent(
                "agent.started",
                agent_id,
                conv_str,
                {"message": user_message[:200], "source": source},
                run_id=run_id,
                parent_span_id=self._parent_span_id,
            )
            root_span_id = root_event.span_id
            await self.observer.emit(root_event, run_id=run_id)
            self.observer.start_span(run_id, root_event)

        await add_message(self.pool, conversation_id, "user", user_message)

        # Auto-compact if context is getting full
        await auto_compact_if_needed(
            self.pool,
            conversation_id,
            self.definition.system_prompt,
            self.llm,
            model,
        )

        # Build conversation context
        history = await get_messages(self.pool, conversation_id)
        messages = [ChatMessage(role="system", content=self.definition.system_prompt)]

        # Inject relevant memories into context
        if self.memory:
            try:
                relevant = await self.memory.recall(agent_id, user_message, limit=5)
                if relevant:
                    messages.append(ChatMessage(
                        role="system",
                        content=f"## Relevant memories\n\n{relevant}",
                    ))
            except Exception:
                logger.debug("Memory recall failed, continuing without", exc_info=True)

        for msg in history:
            messages.append(ChatMessage(role=msg["role"], content=msg["content"]))

        # Attach images to the last user message for vision
        if images and messages:
            # Strip data URL prefix → raw base64 for Ollama
            raw_images = []
            for img in images:
                if "," in img:
                    raw_images.append(img.split(",", 1)[1])
                else:
                    raw_images.append(img)
            # Find the last user message and attach
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].role == "user":
                    messages[i] = ChatMessage(
                        role="user",
                        content=messages[i].content,
                        images=raw_images,
                    )
                    break

        # Get tool specs
        tool_specs = None
        if self.tool_registry and self.definition.allowed_tools:
            specs = self.tool_registry.get_specs(self.definition.allowed_tools)
            if specs:
                tool_specs = specs

        # Tool-calling loop — yields status chunks as it works
        if tool_specs:
            final_text = None
            async for chunk_or_result in self._tool_loop_stream(
                messages, tool_specs, conversation_id, conv_str, run_id, root_span_id
            ):
                if isinstance(chunk_or_result, StreamChunk):
                    yield chunk_or_result
                else:
                    # Got (messages, final_text) back
                    messages, final_text = chunk_or_result
                    break

            if final_text:
                yield StreamChunk(content=final_text, done=True, type="content")
                await add_message(self.pool, conversation_id, "assistant", final_text, model=model)
                if self.observer and run_id:
                    completed_event = AgentEvent(
                        "agent.completed", agent_id, conv_str,
                        {"source": "tools"},
                        run_id=run_id,
                    )
                    await self.observer.emit(completed_event, run_id=run_id)
                    if root_span_id:
                        self.observer.end_span(root_span_id)
                    await self.observer.end_run(run_id, pool=self.pool)
                return

        # Stream final response from LLM
        t0 = time.monotonic()
        llm_span_id = None
        if self.observer and run_id:
            llm_event = AgentEvent(
                "llm.requested",
                agent_id,
                conv_str,
                {"model": model, "message_count": len(messages)},
                run_id=run_id,
                parent_span_id=root_span_id,
            )
            llm_span_id = llm_event.span_id
            await self.observer.emit(llm_event, run_id=run_id)
            self.observer.start_span(run_id, llm_event)

        request = ChatRequest(model=model, messages=messages)
        full_response: list[str] = []
        token_meta: dict | None = None
        async for chunk in self.llm.chat_stream(request):
            full_response.append(chunk.content)
            if chunk.done and chunk.metadata:
                token_meta = chunk.metadata
            yield chunk
            if chunk.done:
                break

        content = "".join(full_response)
        duration_ms = int((time.monotonic() - t0) * 1000)

        # Record cost
        if token_meta:
            cost = compute_cost(model, token_meta)
            try:
                await insert_cost_entry(
                    self.pool,
                    conv_id=conversation_id,
                    agent_id=agent_id,
                    model=model,
                    input_tokens=token_meta.get("input") or 0,
                    output_tokens=token_meta.get("output") or 0,
                    cost_usd=cost,
                    run_id=run_id,
                )
            except Exception:
                logger.debug("Failed to record cost entry", exc_info=True)

        if self.observer and run_id:
            responded_event = AgentEvent(
                "llm.responded",
                agent_id,
                conv_str,
                {"model": model, "duration_ms": duration_ms, "has_tool_calls": False},
                run_id=run_id,
                parent_span_id=root_span_id,
            )
            await self.observer.emit(responded_event, run_id=run_id)
            if llm_span_id:
                self.observer.end_span(llm_span_id)

        if content:
            await add_message(self.pool, conversation_id, "assistant", content, model=model)

        if self.observer and run_id:
            completed_event = AgentEvent(
                "agent.completed", agent_id, conv_str,
                {"source": "stream"},
                run_id=run_id,
            )
            await self.observer.emit(completed_event, run_id=run_id)
            if root_span_id:
                self.observer.end_span(root_span_id)
            await self.observer.end_run(run_id, pool=self.pool)

    async def _tool_loop_stream(
        self,
        messages: list[ChatMessage],
        tool_specs: list,
        conv_id: uuid.UUID,
        conv_str: str,
        run_id: str | None,
        parent_span_id: str | None = None,
    ):
        """Yields StreamChunk for status updates, then yields (messages, final_text) at end."""
        agent_id = self.definition.id
        model = self.definition.model

        for iteration in range(MAX_TOOL_ITERATIONS):
            request = ChatRequest(
                model=model,
                messages=messages,
                tools=tool_specs,
                stream=False,
                options={"num_ctx": 8192},
            )

            # LLM span for this iteration
            t0 = time.monotonic()
            llm_span_id = None
            if self.observer and run_id:
                llm_event = AgentEvent(
                    "llm.requested",
                    agent_id,
                    conv_str,
                    {"model": model, "message_count": len(messages), "iteration": iteration},
                    run_id=run_id,
                    parent_span_id=parent_span_id,
                )
                llm_span_id = llm_event.span_id
                await self.observer.emit(llm_event, run_id=run_id)
                self.observer.start_span(run_id, llm_event)

            response = await self.llm.chat(request)
            duration_ms = int((time.monotonic() - t0) * 1000)

            # Record cost for this tool-loop LLM call
            if conv_id and (response.eval_count or response.prompt_eval_count):
                tokens = {
                    "input": response.prompt_eval_count or 0,
                    "output": response.eval_count or 0,
                }
                cost = compute_cost(model, tokens)
                try:
                    await insert_cost_entry(
                        self.pool,
                        conv_id=conv_id,
                        agent_id=agent_id,
                        model=model,
                        input_tokens=tokens["input"],
                        output_tokens=tokens["output"],
                        cost_usd=cost,
                        run_id=run_id,
                    )
                except Exception:
                    logger.debug("Failed to record cost entry", exc_info=True)

            has_tools = bool(response.tool_calls)
            logger.info(
                "[%s] iter %d/%d llm responded in %dms, tool_calls=%s, content=%s",
                agent_id,
                iteration + 1,
                MAX_TOOL_ITERATIONS,
                duration_ms,
                has_tools,
                repr(response.message.content[:100]) if response.message.content else "None",
            )

            if self.observer and run_id:
                responded_event = AgentEvent(
                    "llm.responded",
                    agent_id,
                    conv_str,
                    {"model": model, "duration_ms": duration_ms, "has_tool_calls": has_tools},
                    run_id=run_id,
                    parent_span_id=parent_span_id,
                )
                await self.observer.emit(responded_event, run_id=run_id)
                if llm_span_id:
                    self.observer.end_span(llm_span_id)

            if not response.tool_calls:
                yield (messages, response.message.content or None)
                return

            # Append assistant message with tool calls
            messages.append(response.message)

            # Execute each tool and yield status updates
            for tc in response.tool_calls:
                tool_name = tc.function.name
                tool_args = tc.function.arguments

                logger.info("[%s] calling tool: %s(%s)", agent_id, tool_name, tool_args)

                # --- Approval gate ---
                tool_obj = self.tool_registry.get(tool_name) if self.tool_registry else None
                if tool_obj and tool_obj.requires_approval:
                    approval_result = await self._request_approval(
                        conv_id, conv_str, run_id, agent_id, tool_name, tool_args
                    )
                    if approval_result == "rejected":
                        yield StreamChunk(content=f"Approval for {tool_name} was rejected.", type="status")
                        messages.append(ChatMessage(
                            role="tool",
                            content=f"Tool call rejected by user. Do not retry {tool_name}.",
                        ))
                        continue
                    elif approval_result == "timed_out":
                        yield StreamChunk(content=f"Approval for {tool_name} timed out.", type="status")
                        messages.append(ChatMessage(
                            role="tool",
                            content=f"Tool call timed out waiting for approval. Do not retry {tool_name}.",
                        ))
                        continue
                    elif isinstance(approval_result, dict):
                        # modified — use new params
                        tool_args = approval_result

                # Status: calling tool
                yield StreamChunk(
                    content=f"Using {tool_name}...",
                    type="tool_call",
                )

                # Tool span
                tool_span_id = None
                if self.observer and run_id:
                    tool_event = AgentEvent(
                        "tool.called",
                        agent_id,
                        conv_str,
                        {"tool": tool_name, "args": tool_args},
                        run_id=run_id,
                        parent_span_id=parent_span_id,
                    )
                    tool_span_id = tool_event.span_id
                    await self.observer.emit(tool_event, run_id=run_id)
                    self.observer.start_span(run_id, tool_event)

                # Thread span context into AgentTool for delegation nesting
                if run_id and self.tool_registry:
                    delegate_tool = self.tool_registry.get("delegate")
                    if delegate_tool is not None and hasattr(delegate_tool, "set_run_context"):
                        delegate_tool.set_run_context(run_id, tool_span_id)

                t0 = time.monotonic()
                result = await self.tool_registry.execute(tool_name, tool_args)
                tool_duration = int((time.monotonic() - t0) * 1000)

                logger.info(
                    "[%s] tool %s: success=%s, %d chars, %dms",
                    agent_id,
                    tool_name,
                    result.success,
                    len(result.output),
                    tool_duration,
                )
                if result.error:
                    logger.info("[%s] tool error: %s", agent_id, result.error)

                if self.observer and run_id:
                    result_event = AgentEvent(
                        "tool.result",
                        agent_id,
                        conv_str,
                        {
                            "tool": tool_name,
                            "success": result.success,
                            "output_length": len(result.output),
                            "duration_ms": tool_duration,
                        },
                        run_id=run_id,
                        parent_span_id=parent_span_id,
                    )
                    await self.observer.emit(result_event, run_id=run_id)
                    if tool_span_id:
                        self.observer.end_span(tool_span_id)

                result_content = result.output
                if result.error:
                    result_content = f"Error: {result.error}\n{result.output}"

                messages.append(ChatMessage(role="tool", content=result_content))

        logger.warning("Hit max tool iterations (%d)", MAX_TOOL_ITERATIONS)
        yield (messages, None)

    async def _request_approval(
        self,
        conv_id: uuid.UUID,
        conv_str: str,
        run_id: str,
        agent_id: str,
        tool_name: str,
        tool_args: dict,
    ) -> str | dict:
        """Gate tool execution behind human approval.

        Returns:
            "approved"      — proceed as-is
            "rejected"      — skip the tool call
            "timed_out"     — skip the tool call
            dict            — modified params to use instead
        """
        if not self.redis:
            logger.warning("[%s] approval required for %s but redis unavailable — rejecting", agent_id, tool_name)
            return "rejected"

        approval_id = await create_approval(self.pool, conv_id, run_id, agent_id, tool_name, tool_args)

        payload = json.dumps({
            "approval_id": str(approval_id),
            "tool_name": tool_name,
            "params": tool_args,
            "agent_id": agent_id,
            "conv_id": conv_str,
        })

        # Subscribe before publishing to avoid missing the response
        response_channel = f"claw:approval:{run_id}:response"
        pubsub = self.redis.pubsub()
        await pubsub.subscribe(response_channel)

        try:
            await self.redis.publish(f"claw:approval:{run_id}", payload)

            async def _wait_for_message():
                async for msg in pubsub.listen():
                    if msg["type"] == "message":
                        return json.loads(msg["data"])

            try:
                data = await asyncio.wait_for(_wait_for_message(), timeout=APPROVAL_TIMEOUT)
            except asyncio.TimeoutError:
                await respond_to_approval(self.pool, approval_id, "timed_out")
                return "timed_out"
        finally:
            await pubsub.unsubscribe(response_channel)
            await pubsub.aclose()

        status = data.get("status")
        if status == "modified":
            return data.get("modified_params", tool_args)
        return status or "rejected"
