from __future__ import annotations

import importlib.util
import os
from time import perf_counter
from typing import Any

from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)
from punty.models.reasoning import (
    ReasoningConfigurationError,
    reasoning_request_kwargs,
    supported_reasoning_efforts,
)
from punty.models.tool_calls import encode_tool_calls, normalize_tool_calls

_INTEGRATION_MODULES = {
    "openai": "langchain_openai",
    "anthropic": "langchain_anthropic",
    "google_genai": "langchain_google_genai",
    "bedrock_converse": "langchain_aws",
}

_CREDENTIAL_ENVIRONMENTS = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "google_genai": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
}

_AWS_CONFIGURATION_HINTS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_PROFILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)


def provider_credential_configured(provider: str) -> bool:
    """Return a non-secret configuration hint without resolving remote credentials.

    Bedrock uses the AWS default credential chain, which can also resolve an EC2 role
    through IMDS with no environment marker at all. Consequently ``False`` means only
    "not detected locally", never "AWS authentication cannot work".
    """
    if provider == "bedrock_converse":
        return any(os.getenv(name) for name in _AWS_CONFIGURATION_HINTS)
    return any(os.getenv(name) for name in _CREDENTIAL_ENVIRONMENTS.get(provider, ()))


class LangChainChatProvider(ModelProvider):
    """Optional cloud/model provider through LangChain's current chat-model factory.

    The adapter is registered only after the `agents` extra is installed and a concrete
    model is configured. Agent definitions remain provider-neutral; the Model Gateway
    still owns route choice, fallback, usage attribution and canonical events.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.integration_module = _INTEGRATION_MODULES.get(name)
        try:
            from langchain.chat_models import init_chat_model  # noqa: F401
        except ImportError:
            self._available = False
        else:
            self._available = (
                self.integration_module is None
                or importlib.util.find_spec(self.integration_module) is not None
            )

    @property
    def available(self) -> bool:
        return self._available

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        if not self._available:
            raise RuntimeError("LangChain provider extras are not installed")
        from langchain.chat_models import init_chat_model
        from langchain_core.messages import AIMessage

        kwargs = dict(entry.metadata.get("model_kwargs", {}))
        if request.reasoning_effort is not None:
            kwargs.update(reasoning_request_kwargs(entry, request.reasoning_effort))
            if self.name == "bedrock_converse" and "profile" not in kwargs:
                # Regional/inference-profile Bedrock IDs are normalized by the
                # adapter, while its static registry may be keyed by the base ID.
                # Carry the exact levels already proven in our route metadata so
                # LangChain applies (and re-validates) its native translation.
                kwargs["profile"] = {
                    "reasoning_effort_levels": list(supported_reasoning_efforts(entry))
                }
        # bind_tools/with_structured_output return a Runnable, not the BaseChatModel they were
        # called on, so the binding chain has to be typed as the wider Runnable protocol.
        model: Any = init_chat_model(entry.model, model_provider=self.name, **kwargs)
        messages: list[Any] = []
        for message in request.messages:
            continuation = message.provider_state.get("langchain_ai_message")
            if message.role == "assistant" and isinstance(continuation, dict):
                # This preserves Anthropic signed thinking blocks, Gemini thought
                # signatures, and Bedrock provider blocks without interpreting or
                # serializing them into canonical events.
                if continuation.get("provider") != self.name:
                    raise ReasoningConfigurationError(
                        "opaque model continuation state cannot cross provider adapters"
                    )
                messages.append(AIMessage.model_validate(continuation.get("message")))
            elif message.role == "assistant" and message.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": message.content,
                        # ``_create_message_from_message_type`` converts the OpenAI
                        # wire shape into LangChain's ``ToolCall`` and accepts either
                        # encoding; the decoded object is the canonical one and skips
                        # a needless serialize/parse round trip.
                        "tool_calls": encode_tool_calls(message.tool_calls, arguments="object"),
                    }
                )
            elif message.role == "tool":
                messages.append(
                    {
                        "role": "tool",
                        "content": message.content,
                        "tool_call_id": message.tool_call_id,
                        "name": message.name,
                    }
                )
            else:
                messages.append((message.role, message.content))
        if request.tools:
            model = model.bind_tools(request.tools)
        if request.response_schema:
            model = model.with_structured_output(request.response_schema)
        started = perf_counter()
        result = await model.ainvoke(messages)
        latency_ms = int((perf_counter() - started) * 1000)
        if isinstance(result, AIMessage):
            # ``AIMessage.text`` extracts only user-visible text.  Stringifying raw
            # content blocks would leak Anthropic thinking/signature blocks or Gemini
            # thought signatures into the transcript and canonical events.
            content: str = str(result.text)
        else:
            content_value = getattr(result, "content", result)
            content = content_value if isinstance(content_value, str) else str(content_value)
        usage_raw: dict[str, Any] = getattr(result, "usage_metadata", None) or {}
        input_tokens = int(usage_raw.get("input_tokens", 0) or 0)
        output_tokens = int(usage_raw.get("output_tokens", 0) or 0)
        cost = (
            input_tokens * entry.cost_input_per_million / 1_000_000
            + output_tokens * entry.cost_output_per_million / 1_000_000
        )
        provider_state: dict[str, Any] = {}
        if isinstance(result, AIMessage):
            provider_state["langchain_ai_message"] = {
                "provider": self.name,
                "message": result.model_dump(mode="json"),
            }
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content=content,
            finish_reason=str(
                getattr(result, "response_metadata", {}).get("finish_reason", "stop")
            ),
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                estimated_cost_usd=cost,
            ),
            latency_ms=latency_ms,
            tool_calls=normalize_tool_calls(getattr(result, "tool_calls", None) or []),
            raw_metadata={
                "response_metadata": getattr(result, "response_metadata", {}),
                "tool_calls": getattr(result, "tool_calls", None) or [],
            },
            provider_state=provider_state,
        )

    async def health(self) -> dict[str, Any]:
        configured = provider_credential_configured(self.name)
        if not self._available:
            status = "missing_optional_dependency"
        elif self.name == "bedrock_converse" and not configured:
            status = "aws_default_chain_unverified"
        elif not configured:
            status = "missing_credential"
        else:
            status = "configured_unverified"
        return {
            "provider": self.name,
            # This is a configuration health report, not a billable inference probe.
            "healthy": self._available and (configured or self.name == "bedrock_converse"),
            "status": status,
            "adapter": "langchain.init_chat_model",
            "integration_module": self.integration_module,
            "dependency_available": self._available,
            "credential_configured": configured,
            "connectivity_tested": False,
        }
