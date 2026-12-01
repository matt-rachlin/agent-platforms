from __future__ import annotations

import httpx
import pytest

from punty.api.routers.core import (
    discover_provider_models,
    list_model_providers,
    register_model,
    update_run,
)
from punty.domain import RunCreate, RunUpdate, WorkspaceCreate
from punty.models.providers.langchain_chat import (
    LangChainChatProvider,
    provider_credential_configured,
)
from punty.models.providers.ollama import OllamaProvider, is_cloud_alias
from punty.models.providers.openai_compatible import OpenAICompatibleProvider


def test_langchain_provider_requires_its_integration_package(monkeypatch) -> None:
    monkeypatch.setattr(
        "punty.models.providers.langchain_chat.importlib.util.find_spec",
        lambda name: None,
    )
    assert LangChainChatProvider("google_genai").available is False
    assert LangChainChatProvider("bedrock_converse").available is False


def test_google_accepts_either_supported_key_name(monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "configured-not-secret-output")
    assert provider_credential_configured("google_genai") is True


def test_ollama_cloud_reports_public_endpoint_provenance() -> None:
    assert OllamaProvider("http://127.0.0.1:11434").endpoint_class == "loopback"
    assert (
        OllamaProvider(
            "https://ollama.com", name="ollama-cloud", api_key_env="OLLAMA_API_KEY"
        ).endpoint_class
        == "public_network"
    )


@pytest.mark.asyncio
async def test_openai_compatible_unauthorized_health_is_not_healthy(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "configured-not-secret-output")
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(401, json={"error": "unauthorized"}, request=request)
    )
    monkeypatch.setattr(
        "punty.models.providers.openai_compatible.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=transport),
    )
    report = await OpenAICompatibleProvider(
        "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"
    ).health()
    assert report["reachable"] is True
    assert report["authenticated"] is False
    assert report["healthy"] is False
    assert report["status"] == "authentication_failed"


@pytest.mark.asyncio
async def test_openrouter_public_catalog_is_not_invocation_health_without_key(
    monkeypatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"data": [{"id": "vendor/public-model"}]},
            request=request,
        )
    )
    monkeypatch.setattr(
        "punty.models.providers.openai_compatible.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=transport),
    )

    report = await OpenAICompatibleProvider(
        "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"
    ).health()

    assert report["reachable"] is True
    assert report["catalog_reachable"] is True
    assert report["models_available"] == 1
    assert report["credential_configured"] is False
    assert report["authenticated"] is False
    assert report["invocation_ready"] is False
    assert report["healthy"] is False
    assert report["status"] == "missing_credential"


@pytest.mark.asyncio
async def test_registration_owns_locality_and_preserves_empty_capabilities(
    state, monkeypatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "configured-not-secret-output")
    entry = register_model(
        {
            "provider": "openrouter",
            "model": "vendor/model",
            "profiles": ["logical/general"],
            "capabilities": [],
            "context_tokens": 16_000,
            "local": True,
        },
        state,
    )
    assert entry.local is False
    assert entry.capabilities == set()


@pytest.mark.asyncio
async def test_bedrock_discovery_does_not_invent_tool_support(state, monkeypatch) -> None:
    pytest.importorskip("boto3")

    class BedrockClient:
        def list_foundation_models(self, **kwargs):
            assert kwargs == {"byOutputModality": "TEXT"}
            return {
                "modelSummaries": [
                    {"modelId": "vendor.model-v1", "modelName": "Model", "providerName": "Vendor"}
                ]
            }

    monkeypatch.setattr("boto3.client", lambda name: BedrockClient())
    models = await discover_provider_models("bedrock_converse", state)
    assert models[0]["capabilities"] == []
    assert "verify Converse" in models[0]["description"]


@pytest.mark.asyncio
async def test_exact_model_selection_must_support_selected_profile(state) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="provider-selection"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Provider selection"))
    state.models.register_model(
        state.models.list_catalog()[0].model_copy(
            update={
                "provider": "fake",
                "model": "profile-specific",
                "profiles": {"logical/general"},
                "enabled": True,
                "healthy": True,
            }
        )
    )
    with pytest.raises(ValueError, match="does not support profile"):
        await update_run(
            run.id,
            RunUpdate(
                model_profile="logical/coding-large",
                model_selection="fake:profile-specific",
            ),
            state,
        )


def test_provider_inventory_matches_optional_adapter_availability(state) -> None:
    inventory = {item["id"]: item for item in list_model_providers(state)}
    for name in ("anthropic", "google_genai", "bedrock_converse"):
        assert inventory[name]["adapter_registered"] == LangChainChatProvider(name).available


@pytest.mark.parametrize(
    "model_id,cloud",
    [
        ("kimi-k3:cloud", True),
        ("kimi-k3:Cloud", True),
        ("kimi-k3:CLOUD", True),
        ("gpt-oss:120B-Cloud", True),
        ("GPT-OSS:120B-CLOUD", True),
        ("gpt-oss:120b-cloud", True),
        ("mistral-large-3:675b-cloud", True),
        ("qwen3:8b", False),
        ("llama3.1:8b-instruct-q4_K_M", False),
        ("nyx:latest", False),
        ("hf.co/unsloth/Qwen3.5-9B-GGUF:Q5_K_M", False),
        ("cloud", False),
    ],
)
def test_hosted_ollama_aliases_are_recognised_in_every_published_form(
    model_id: str, cloud: bool
) -> None:
    assert is_cloud_alias(model_id) is cloud


def test_registering_a_hosted_alias_does_not_claim_local_privacy(state) -> None:
    """A loopback daemon still proxies ``*-cloud`` tags off the host.

    Treating one as local would let it satisfy a ``local_only`` requirement and would
    attach the "prompt does not leave the host" routing reason to a request that does.
    """
    hosted = register_model(
        {
            "provider": "ollama",
            "model": "gpt-oss:120b-cloud",
            "profiles": ["logical/general"],
            "context_tokens": 32_000,
            "local": True,
        },
        state,
    )
    assert hosted.local is False
    assert hosted.metadata["privacy_class"] == "workspace"

    on_host = register_model(
        {
            "provider": "ollama",
            "model": "qwen3:8b",
            "profiles": ["logical/general"],
            "context_tokens": 32_000,
        },
        state,
    )
    assert on_host.local is True
    assert on_host.metadata["privacy_class"] == "restricted"


@pytest.mark.parametrize(
    "configured,on_host",
    [("qwen3:8b", True), ("gpt-oss:120b-cloud", False)],
)
def test_bootstrap_ollama_route_advertises_locality_from_the_model_id(
    harness_env, monkeypatch, configured: str, on_host: bool
) -> None:
    """The startup route must not advertise on-host inference for a hosted alias."""
    from punty.api.app import build_state
    from punty.config import get_settings

    monkeypatch.setenv("OLLAMA_MODEL", configured)
    get_settings.cache_clear()
    try:
        state = build_state()
        entry = next(
            item
            for item in state.models.list_catalog()
            if item.provider == "ollama" and item.model == configured
        )
        assert entry.local is on_host
        assert ("logical/local-private" in entry.profiles) is on_host
        assert entry.metadata["privacy_class"] == ("restricted" if on_host else "workspace")
    finally:
        get_settings.cache_clear()
