"""Credentials must never reach logs, events, prompts, or API responses."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
)
from punty.models.leases import LocalInferenceLeaseManager
from punty.models.providers.openai_compatible import (
    OpenAICompatibleProvider,
    endpoint_class,
)
from punty.models.redaction import (
    RedactingLogFilter,
    install_redacting_log_filter,
    is_sensitive_key,
    redact,
    redact_text,
)
from punty.models.routing import normalise_provider_error
from tests.model_helpers import make_request, make_run_and_agent, read_events

# Synthetic credentials only. They are assembled from fragments so that the literal never
# appears in the source text: scripts/check-secrets.py must stay strict enough to fail on a
# real key, and adding a suppression pragma to it would be a way to hide one.
SECRET = "sk-" + "live-4f9c2b7ae1d84c0fa6b3e5d7c9a1f2e6"
OPAQUE_SECRET = "zQ7hV2rTpL9wXsM4nB6kYgD1"


@pytest.fixture()
def secret_env(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("PUNTY_TEST_API_KEY", SECRET)
    monkeypatch.setenv("PUNTY_TEST_ACCESS_TOKEN", OPAQUE_SECRET)
    return SECRET


def test_env_sourced_secret_is_masked_anywhere_in_text(secret_env: str) -> None:
    text = f"POST failed with Authorization: Bearer {SECRET} to https://host/v1"
    result = redact_text(text)
    assert SECRET not in result
    assert "[redacted]" in result


def test_opaque_operator_token_with_no_recognisable_shape_is_masked(secret_env: str) -> None:
    """A token that matches no known pattern is still caught, via the env deny list."""
    assert OPAQUE_SECRET not in redact_text(f"upstream said: key={OPAQUE_SECRET}")


def test_credential_shapes_are_masked_even_without_the_environment() -> None:
    unknown = "sk-" + "proj-AAAABBBBCCCCDDDDEEEEFFFF"
    assert unknown not in redact_text(f"body echoed {unknown}")
    assert "hunter2hunter2" not in redact_text("https://user:hunter2hunter2@proxy.internal/v1")
    assert "abcd1234efgh" not in redact_text("GET /v1/models?api_key=abcd1234efgh")


def test_sensitive_mapping_keys_are_masked_but_token_counters_survive() -> None:
    payload = {
        "authorization": "Bearer whatever",
        "api_key": "anything at all",
        "headers": {"x-api-key": "abc"},
        "input_tokens": 12,
        "output_tokens": 7,
        "total_tokens": 19,
    }
    result = redact(payload)
    assert result["authorization"] == "[redacted]"
    assert result["api_key"] == "[redacted]"
    assert result["headers"]["x-api-key"] == "[redacted]"
    assert result["input_tokens"] == 12
    assert result["total_tokens"] == 19
    assert is_sensitive_key("token") and not is_sensitive_key("total_tokens")


def test_log_filter_redacts_message_args_and_exception_text(secret_env: str) -> None:
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage() + (record.exc_text or ""))

    handler = Capture()
    logger = logging.getLogger("punty.test.redaction")
    logger.handlers = [handler]
    logger.propagate = False
    install_redacting_log_filter(logger)
    assert any(isinstance(item, RedactingLogFilter) for item in handler.filters)

    logger.error("calling provider with key %s", SECRET)
    logger.error(f"inline {SECRET} interpolated")
    logger.handlers = []

    assert records, "handler captured nothing"
    for line in records:
        assert SECRET not in line
    assert any("[redacted]" in line for line in records)


class LeakyProvider(ModelProvider):
    """A provider whose upstream error body echoes the credential back at us.

    This is the realistic leak: not our own logging, but a misconfigured gateway
    quoting the Authorization header in its 401 response.
    """

    name = "leaky"

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        response = httpx.Response(
            500,
            text=json.dumps(
                {"error": f"upstream rejected Authorization: Bearer {SECRET}", "key": SECRET}
            ),
            request=httpx.Request("POST", f"https://svc.invalid/v1/chat?api_key={SECRET}"),
        )
        raise normalise_provider_error(
            self.name,
            httpx.HTTPStatusError("boom", request=response.request, response=response),
        )

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True, "api_key": SECRET}


async def test_no_credential_reaches_any_event_payload(state, secret_env: str) -> None:
    state.models.catalog = []
    state.models.leases = LocalInferenceLeaseManager(max_concurrent=1, probe=None)
    run, agent_id = await make_run_and_agent(state)
    state.models.register_provider(LeakyProvider())
    state.models.register_model(
        ModelCatalogEntry(
            provider="leaky",
            model="leaky-1",
            profiles={"logical/general"},
            context_tokens=64_000,
            priority=10,
        )
    )
    with pytest.raises(RuntimeError) as raised:
        await state.models.invoke(make_request(run, agent_id), "corr_redaction")

    # Not in the raised error the runtime will surface to the agent.
    assert SECRET not in str(raised.value)

    events = read_events(state, run.id)
    assert events, "no events were recorded"
    serialised = json.dumps([event["payload"] for event in events])
    assert SECRET not in serialised
    assert OPAQUE_SECRET not in serialised
    failed = [event for event in events if event["event_kind"] == "model.request_failed"]
    assert failed
    assert "[redacted]" in failed[0]["payload"]["error_message"]


async def test_no_credential_reaches_the_health_api_response(state, secret_env: str) -> None:
    state.models.register_provider(LeakyProvider())
    results = await state.models.health()
    serialised = json.dumps(results)
    assert SECRET not in serialised
    leaky = next(item for item in results if item["provider"] == "leaky")
    assert leaky["api_key"] == "[redacted]"


def test_openai_compatible_provider_never_stores_or_returns_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUNTY_TEST_API_KEY", SECRET)
    provider = OpenAICompatibleProvider(
        "compat", "https://svc.invalid/v1", api_key_env="PUNTY_TEST_API_KEY"
    )
    # The key is read at call time, never held on the instance.
    assert SECRET not in json.dumps({key: str(value) for key, value in provider.__dict__.items()})
    headers = provider._headers()
    assert headers["authorization"] == f"Bearer {SECRET}", "the real key must reach the wire"
    # ...but the same header dict is unrecognisable once redacted for telemetry.
    assert SECRET not in json.dumps(redact(headers))


async def test_credential_is_not_placed_in_a_url_query_string(secret_env: str) -> None:
    """The adapter authenticates with a header; the URL must stay credential-free."""
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    provider = OpenAICompatibleProvider(
        "compat", "https://svc.invalid/v1", api_key_env="PUNTY_TEST_API_KEY"
    )
    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    class PatchedClient(original):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    httpx.AsyncClient = PatchedClient  # type: ignore[misc]
    try:
        entry = ModelCatalogEntry(
            provider="compat", model="m", profiles={"logical/general"}, context_tokens=8_000
        )
        request = ModelRequest(
            request_id="modelreq_test",
            workspace_id="ws_test",
            run_id="run_test",
            agent_instance_id="agentinst_test",
            profile="logical/general",
            messages=[],
        )
        response = await provider.invoke(entry, request)
    finally:
        httpx.AsyncClient = original  # type: ignore[misc]

    assert SECRET not in seen["url"]
    assert seen["auth"] == f"Bearer {SECRET}"
    assert SECRET not in json.dumps(response.model_dump(mode="json"))
    assert response.raw_metadata["credential_configured"] is True


def test_endpoint_class_is_reported_honestly() -> None:
    assert endpoint_class("http://127.0.0.1:11434/v1") == "loopback"
    assert endpoint_class("http://localhost:14000/v1") == "loopback"
    assert endpoint_class("http://192.168.1.10:8080/v1") == "private_network"
    assert endpoint_class("https://api.openai.com/v1") == "public_network"


def test_redaction_does_not_degrade_quadratically_on_large_payloads() -> None:
    """Redaction runs on every event append, including 32 KB tool results.

    The URL-userinfo pattern's scheme prefix was unbounded, so a long run of letters
    made it retry from every offset: 60 KB of plain text cost 9 seconds, and a context
    payload could stall a turn outright. The bound is generous enough that only a
    return of the quadratic behaviour can trip it.
    """

    import time

    text = "y" * 60_000
    started = time.perf_counter()
    redact_text(text)
    assert time.perf_counter() - started < 1.0


def test_url_userinfo_credentials_are_still_masked() -> None:
    for url, expected in (
        ("https://user:hunter2@example.com/x", "https://user:[redacted]@example.com/x"),
        ("postgresql://admin:pw@db/harness", "postgresql://admin:[redacted]@db/harness"),
        ("mongodb+srv://a:b@cluster", "mongodb+srv://a:[redacted]@cluster"),
    ):
        assert redact_text(url) == expected


def test_api_surface_does_not_expose_credentials(harness_env, secret_env: str) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        for path in ("/api/v1/models", "/api/v1/models/health", "/api/v1/models/leases"):
            response = client.get(path)
            assert response.status_code == 200, path
            assert SECRET not in response.text
            assert OPAQUE_SECRET not in response.text
