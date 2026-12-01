"""Pin each provider adapter's on-the-wire assistant tool-call encoding.

Ollama's native ``/api/chat`` and OpenAI's ``/chat/completions`` disagree about the
type of ``tool_calls[].function.arguments``: Ollama requires an object and rejects a
JSON string with ``HTTP 400 {"error":"Value looks like object, but can't find closing
'}' symbol"}``, which fails the follow-up round of every tool-using turn. The harness
therefore carries a decoded object internally and re-encodes per adapter.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from punty.models.base import (
    ChatMessage,
    ModelCatalogEntry,
    ModelRequest,
    ModelToolCall,
)
from punty.models.providers.ollama import OllamaProvider
from punty.models.providers.openai_compatible import OpenAICompatibleProvider
from punty.models.tool_calls import encode_tool_calls, harness_tool_call
from punty.runtime.tool_loop import _provider_call

ARGUMENTS = {"path": "notes/plan.md", "content": "line one\n"}


def _assistant_message() -> ChatMessage:
    call = ModelToolCall(id="call_1", name="workspace.write", arguments=ARGUMENTS)
    return ChatMessage(role="assistant", content="", tool_calls=[_provider_call(call)])


def _request() -> ModelRequest:
    return ModelRequest(
        request_id="modelreq_1",
        workspace_id="ws_1",
        run_id="run_1",
        agent_instance_id="agentinst_1",
        profile="logical/general",
        messages=[
            ChatMessage(role="user", content="write the file"),
            _assistant_message(),
            ChatMessage(
                role="tool",
                name="workspace.write",
                tool_call_id="call_1",
                content='{"ok": true}',
            ),
        ],
        tools=[{"type": "function", "function": {"name": "workspace.write"}}],
    )


def _entry(provider: str, model: str) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        provider=provider,
        model=model,
        profiles={"logical/general"},
        capabilities={"tools"},
    )


def test_runtime_carries_decoded_arguments_not_a_provider_specific_string() -> None:
    call = ModelToolCall(id="call_1", name="workspace.write", arguments=ARGUMENTS)
    carried = _provider_call(call)
    assert carried == harness_tool_call(call)
    assert carried["function"]["arguments"] == ARGUMENTS
    assert not isinstance(carried["function"]["arguments"], str)


def test_encoder_is_idempotent_in_both_directions() -> None:
    canonical = [harness_tool_call(ModelToolCall(id="c", name="t", arguments=ARGUMENTS))]
    as_string = encode_tool_calls(canonical, arguments="json_string")
    assert json.loads(as_string[0]["function"]["arguments"]) == ARGUMENTS
    # Re-encoding an already-encoded payload must not double-serialize.
    assert encode_tool_calls(as_string, arguments="json_string") == as_string
    assert encode_tool_calls(as_string, arguments="object")[0]["function"]["arguments"] == ARGUMENTS
    assert encode_tool_calls(canonical, arguments="object") == canonical


@pytest.mark.asyncio
async def test_ollama_native_sends_tool_call_arguments_as_an_object(monkeypatch) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        for message in body["messages"]:
            for call in message.get("tool_calls", []):
                if isinstance(call["function"]["arguments"], str):
                    # Exactly what the live daemon answers for the OpenAI shape.
                    return httpx.Response(
                        400,
                        request=request,
                        json={
                            "error": ("Value looks like object, but can't find closing '}' symbol")
                        },
                    )
        return httpx.Response(
            200, request=request, json={"message": {"content": "done"}, "done_reason": "stop"}
        )

    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.models.providers.ollama.httpx.AsyncClient",
        lambda **kwargs: original(transport=transport),
    )
    provider = OllamaProvider("http://127.0.0.1:11434")
    response = await provider.invoke(_entry("ollama", "qwen3:8b"), _request())

    assert response.content == "done"
    assistant = next(m for m in bodies[-1]["messages"] if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["function"]["arguments"] == ARGUMENTS


@pytest.mark.asyncio
async def test_openai_compatible_sends_tool_call_arguments_as_a_json_string(
    monkeypatch,
) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            request=request,
            json={
                "id": "resp",
                "choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
                "usage": {},
            },
        )

    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.models.providers.openai_compatible.httpx.AsyncClient",
        lambda **kwargs: original(transport=transport),
    )
    provider = OpenAICompatibleProvider("openai", "https://api.openai.com/v1")
    await provider.invoke(_entry("openai", "gpt-4o-mini"), _request())

    assistant = next(m for m in bodies[-1]["messages"] if m["role"] == "assistant")
    raw = assistant["tool_calls"][0]["function"]["arguments"]
    assert isinstance(raw, str)
    assert json.loads(raw) == ARGUMENTS


@pytest.mark.asyncio
async def test_non_assistant_messages_never_carry_an_empty_tool_calls_key(
    monkeypatch,
) -> None:
    """Ollama rejects unexpected keys on user/system messages in some versions."""

    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200, request=request, json={"message": {"content": "ok"}, "done_reason": "stop"}
        )

    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.models.providers.ollama.httpx.AsyncClient",
        lambda **kwargs: original(transport=transport),
    )
    await OllamaProvider("http://127.0.0.1:11434").invoke(_entry("ollama", "qwen3:8b"), _request())
    for message in bodies[-1]["messages"]:
        if message["role"] != "assistant":
            assert "tool_calls" not in message
