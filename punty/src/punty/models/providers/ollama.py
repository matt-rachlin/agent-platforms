from __future__ import annotations

import os
from time import perf_counter
from typing import Any

import httpx

from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)
from punty.models.providers.openai_compatible import endpoint_class
from punty.models.reasoning import validate_reasoning_effort
from punty.models.routing import normalise_provider_error
from punty.models.tool_calls import encode_tool_calls, normalize_tool_calls


def is_cloud_alias(model_id: str) -> bool:
    """True for an Ollama tag that proxies out to the hosted ollama.com service.

    The local daemon lists these alongside genuinely local models, in both a bare
    ``:cloud`` form (``kimi-k3:cloud``) and a size-qualified form
    (``gpt-oss:120b-cloud``). Classifying one as local would let it satisfy a
    ``local_only`` requirement and would attach the "prompt does not leave the host"
    routing reason to a request that does leave the host, so the suffix check must
    cover the whole tag component rather than only an exact ``:cloud`` match.
    """
    _, separator, tag = model_id.rpartition(":")
    if not separator:
        return False
    # Ollama tags are case-insensitive, so `kimi-k3:Cloud` resolves to the same hosted
    # model as `kimi-k3:cloud`. Comparing the raw tag would let any non-lowercase
    # spelling be registered as local.
    folded = tag.casefold()
    return folded == "cloud" or folded.endswith("-cloud")


class OllamaProvider(ModelProvider):
    """Native Ollama adapter for either a local daemon or ollama.com's cloud host."""

    name = "ollama"

    def __init__(
        self,
        base_url: str,
        *,
        name: str = "ollama",
        api_key_env: str | None = None,
        keep_alive: str = "5m",
        timeout_seconds: float = 300.0,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.keep_alive = keep_alive
        self.timeout_seconds = timeout_seconds

    @property
    def endpoint_class(self) -> str:
        return endpoint_class(self.base_url)

    def _headers(self) -> dict[str, str]:
        key = os.getenv(self.api_key_env) if self.api_key_env else None
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _options(self, entry: ModelCatalogEntry, request: ModelRequest) -> dict[str, Any]:
        """Sampling and context options, catalog defaults overridden per request."""
        options: dict[str, Any] = dict(entry.metadata.get("options", {}))
        max_output = request.metadata.get("max_output_tokens")
        if isinstance(max_output, (int, float)) and max_output > 0:
            options["num_predict"] = int(max_output)
        temperature = request.metadata.get("temperature")
        if isinstance(temperature, (int, float)):
            options["temperature"] = float(temperature)
        options["num_ctx"] = self.context_request(entry)
        return options

    def context_request(self, entry: ModelCatalogEntry) -> int:
        """The ``num_ctx`` this route must ask for.

        Ollama does not default to a model's own window: omitting ``num_ctx`` loads
        the model at the daemon default (4096), and a prompt longer than that is
        truncated server-side with no error and no signal beyond a ``prompt_eval_count``
        smaller than what was sent. Every request therefore states the window the route
        was budgeted against.

        The same value is sent on every request for a route on purpose. Changing
        ``num_ctx`` between calls forces the daemon to unload and reload the model, so
        sizing it to each individual prompt would trade silent truncation for constant
        reload latency.
        """

        override = entry.metadata.get("num_ctx")
        if isinstance(override, (int, float)) and not isinstance(override, bool) and override > 0:
            return int(override)
        return entry.provider_context_request

    async def show_model(self, model: str, *, timeout_seconds: float = 10.0) -> dict[str, Any]:
        """Return authoritative non-inference model facts from Ollama's native API."""

        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.post(
                f"{self.base_url}/api/show",
                json={"model": model},
                headers=self._headers(),
            )
            response.raise_for_status()
            payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def declared_context_length(details: dict[str, Any]) -> int:
        """The window ``/api/show`` reports, or ``0`` when it reports none.

        The key is namespaced by architecture (``qwen3.context_length``,
        ``llama.context_length``), so it is matched by suffix.
        """

        values = [
            int(value)
            for key, value in (details.get("model_info") or {}).items()
            if str(key).endswith(".context_length")
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ]
        return max(values, default=0)

    async def probe_context_slots(
        self, model: str, *, probe_tokens: int = 1_024, timeout_seconds: float = 120.0
    ) -> int:
        """Measure how many sequence slots the daemon divides a loaded window between.

        ``OLLAMA_NUM_PARALLEL`` is not reported by any API surface, yet it decides how
        much of a loaded context one request may use: on a daemon serving two slots, a
        model loaded at ``num_ctx=40960`` truncates a request's prompt at 20480. That
        factor is the difference between a budget that fits and one that is quietly cut
        in half, so it is measured rather than assumed.

        The probe loads the model at a deliberately tiny window and sends a prompt far
        larger than it, so the returned ``prompt_eval_count`` is the per-request
        capacity. Prefill is bounded by that tiny window, which keeps the probe cheap;
        the divisor has been observed to be constant across window sizes.
        """

        # Digit runs tokenize at ~1 token per character, so this reliably exceeds the
        # probe window without needing a large payload.
        oversized = "2026-08-11T17:13:22.167023444-04:00 5578204118 40960 " * (
            max(1, probe_tokens // 20)
        )
        body = {
            "model": model,
            "messages": [{"role": "user", "content": oversized}],
            "stream": False,
            "options": {"num_predict": 1, "num_ctx": probe_tokens},
        }
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.post(
                f"{self.base_url}/api/chat", json=body, headers=self._headers()
            )
            response.raise_for_status()
            payload = response.json()
        usable = int(payload.get("prompt_eval_count", 0) or 0)
        if usable <= 0:
            return 1
        slots = round(probe_tokens / usable)
        # Only a genuine division is believed. A ratio near 1 means the daemon serves
        # the whole window to one request, and anything absurd means the probe did not
        # measure what it intended to.
        return slots if 1 <= slots <= 16 else 1

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            payload = message.model_dump(exclude_none=True)
            if payload.get("tool_calls"):
                # Ollama's native API requires an *object* here.  Sending the OpenAI
                # JSON-string form returns HTTP 400 "Value looks like object, but
                # can't find closing '}' symbol", which fails every tool-using turn
                # on its follow-up round.
                payload["tool_calls"] = encode_tool_calls(payload["tool_calls"], arguments="object")
            else:
                payload.pop("tool_calls", None)
            continuation = message.provider_state.get("ollama_message")
            if message.role == "assistant" and isinstance(continuation, dict):
                thinking = continuation.get("thinking")
                if isinstance(thinking, str) and thinking:
                    payload["thinking"] = thinking
            messages.append(payload)
        body: dict[str, Any] = {
            "model": entry.model,
            "messages": messages,
            "stream": False,
            "keep_alive": self.keep_alive,
        }
        if request.tools:
            body["tools"] = request.tools
        if request.response_schema:
            # Ollama accepts a JSON Schema directly as the `format` constraint.
            body["format"] = request.response_schema
        options = self._options(entry, request)
        if options:
            body["options"] = options
        if request.reasoning_effort is not None:
            validate_reasoning_effort(entry, request.reasoning_effort)
            effort = request.reasoning_effort
            body["think"] = False if effort == "none" else True if effort == "enabled" else effort
        else:
            # Compatibility for existing internal/live probes.  Only a real boolean
            # is accepted; strings and tiers are never coerced through ``bool()``.
            legacy_think = request.metadata.get("think")
            if isinstance(legacy_think, bool):
                body["think"] = legacy_think

        started = perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(
                    f"{self.base_url}/api/chat", json=body, headers=self._headers()
                )
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:  # noqa: BLE001 - normalised and re-raised, never leaked raw
            raise normalise_provider_error(self.name, exc) from None
        latency_ms = int((perf_counter() - started) * 1000)

        response_message = payload.get("message", {}) or {}
        content = response_message.get("content") or ""
        thinking = response_message.get("thinking") or ""
        warnings: list[str] = []
        if not content and thinking:
            # A reasoning model can spend its entire output budget thinking and return
            # no answer at all. That is a successful HTTP call with a useless result;
            # saying so explicitly stops it from reading as a legitimate empty reply.
            warnings.append(
                "model produced reasoning but no answer content; raise max_output_tokens "
                "or choose native reasoning Off when this model supports it"
            )

        input_tokens = int(payload.get("prompt_eval_count", 0) or 0)
        output_tokens = int(payload.get("eval_count", 0) or 0)
        cost = (
            input_tokens * entry.cost_input_per_million / 1_000_000
            + output_tokens * entry.cost_output_per_million / 1_000_000
        )
        tool_calls = response_message.get("tool_calls") or []
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content=content,
            finish_reason=str(payload.get("done_reason") or "stop"),
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                estimated_cost_usd=cost,
            ),
            latency_ms=latency_ms,
            tool_calls=normalize_tool_calls(tool_calls),
            raw_metadata={
                "endpoint_class": self.endpoint_class,
                "api": "ollama.native",
                # The window this call actually ran with, and the per-request capacity
                # it buys. Recorded so a truncated turn can be diagnosed from events
                # instead of re-derived from daemon configuration.
                "num_ctx": options.get("num_ctx"),
                "context_window_tokens": entry.effective_context_tokens,
                "done_reason": payload.get("done_reason"),
                "thinking_chars": len(thinking),
                "tool_calls": tool_calls,
                "total_duration_ns": payload.get("total_duration"),
                "load_duration_ns": payload.get("load_duration"),
                "eval_duration_ns": payload.get("eval_duration"),
                "content_empty": not content,
                "warnings": warnings,
            },
            provider_state=({"ollama_message": {"thinking": thinking}} if thinking else {}),
        )

    async def health(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                tags = await client.get(f"{self.base_url}/api/tags", headers=self._headers())
                loaded = await client.get(f"{self.base_url}/api/ps", headers=self._headers())
        except Exception as exc:  # noqa: BLE001 - health reports, it never raises
            return {"provider": self.name, "healthy": False, "error": type(exc).__name__}
        available: list[str] = []
        if tags.status_code == 200:
            available = [str(item.get("model")) for item in tags.json().get("models", [])]
        resident: list[dict[str, Any]] = []
        if loaded.status_code == 200:
            resident = [
                {
                    "model": item.get("model"),
                    "size_vram": item.get("size_vram"),
                    # MiB is the unit the lease manager budgets in.
                    "vram_mib": int((item.get("size_vram") or 0) / (1024 * 1024)),
                    # The window the daemon *actually loaded*, which is not always the
                    # ``num_ctx`` we asked for: Ollama silently shrinks it when the
                    # model will not otherwise fit in VRAM. A route budgeted at 40960
                    # against a runner serving 6850 truncates every prompt, and this is
                    # the only surface that reports the real figure.
                    "context_length": int(item.get("context_length") or 0),
                }
                for item in loaded.json().get("models", [])
            ]
        return {
            "provider": self.name,
            "healthy": tags.status_code == 200,
            "status": "reachable" if tags.status_code == 200 else "unreachable",
            "status_code": tags.status_code,
            "endpoint_class": self.endpoint_class,
            "models_available": len(available),
            "models_resident": resident,
            "credential_configured": bool(
                os.getenv(self.api_key_env) if self.api_key_env else True
            ),
            "connectivity_tested": True,
        }
