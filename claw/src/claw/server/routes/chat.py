import asyncio
import json
import logging
import uuid

import asyncpg
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from claw.agent.router import RouterAgent
from claw.db.conversations import get_messages
from claw.messaging.bus import MessageBus
from claw.observe import ACTIVITY_CHANNEL
from claw.server.deps import get_bus, get_observer, get_pool, get_redis, get_router_agent

logger = logging.getLogger(__name__)

router = APIRouter()


class ChatInput(BaseModel):
    message: str
    agent_id: str | None = None
    conversation_id: uuid.UUID | None = None
    source: str = "api"
    external_id: str | None = None
    images: list[str] | None = None  # base64-encoded images


class ChatOutput(BaseModel):
    conversation_id: uuid.UUID
    agent_id: str
    stream_url: str


@router.post("/chat")
async def send_message(
    body: ChatInput,
    router_agent: RouterAgent = Depends(get_router_agent),
    bus: MessageBus = Depends(get_bus),
):
    agent_id, conv_id, stream = await router_agent.route(
        body.message,
        agent_id=body.agent_id,
        conversation_id=body.conversation_id,
        source=body.source,
        external_id=body.external_id,
        images=body.images,
    )

    async def publish_stream():
        try:
            async for chunk in stream:
                await bus.publish_chunk(str(conv_id), chunk)
        except Exception:
            logger.exception("Stream publish failed for conversation %s", conv_id)

    asyncio.create_task(publish_stream())

    return ChatOutput(
        conversation_id=conv_id,
        agent_id=agent_id,
        stream_url=f"/chat/chat/{conv_id}/stream",
    )


class SyncMessage(BaseModel):
    type: str
    content: str


class SyncChatOutput(BaseModel):
    conversation_id: uuid.UUID
    agent_id: str
    messages: list[SyncMessage]


@router.post("/chat/sync")
async def send_message_sync(
    body: ChatInput,
    router_agent: RouterAgent = Depends(get_router_agent),
):
    agent_id, conv_id, stream = await router_agent.route(
        body.message,
        agent_id=body.agent_id,
        conversation_id=body.conversation_id,
        source=body.source,
        external_id=body.external_id,
        images=body.images,
    )

    messages: list[SyncMessage] = []
    content_chunks: list[str] = []

    async for chunk in stream:
        if chunk.type in ("tool_call", "tool_result", "status"):
            messages.append(SyncMessage(type=chunk.type, content=chunk.content))
        else:
            content_chunks.append(chunk.content)
        if chunk.done:
            break

    if content_chunks:
        messages.append(SyncMessage(type="content", content="".join(content_chunks)))

    return SyncChatOutput(
        conversation_id=conv_id,
        agent_id=agent_id,
        messages=messages,
    )


@router.get("/chat/{conversation_id}/stream")
async def stream_response(
    conversation_id: uuid.UUID,
    bus: MessageBus = Depends(get_bus),
):
    async def event_generator():
        async for chunk in bus.subscribe_chunks(str(conversation_id)):
            yield {"event": "chunk", "data": chunk.model_dump_json()}
            if chunk.done:
                yield {"event": "done", "data": ""}
                break

    return EventSourceResponse(event_generator())


@router.get("/chat/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: uuid.UUID,
    pool: asyncpg.Pool = Depends(get_pool),
):
    messages = await get_messages(pool, conversation_id)
    return [
        {
            "id": str(m["id"]),
            "role": m["role"],
            "content": m["content"],
            "model": m["model"],
            "created_at": m["created_at"].isoformat() if m["created_at"] else None,
        }
        for m in messages
    ]


@router.post("/chat/stop")
async def emergency_stop(
    observer=Depends(get_observer),
    redis=Depends(get_redis),
):
    """Emergency stop: end all active runs and publish a stop event."""
    activity = observer.get_activity()
    active_runs = activity.get("active", [])
    count = 0
    for run in active_runs:
        run_id = run.get("run_id")
        if run_id:
            await observer.end_run(run_id)
            count += 1

    if redis:
        try:
            await redis.publish(ACTIVITY_CHANNEL, json.dumps({"event_type": "stop"}))
        except Exception:
            logger.debug("Failed to publish stop event to Redis")

    return {"stopped": count}
