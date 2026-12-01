import json
from collections.abc import AsyncIterator

import redis.asyncio as aioredis

from claw.llm.types import StreamChunk


class MessageBus:
    def __init__(self, redis: aioredis.Redis):
        self._redis = redis

    async def publish_chunk(self, conversation_id: str, chunk: StreamChunk) -> None:
        channel = f"claw:conv:{conversation_id}"
        await self._redis.publish(channel, chunk.model_dump_json())

    async def subscribe_chunks(self, conversation_id: str) -> AsyncIterator[StreamChunk]:
        channel = f"claw:conv:{conversation_id}"
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(channel)
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                data = json.loads(message["data"])
                chunk = StreamChunk(**data)
                yield chunk
                if chunk.done:
                    break
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()
