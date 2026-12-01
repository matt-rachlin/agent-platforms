from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from time import perf_counter
from typing import Any

from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)


class FakeModelProvider(ModelProvider):
    name = "fake"

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        started = perf_counter()
        await asyncio.sleep(0.02)
        user_text = next(
            (message.content for message in reversed(request.messages) if message.role == "user"),
            "",
        )
        content = (
            "I have interpreted the request and prepared a bounded execution plan. "
            f"The active goal is: {user_text[:220] or 'continue the assigned task'}. "
            "I will preserve evidence, use only the effective capabilities, and surface any action that requires approval."
        )
        input_tokens = max(1, sum(len(message.content) for message in request.messages) // 4)
        output_tokens = max(1, len(content) // 4)
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content=content,
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                estimated_cost_usd=0.0,
            ),
            latency_ms=int((perf_counter() - started) * 1000),
            route_explanation=["demo mode selects the deterministic fake provider"],
        )

    async def stream(self, entry: ModelCatalogEntry, request: ModelRequest) -> AsyncIterator[str]:
        response = await self.invoke(entry, request)
        words = response.content.split()
        for index, word in enumerate(words):
            await asyncio.sleep(0.005)
            yield word + (" " if index < len(words) - 1 else "")

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True, "mode": "deterministic"}
