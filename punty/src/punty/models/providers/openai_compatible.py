from __future__ import annotations

import os
from ipaddress import ip_address
from time import perf_counter
from typing import Any
from urllib.parse import urlparse

import httpx

from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)
from punty.models.reasoning import (
    ReasoningConfigurationError,
    validate_reasoning_effort,
)
from punty.models.routing import normalise_provider_error
from punty.models.tool_calls import encode_tool_calls, normalize_tool_calls


def endpoint_class(base_url: str) -> str:
    """Classify an endpoint as loopback, private-network, or public.

    The gateway records this so a route is never described as "remote" when the
    traffic in fact stayed on the host, and never as "local" when it left. Route
    explanations that lie about where a prompt went are worse than no explanation.
    """
    host = urlparse(base_url).hostname or ""
    if host in {"localhost", "localhost.localdomain"}:
        return "loopback"
    try:
        address = ip_address(host)
    except ValueError:
        return "public_network"
    if address.is_loopback:
        return "loopback"
    if address.is_private or address.is_link_local:
        return "private_network"
    return "public_network"


class OpenAICompatibleProvider(ModelProvider):
    """Adapter for any endpoint speaking the OpenAI chat-completions wire format.

    Covers hosted OpenAI, OpenRouter, LiteLLM, vLLM, llama-swap, and Ollama's own
    ``/v1`` surface. The credential, when one is configured, is read from the
    environment at call time and placed only in the outbound ``Authorization``
    header: it is never stored on the instance, never echoed into the response, and
    never reaches an error message, because every failure is funnelled through the
    redacting normaliser.
    """

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key_env: str = "OPENAI_API_KEY",
        *,
        timeout_seconds: float = 300.0,
    ) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.timeout_seconds = timeout_seconds

    @property
    def endpoint_class(self) -> str:
        return endpoint_class(self.base_url)

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        api_key = os.getenv(self.api_key_env)
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        return headers

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            payload = message.model_dump(exclude_none=True)
            if payload.get("tool_calls"):
                # OpenAI chat-completions requires ``arguments`` as a JSON string.
                payload["tool_calls"] = encode_tool_calls(
                    payload["tool_calls"], arguments="json_string"
                )
            else:
                payload.pop("tool_calls", None)
            # OpenRouter requires its opaque reasoning_details on the assistant
            # message that proposed a tool call.  Never forward them to a different
            # OpenAI-compatible provider.
            if self.name == "openrouter" and message.role == "assistant":
                details = message.provider_state.get("openrouter_reasoning_details")
                if isinstance(details, list) and details:
                    payload["reasoning_details"] = details
            messages.append(payload)
        body: dict[str, Any] = {
            "model": entry.model,
            "messages": messages,
            "stream": False,
        }
        if request.tools:
            body["tools"] = request.tools
        if request.response_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "agent_response", "schema": request.response_schema},
            }
        max_output = request.metadata.get("max_output_tokens")
        if isinstance(max_output, (int, float)) and max_output > 0:
            body["max_tokens"] = int(max_output)
        temperature = request.metadata.get("temperature")
        if isinstance(temperature, (int, float)):
            body["temperature"] = float(temperature)
        if request.reasoning_effort is not None:
            validate_reasoning_effort(entry, request.reasoning_effort)
            control = entry.metadata.get("reasoning_control")
            if control == "openrouter_reasoning" and self.name == "openrouter":
                body["reasoning"] = {"effort": request.reasoning_effort}
            elif control == "openai_reasoning_effort" and self.name != "openrouter":
                body["reasoning_effort"] = request.reasoning_effort
            else:
                raise ReasoningConfigurationError(
                    f"Reasoning control {control!r} does not match provider {self.name!r}"
                )

        started = perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(
                    f"{self.base_url}/chat/completions", headers=self._headers(), json=body
                )
                response.raise_for_status()
                payload = response.json()
            choice = payload["choices"][0]
        except Exception as exc:  # noqa: BLE001 - normalised and re-raised, never leaked raw
            raise normalise_provider_error(self.name, exc) from None
        latency_ms = int((perf_counter() - started) * 1000)

        response_message = choice.get("message", {}) or {}
        content = response_message.get("content") or ""
        reasoning = (
            response_message.get("reasoning") or response_message.get("reasoning_content") or ""
        )
        reasoning_details = response_message.get("reasoning_details")
        usage = payload.get("usage", {}) or {}
        input_tokens = int(usage.get("prompt_tokens", 0) or 0)
        output_tokens = int(usage.get("completion_tokens", 0) or 0)
        cost = (
            input_tokens * entry.cost_input_per_million / 1_000_000
            + output_tokens * entry.cost_output_per_million / 1_000_000
        )
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content=content,
            finish_reason=str(choice.get("finish_reason") or "stop"),
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=int(usage.get("total_tokens", input_tokens + output_tokens) or 0),
                estimated_cost_usd=cost,
            ),
            latency_ms=latency_ms,
            tool_calls=normalize_tool_calls(response_message.get("tool_calls") or []),
            raw_metadata={
                "api": "openai.chat_completions",
                "endpoint_class": self.endpoint_class,
                "provider_request_id": payload.get("id"),
                "system_fingerprint": payload.get("system_fingerprint"),
                "reasoning_chars": len(reasoning),
                "tool_calls": response_message.get("tool_calls") or [],
                "content_empty": not content,
                "credential_configured": bool(os.getenv(self.api_key_env)),
            },
            provider_state=(
                {"openrouter_reasoning_details": reasoning_details}
                if self.name == "openrouter"
                and isinstance(reasoning_details, list)
                and reasoning_details
                else {}
            ),
        )

    async def health(self) -> dict[str, Any]:
        credential_configured = bool(os.getenv(self.api_key_env))
        credential_required = self.name == "openrouter"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/models", headers=self._headers())
        except Exception as exc:  # noqa: BLE001 - health reports, it never raises
            return {
                "provider": self.name,
                "healthy": False,
                "status": "unreachable",
                "error": type(exc).__name__,
                "endpoint_class": self.endpoint_class,
                "reachable": False,
                "catalog_reachable": False,
                "authenticated": False,
                "credential_configured": credential_configured,
                "invocation_ready": False,
                "connectivity_tested": True,
            }
        model_ids: list[str] = []
        if response.status_code == 200:
            try:
                model_ids = [str(item.get("id")) for item in response.json().get("data", [])]
            except Exception:  # noqa: BLE001 - an unparseable body is still a live endpoint
                model_ids = []
        missing_required_credential = credential_required and not credential_configured
        authenticated = response.is_success and not missing_required_credential
        if missing_required_credential:
            # OpenRouter's model catalog is public. A 200 here proves discovery
            # reachability, not that chat/completions can authenticate.
            status = "missing_credential"
        elif response.is_success:
            status = "authenticated"
        elif response.status_code in {401, 403}:
            status = "authentication_failed"
        elif response.status_code < 500:
            status = "reachable_error"
        else:
            status = "unreachable"
        return {
            "provider": self.name,
            "healthy": response.is_success and not missing_required_credential,
            "status": status,
            "reachable": response.status_code < 500,
            "catalog_reachable": response.is_success,
            "authenticated": authenticated,
            "status_code": response.status_code,
            "endpoint_class": self.endpoint_class,
            "models_available": len(model_ids),
            # The key itself is never included; only whether one is configured.
            "credential_configured": credential_configured,
            "invocation_ready": response.is_success and not missing_required_credential,
            "connectivity_tested": True,
        }
