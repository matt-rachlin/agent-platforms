import pytest

from claw.llm.client import OllamaClient
from claw.llm.types import ChatMessage, ChatRequest


@pytest.mark.asyncio
async def test_ollama_chat_stream():
    client = OllamaClient("http://localhost:11434")
    try:
        request = ChatRequest(
            model="qwen2.5-coder:7b",
            messages=[ChatMessage(role="user", content="Say hello in one word.")],
        )
        chunks = []
        async for chunk in client.chat_stream(request):
            chunks.append(chunk.content)
            if chunk.done:
                break
        response = "".join(chunks)
        assert len(response) > 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ollama_chat_non_streaming():
    client = OllamaClient("http://localhost:11434")
    try:
        request = ChatRequest(
            model="qwen2.5-coder:7b",
            messages=[ChatMessage(role="user", content="Say hello in one word.")],
        )
        response = await client.chat(request)
        assert response.message.role == "assistant"
        assert len(response.message.content) > 0
    finally:
        await client.close()
