from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from punty.api.app import refresh_ollama_model_capabilities
from punty.api.routers.core import discover_provider_models
from punty.domain import MessageCreate, RunCreate, WorkspaceCreate
from punty.models.base import (
    ChatMessage,
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelToolCall,
)
from punty.models.providers.langchain_chat import LangChainChatProvider
from punty.models.providers.ollama import OllamaProvider
from punty.models.providers.openai_compatible import OpenAICompatibleProvider
from punty.models.reasoning import (
    ReasoningConfigurationError,
    langchain_profile_reasoning_metadata,
    ollama_reasoning_metadata,
    openrouter_reasoning_metadata,
)
from punty.runtime.tool_loop import invoke_with_tools
from punty.tools.builtins import builtin_tools
from tests.model_helpers import events_of_kind, make_request, make_run_and_agent


def _entry(
    provider: str,
    model: str,
    control: str,
    efforts: list[str],
) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        provider=provider,
        model=model,
        profiles={"logical/general"},
        capabilities={"reasoning", "tools"},
        context_tokens=32_000,
        metadata={"reasoning_control": control, "reasoning_efforts": efforts},
    )


def _request(*, effort: str | None, messages: list[ChatMessage] | None = None) -> ModelRequest:
    return ModelRequest(
        request_id="modelreq_reasoning",
        workspace_id="ws_reasoning",
        run_id="run_reasoning",
        agent_instance_id="agent_reasoning",
        profile="logical/general",
        messages=messages or [ChatMessage(role="user", content="Think natively")],
        reasoning_effort=effort,
    )


def test_reasoning_effort_is_a_closed_typed_transport() -> None:
    assert MessageCreate(content="hello", reasoning_effort="enabled").reasoning_effort == "enabled"
    assert MessageCreate(content="hello").reasoning_effort is None
    with pytest.raises(ValidationError):
        MessageCreate(content="hello", reasoning_effort="ultra")


def test_reasoning_metadata_never_coerces_ollama_boolean_to_a_tier() -> None:
    boolean = ollama_reasoning_metadata("team/qwen3:8b", native_capabilities={"thinking"})
    assert boolean["reasoning_efforts"] == ["none", "enabled"]
    gpt_oss = ollama_reasoning_metadata(
        "registry/team/gpt-oss:120b", native_capabilities={"thinking"}
    )
    assert gpt_oss["reasoning_efforts"] == ["low", "medium", "high"]
    assert "none" not in gpt_oss["reasoning_efforts"]


def test_openrouter_uses_exact_catalog_efforts_and_mandatory_semantics() -> None:
    metadata = openrouter_reasoning_metadata(
        {
            "reasoning": {
                "supported_efforts": ["high", "low", "none"],
                "default_effort": "high",
                "mandatory": True,
            }
        }
    )
    assert metadata["reasoning_efforts"] == ["high", "low"]
    assert metadata["reasoning_default"] == "high"
    assert metadata["reasoning_mandatory"] is True


def test_installed_langchain_profiles_are_the_capability_source() -> None:
    pytest.importorskip("langchain_openai")
    pytest.importorskip("langchain_anthropic")
    pytest.importorskip("langchain_google_genai")
    pytest.importorskip("langchain_aws")
    assert langchain_profile_reasoning_metadata("openai", "gpt-5.4")["reasoning_efforts"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
    ]
    assert (
        "max"
        in langchain_profile_reasoning_metadata("anthropic", "claude-opus-4-6")["reasoning_efforts"]
    )
    assert (
        langchain_profile_reasoning_metadata("google_genai", "gemini-3-flash-preview")[
            "reasoning_control"
        ]
        == "google_thinking_level"
    )
    assert (
        langchain_profile_reasoning_metadata("bedrock_converse", "us.anthropic.claude-opus-5")[
            "reasoning_control"
        ]
        == "bedrock_reasoning_effort"
    )


@pytest.mark.asyncio
async def test_ollama_native_body_uses_bool_or_exact_level_without_coercion(monkeypatch) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            request=request,
            json={
                "message": {"content": "done", "thinking": "opaque"},
                "done_reason": "stop",
            },
        )

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.models.providers.ollama.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=transport),
    )
    provider = OllamaProvider("http://127.0.0.1:11434")
    boolean_entry = _entry("ollama", "qwen3:8b", "ollama_think", ["none", "enabled"])
    response = await provider.invoke(boolean_entry, _request(effort="enabled"))
    assert bodies[-1]["think"] is True
    assert response.provider_state["ollama_message"]["thinking"] == "opaque"
    with pytest.raises(ReasoningConfigurationError, match="not supported"):
        await provider.invoke(boolean_entry, _request(effort="medium"))

    level_entry = _entry("ollama", "gpt-oss:20b", "ollama_think", ["low", "medium", "high"])
    await provider.invoke(level_entry, _request(effort="medium"))
    assert bodies[-1]["think"] == "medium"


@pytest.mark.asyncio
async def test_openrouter_native_body_and_opaque_continuation_are_round_tripped(
    monkeypatch,
) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            request=request,
            json={
                "id": "response",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "",
                            "reasoning_details": [{"type": "opaque", "data": "SIGNED"}],
                            "tool_calls": [],
                        },
                    }
                ],
                "usage": {},
            },
        )

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.models.providers.openai_compatible.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=transport),
    )
    provider = OpenAICompatibleProvider(
        "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"
    )
    entry = _entry("openrouter", "vendor/reasoner", "openrouter_reasoning", ["none", "high"])
    first = await provider.invoke(entry, _request(effort="high"))
    assert bodies[-1]["reasoning"] == {"effort": "high"}
    assert "SIGNED" not in json.dumps(first.model_dump(mode="json"))

    assistant = ChatMessage(
        role="assistant",
        content="",
        provider_state=first.provider_state,
    )
    await provider.invoke(
        entry,
        _request(
            effort="high",
            messages=[assistant, ChatMessage(role="tool", content="ok", tool_call_id="call")],
        ),
    )
    assert bodies[-1]["messages"][0]["reasoning_details"] == [{"type": "opaque", "data": "SIGNED"}]


@pytest.mark.asyncio
async def test_openrouter_state_is_not_sent_to_another_compatible_adapter(monkeypatch) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            request=request,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {},
            },
        )

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.models.providers.openai_compatible.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=transport),
    )
    provider = OpenAICompatibleProvider("openai", "https://api.openai.com/v1")
    await provider.invoke(
        ModelCatalogEntry(provider="openai", model="chat", profiles={"logical/general"}),
        _request(
            effort=None,
            messages=[
                ChatMessage(
                    role="assistant",
                    content="",
                    provider_state={"openrouter_reasoning_details": [{"data": "MUST_NOT_CROSS"}]},
                )
            ],
        ),
    )
    assert "reasoning_details" not in bodies[-1]["messages"][0]


@pytest.mark.asyncio
async def test_langchain_uses_native_effort_and_hides_signed_thinking(monkeypatch) -> None:
    pytest.importorskip("langchain_anthropic")
    from langchain_core.messages import AIMessage

    calls: list[tuple[dict[str, Any], list[Any]]] = []
    result = AIMessage(
        content=[
            {"type": "thinking", "thinking": "SECRET", "signature": "SIG"},
            {"type": "text", "text": "VISIBLE"},
        ],
        tool_calls=[],
    )

    class FakeChat:
        def __init__(self, kwargs: dict[str, Any]) -> None:
            self.kwargs = kwargs

        def bind_tools(self, tools: list[dict[str, Any]]) -> FakeChat:
            return self

        async def ainvoke(self, messages: list[Any]) -> AIMessage:
            calls.append((self.kwargs, messages))
            return result

    def fake_init(model: str, *, model_provider: str, **kwargs: Any) -> FakeChat:
        assert model_provider == "anthropic"
        return FakeChat(kwargs)

    monkeypatch.setattr("langchain.chat_models.init_chat_model", fake_init)
    provider = LangChainChatProvider("anthropic")
    entry = _entry(
        "anthropic",
        "claude-opus-4-6",
        "anthropic_output_config_effort",
        ["low", "medium", "high", "max"],
    )
    first = await provider.invoke(entry, _request(effort="medium"))
    assert calls[-1][0]["reasoning_effort"] == "medium"
    assert first.content == "VISIBLE"
    serialized = json.dumps(first.model_dump(mode="json"))
    assert "SECRET" not in serialized
    assert "SIG" not in serialized

    await provider.invoke(
        entry,
        _request(
            effort="medium",
            messages=[
                ChatMessage(
                    role="assistant", content="VISIBLE", provider_state=first.provider_state
                )
            ],
        ),
    )
    restored = calls[-1][1][0]
    assert isinstance(restored, AIMessage)
    assert restored.content[0]["signature"] == "SIG"

    crossed = json.loads(json.dumps(first.provider_state))
    crossed["langchain_ai_message"]["provider"] = "google_genai"
    with pytest.raises(ReasoningConfigurationError, match="cannot cross provider"):
        await provider.invoke(
            entry,
            _request(
                effort="medium",
                messages=[ChatMessage(role="assistant", content="VISIBLE", provider_state=crossed)],
            ),
        )


@pytest.mark.asyncio
async def test_tool_rounds_keep_reasoning_and_pin_the_originating_route() -> None:
    class Models:
        def __init__(self) -> None:
            self.requests: list[ModelRequest] = []

        async def invoke(self, request: ModelRequest) -> ModelResponse:
            self.requests.append(request)
            if len(self.requests) == 1:
                return ModelResponse(
                    request_id=request.request_id,
                    provider="native",
                    model="reasoner",
                    content="",
                    tool_calls=[
                        ModelToolCall(id="call_1", name="workspace.read", arguments={"path": "x"})
                    ],
                    provider_state={"opaque": {"signature": "SIG"}},
                )
            return ModelResponse(
                request_id=request.request_id,
                provider="native",
                model="reasoner",
                content="done",
            )

    class Tools:
        async def invoke(self, request: Any) -> dict[str, Any]:
            return {"result": {"status": "succeeded", "output": "ok"}}

    models = Models()
    manifest = next(item for item in builtin_tools() if item.name == "workspace.read")
    request = _request(effort="high")
    await invoke_with_tools(
        request=request,
        models=models,  # type: ignore[arg-type]
        tools=Tools(),  # type: ignore[arg-type]
        manifests=[manifest],
        granted_names={"workspace.read"},
        correlation_id="corr_reasoning",
    )
    assert models.requests[1].reasoning_effort == "high"
    assert models.requests[1].metadata["model_selection"] == "native:reasoner"
    assert models.requests[1].messages[-2].provider_state == {"opaque": {"signature": "SIG"}}


@pytest.mark.asyncio
async def test_gateway_validates_and_attributes_native_reasoning(state) -> None:
    class NativeProvider(ModelProvider):
        name = "native-test"

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
            return ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=entry.model,
                content="native",
            )

        async def health(self) -> dict[str, Any]:
            return {"provider": self.name, "healthy": True}

    run, agent_id = await make_run_and_agent(state, "reasoning-events")
    state.models.register_provider(NativeProvider())
    entry = _entry("native-test", "reasoner", "native_test", ["low"])
    state.models.register_model(entry)
    request = make_request(
        run,
        agent_id,
        requirements=None,
    ).model_copy(update={"reasoning_effort": "low"})
    await state.models.invoke(request, "corr_reasoning")
    for kind in ("model.route_requested", "model.request_started", "model.request_completed"):
        assert events_of_kind(state, run.id, kind)[-1]["payload"]["reasoning_effort"] == "low"
    with pytest.raises(ReasoningConfigurationError, match="choose one of"):
        state.models.validate_reasoning_selection("native-test:reasoner", "high")


@pytest.mark.asyncio
async def test_message_setting_reaches_runtime_model_request_and_turn_event(state) -> None:
    class CapturingProvider(ModelProvider):
        name = "runtime-native"

        def __init__(self) -> None:
            self.requests: list[ModelRequest] = []

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
            self.requests.append(request)
            return ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=entry.model,
                content="done",
            )

        async def health(self) -> dict[str, Any]:
            return {"provider": self.name, "healthy": True}

    workspace = await state.control.create_workspace(WorkspaceCreate(name="runtime-reasoning"))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Runtime reasoning", model_profile="logical/general"),
    )
    provider = CapturingProvider()
    state.models.register_provider(provider)
    state.models.register_model(_entry("runtime-native", "reasoner", "native_test", ["low"]))
    state.store.update_run_model_profile(run.id, "logical/general", "runtime-native:reasoner")
    await state.runtime.process_message(run.id, "use native low", "discuss", reasoning_effort="low")
    assert provider.requests[-1].reasoning_effort == "low"
    turn = next(event for event in state.journal.list(run.id) if event.event_kind == "turn.started")
    assert turn.payload["reasoning_effort"] == "low"


@pytest.mark.asyncio
async def test_ollama_discovery_and_startup_refresh_use_show_metadata(state, monkeypatch) -> None:
    original_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(
                200,
                request=request,
                json={"models": [{"name": "qwen3:8b", "size": 1, "details": {}}]},
            )
        return httpx.Response(
            200,
            request=request,
            json={"capabilities": ["thinking", "tools"], "model_info": {}},
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "punty.api.routers.core.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=transport),
    )
    discovered = await discover_provider_models("ollama", state)
    assert discovered[0]["capabilities"] == ["tools", "reasoning"]
    assert discovered[0]["metadata"]["reasoning_efforts"] == ["none", "enabled"]

    state.models.register_model(
        ModelCatalogEntry(
            provider="ollama",
            model="qwen3:8b",
            profiles={"logical/general"},
            capabilities={"tools"},
            metadata={"operator_registered": True},
        )
    )

    async def fake_show(model: str, *, timeout_seconds: float = 10.0) -> dict[str, Any]:
        assert model == "qwen3:8b"
        return {"capabilities": ["thinking", "tools"]}

    ollama = state.models.providers["ollama"]
    monkeypatch.setattr(ollama, "show_model", fake_show)
    await refresh_ollama_model_capabilities(state)
    refreshed = next(
        item
        for item in state.models.list_catalog()
        if item.provider == "ollama" and item.model == "qwen3:8b"
    )
    assert "reasoning" in refreshed.capabilities
    assert refreshed.metadata["reasoning_source"] == "ollama_show"
    assert refreshed.metadata["reasoning_efforts"] == ["none", "enabled"]
