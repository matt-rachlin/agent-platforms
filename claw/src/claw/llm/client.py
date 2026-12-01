import json
from collections.abc import AsyncIterator

import httpx

from .types import ChatMessage, ChatRequest, ChatResponse, StreamChunk, ToolCall

DEFAULT_CONTEXT_LENGTH = 8192


class OllamaClient:
    def __init__(self, base_url: str, timeout: float = 120.0):
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._context_cache: dict[str, int] = {}

    async def chat(self, request: ChatRequest) -> ChatResponse:
        req = request.model_copy(update={"stream": False})
        payload = req.model_dump(exclude_none=True)
        resp = await self._client.post("/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()

        msg_data = data.get("message", {})
        tool_calls = None
        if raw_calls := msg_data.get("tool_calls"):
            tool_calls = [ToolCall(**tc) for tc in raw_calls]

        message = ChatMessage(
            role=msg_data.get("role", "assistant"),
            content=msg_data.get("content", ""),
            tool_calls=tool_calls,
        )

        return ChatResponse(
            message=message,
            model=data.get("model", request.model),
            tool_calls=tool_calls,
            total_duration=data.get("total_duration"),
            eval_count=data.get("eval_count"),
            prompt_eval_count=data.get("prompt_eval_count"),
        )

    async def chat_stream(self, request: ChatRequest) -> AsyncIterator[StreamChunk]:
        req = request.model_copy(update={"stream": True})
        payload = req.model_dump(exclude_none=True)
        async with self._client.stream("POST", "/api/chat", json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                data = json.loads(line)
                content = data.get("message", {}).get("content", "")
                done = data.get("done", False)
                metadata = None
                if done:
                    metadata = {
                        "input": data.get("prompt_eval_count"),
                        "output": data.get("eval_count"),
                    }
                yield StreamChunk(content=content, done=done, metadata=metadata)

    async def get_context_length(self, model: str) -> int:
        if model in self._context_cache:
            return self._context_cache[model]
        try:
            resp = await self._client.post("/api/show", json={"name": model})
            resp.raise_for_status()
            data = resp.json()
            model_info = data.get("model_info", {})
            for key, value in model_info.items():
                if key.endswith(".context_length") and isinstance(value, int):
                    self._context_cache[model] = value
                    return value
        except Exception:
            pass
        self._context_cache[model] = DEFAULT_CONTEXT_LENGTH
        return DEFAULT_CONTEXT_LENGTH

    async def close(self):
        await self._client.aclose()
