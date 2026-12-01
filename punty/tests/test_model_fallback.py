"""Fallback records every attempt, and never widens the request's own constraints.

All providers here are fakes: no external service and no billing is involved.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelUsage,
)
from punty.models.leases import LocalInferenceLeaseManager
from punty.models.routing import AttemptOutcome, ModelErrorClass
from tests.model_helpers import events_of_kind, make_request, make_run_and_agent, read_events

VOCABULARY = set(
    kind
    for group in json.loads(
        (Path(__file__).resolve().parents[1] / "schemas" / "event-vocabulary.json").read_text()
    )["groups"].values()
    for kind in group
)


class ScriptedProvider(ModelProvider):
    """A provider that fails a fixed number of times, then succeeds."""

    def __init__(self, name: str, *, failures: int = 0, error: Exception | None = None) -> None:
        self.name = name
        self.remaining_failures = failures
        self.error = error or RuntimeError("scripted transient failure")
        self.calls = 0

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self.remaining_failures > 0:
            self.remaining_failures -= 1
            raise self.error
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content=f"answer from {self.name}",
            usage=ModelUsage(
                input_tokens=11, output_tokens=7, total_tokens=18, estimated_cost_usd=0.25
            ),
            latency_ms=3,
        )

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True}


def register(state: Any, provider: ModelProvider, **entry: Any) -> ModelCatalogEntry:
    state.models.register_provider(provider)
    catalog_entry = ModelCatalogEntry(provider=provider.name, **entry)
    state.models.register_model(catalog_entry)
    return catalog_entry


@pytest.fixture()
def clean_gateway(state):
    """A gateway with an empty catalog and no GPU probe, so tests control every route."""
    state.models.catalog = []
    state.models.leases = LocalInferenceLeaseManager(max_concurrent=1, probe=None)
    return state


async def test_fallback_records_every_attempt_as_canonical_events(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    failing = ScriptedProvider("flaky-primary", failures=1)
    healthy = ScriptedProvider("steady-secondary")
    register(
        state,
        failing,
        model="primary-1",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )
    register(
        state,
        healthy,
        model="secondary-1",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=20,
    )

    request = make_request(run, agent_id)
    response = await state.models.invoke(request, "corr_fallback")

    assert response.provider == "steady-secondary"
    assert failing.calls == 1 and healthy.calls == 1

    attempts = response.raw_metadata["route_attempts"]
    assert [(item["provider"], item["outcome"]) for item in attempts] == [
        ("flaky-primary", str(AttemptOutcome.FAILED)),
        ("steady-secondary", str(AttemptOutcome.SUCCEEDED)),
    ]
    # Every attempt carries provider, model, outcome, and latency.
    for item in attempts:
        assert item["model"]
        assert item["latency_ms"] >= 0
    assert attempts[0]["error_class"] == str(ModelErrorClass.UNKNOWN)

    events = read_events(state, run.id)
    kinds = [event["event_kind"] for event in events]
    for required in (
        "model.route_requested",
        "model.route_selected",
        "model.request_started",
        "model.request_failed",
        "model.fallback_started",
        "model.request_completed",
        "model.usage_recorded",
    ):
        assert required in kinds, f"{required} missing from {kinds}"

    # Only vocabulary kinds are emitted; nothing was invented for fallback.
    assert {kind for kind in kinds if kind.startswith("model.")} <= VOCABULARY

    # One route_selected and one request_started per provider attempt.
    selected = events_of_kind(state, run.id, "model.route_selected")
    assert [event["payload"]["provider"] for event in selected] == [
        "flaky-primary",
        "steady-secondary",
    ]
    started = events_of_kind(state, run.id, "model.request_started")
    assert [event["payload"]["provider"] for event in started] == [
        "flaky-primary",
        "steady-secondary",
    ]

    failed = events_of_kind(state, run.id, "model.request_failed")
    assert len(failed) == 1
    assert failed[0]["payload"]["provider"] == "flaky-primary"
    assert failed[0]["payload"]["latency_ms"] >= 0
    assert failed[0]["payload"]["error_class"] == str(ModelErrorClass.UNKNOWN)

    fallback = events_of_kind(state, run.id, "model.fallback_started")
    assert len(fallback) == 1
    assert fallback[0]["payload"]["provider"] == "steady-secondary"
    assert fallback[0]["payload"]["previous_attempts"][0]["provider"] == "flaky-primary"

    # Usage is attributed to the run, the agent instance, and the model request.
    usage = events_of_kind(state, run.id, "model.usage_recorded")[0]
    assert usage["payload"]["run_id"] == run.id
    assert usage["payload"]["agent_instance_id"] == agent_id
    assert usage["payload"]["request_id"] == request.request_id
    assert usage["payload"]["total_tokens"] == 18
    assert usage["agent_instance_id"] == agent_id
    assert state.store.get_run(run.id).spent_usd == pytest.approx(0.25)

    # Every model event shares the caller's correlation ID.
    assert {
        event["correlation_id"] for event in events if event["event_kind"].startswith("model.")
    } == {"corr_fallback"}


async def test_health_change_is_emitted_when_a_provider_starts_failing(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    register(
        state,
        ScriptedProvider("degrading", failures=1),
        model="m",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )
    register(
        state,
        ScriptedProvider("backup"),
        model="m2",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=20,
    )
    await state.models.invoke(make_request(run, agent_id), "corr_health")
    health_events = events_of_kind(state, run.id, "model.health_changed")
    assert [event["payload"]["provider"] for event in health_events] == ["degrading"]
    assert health_events[0]["payload"]["healthy"] is False


async def test_client_side_bad_request_never_marks_the_provider_unhealthy(
    clean_gateway,
) -> None:
    """A 400 caused by our own payload is not evidence about the route's health.

    Counting it would emit a false ``model.health_changed`` and deprioritise a
    perfectly healthy provider for every other run sharing the gateway.
    """

    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    malformed = httpx.HTTPStatusError(
        "400",
        request=httpx.Request("POST", "http://provider.invalid/api/chat"),
        response=httpx.Response(
            400, json={"error": "Value looks like object, but can't find closing '}' symbol"}
        ),
    )
    register(
        state,
        ScriptedProvider("local-native", failures=1, error=malformed),
        model="m",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )

    with pytest.raises(RuntimeError):
        await state.models.invoke(make_request(run, agent_id), "corr_client_error")

    kinds = [event["event_kind"] for event in read_events(state, run.id)]
    assert "model.request_failed" in kinds
    assert "model.health_changed" not in kinds
    # Routing order is untouched, so an unrelated run is not penalised.
    assert state.models._provider_failures["local-native"] == 0
    failed = events_of_kind(state, run.id, "model.request_failed")[0]
    assert failed["payload"]["error_class"] == str(ModelErrorClass.INVALID_REQUEST)


async def test_rate_limited_attempt_emits_the_rate_limited_kind(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    throttled = httpx.HTTPStatusError(
        "429",
        request=httpx.Request("POST", "http://provider.invalid/chat"),
        response=httpx.Response(429),
    )
    register(
        state,
        ScriptedProvider("throttled", failures=1, error=throttled),
        model="m",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )
    register(
        state,
        ScriptedProvider("spare"),
        model="m2",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=20,
    )
    response = await state.models.invoke(make_request(run, agent_id), "corr_rate")
    assert response.provider == "spare"
    rate_limited = events_of_kind(state, run.id, "model.rate_limited")
    assert len(rate_limited) == 1
    assert rate_limited[0]["payload"]["scope"] == "provider"
    assert rate_limited[0]["payload"]["status_code"] == 429


async def test_non_retryable_error_stops_the_chain(clean_gateway) -> None:
    """A 403 is a property of the request, so failing over would only repeat it."""
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    denied = httpx.HTTPStatusError(
        "403",
        request=httpx.Request("POST", "http://provider.invalid/chat"),
        response=httpx.Response(403),
    )
    register(
        state,
        ScriptedProvider("denied", failures=1, error=denied),
        model="m",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )
    never = ScriptedProvider("never-tried")
    register(
        state,
        never,
        model="m2",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=20,
    )
    with pytest.raises(RuntimeError):
        await state.models.invoke(make_request(run, agent_id), "corr_denied")
    assert never.calls == 0
    assert events_of_kind(state, run.id, "model.fallback_started") == []


async def test_fallback_preserves_local_only_and_provider_deny(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    register(
        state,
        ScriptedProvider("local-flaky", failures=1),
        model="local-m",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=True,
        priority=10,
        metadata={"vram_mib": 0},
    )
    remote = ScriptedProvider("remote-tempting")
    register(
        state,
        remote,
        model="remote-m",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=False,
        priority=20,
    )
    request = make_request(
        run,
        agent_id,
        requirements=ModelRequirements(local_only=True, min_context_tokens=8_000),
    )
    with pytest.raises(RuntimeError):
        await state.models.invoke(request, "corr_local_only")
    # The remote route was never even considered as a fallback.
    assert remote.calls == 0
    selected = events_of_kind(state, run.id, "model.route_selected")
    assert all(event["payload"]["provider"] == "local-flaky" for event in selected)


async def test_fallback_preserves_privacy_class(clean_gateway) -> None:
    """A restricted-class prompt may not fall back onto a workspace-class route."""
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    register(
        state,
        ScriptedProvider("private-flaky", failures=1),
        model="p",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=True,
        priority=10,
        metadata={"vram_mib": 0, "privacy_class": "restricted"},
    )
    leaky = ScriptedProvider("workspace-class")
    register(
        state,
        leaky,
        model="w",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=False,
        priority=20,
        metadata={"privacy_class": "workspace"},
    )
    request = make_request(
        run,
        agent_id,
        requirements=ModelRequirements(privacy_class="restricted", min_context_tokens=8_000),
    )
    with pytest.raises(RuntimeError):
        await state.models.invoke(request, "corr_privacy")
    assert leaky.calls == 0


async def test_fallback_preserves_cost_ceiling(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    register(
        state,
        ScriptedProvider("cheap-flaky", failures=1),
        model="cheap",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )
    expensive = ScriptedProvider("expensive")
    register(
        state,
        expensive,
        model="pricey",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=20,
        cost_input_per_million=500.0,
        cost_output_per_million=1_500.0,
    )
    request = make_request(
        run,
        agent_id,
        requirements=ModelRequirements(max_cost_usd=0.0001, min_context_tokens=8_000),
    )
    with pytest.raises(RuntimeError):
        await state.models.invoke(request, "corr_cost")
    assert expensive.calls == 0


async def test_fallback_can_be_disabled_by_request_policy(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    register(
        state,
        ScriptedProvider("only-hope", failures=1),
        model="m",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=10,
    )
    spare = ScriptedProvider("spare")
    register(
        state,
        spare,
        model="m2",
        profiles={"logical/general"},
        context_tokens=64_000,
        priority=20,
    )
    request = make_request(run, agent_id, metadata={"fallback_allowed": False})
    with pytest.raises(RuntimeError):
        await state.models.invoke(request, "corr_nofallback")
    assert spare.calls == 0


async def test_lease_refusal_is_recorded_as_an_attempt_and_falls_back(clean_gateway) -> None:
    """A GPU-starved local route is a recorded refusal, then a clean fallback."""
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    gpu_model = ScriptedProvider("gpu-local")
    register(
        state,
        gpu_model,
        model="qwen-like",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=True,
        priority=10,
        metadata={"vram_mib": 6_144, "privacy_class": "restricted"},
    )
    register(
        state,
        ScriptedProvider("cpu-fallback"),
        model="small",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=True,
        priority=20,
        metadata={"vram_mib": 0, "privacy_class": "restricted"},
    )
    # Hold the only lease so the GPU route cannot be admitted.
    held = await state.models.leases.acquire(provider="other", model="already-loaded")
    try:
        response = await state.models.invoke(make_request(run, agent_id), "corr_lease")
    finally:
        await state.models.leases.release(held)

    assert response.provider == "cpu-fallback"
    assert gpu_model.calls == 0, "the GPU route must never be invoked without a lease"

    attempts = response.raw_metadata["route_attempts"]
    assert attempts[0]["outcome"] == str(AttemptOutcome.REFUSED)
    assert attempts[0]["error_class"] == str(ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE)
    assert attempts[0]["detail"]["reason"] == "concurrency_limit"

    rate_limited = events_of_kind(state, run.id, "model.rate_limited")
    assert len(rate_limited) == 1
    assert rate_limited[0]["payload"]["scope"] == "local_inference_lease"
    # No request_started event for a route that never reached its provider.
    started = events_of_kind(state, run.id, "model.request_started")
    assert [event["payload"]["provider"] for event in started] == ["cpu-fallback"]


async def test_route_explanation_names_privacy_and_locality(clean_gateway) -> None:
    state = clean_gateway
    run, agent_id = await make_run_and_agent(state)
    register(
        state,
        ScriptedProvider("explained"),
        model="m",
        profiles={"logical/general"},
        context_tokens=64_000,
        local=True,
        priority=10,
        metadata={"vram_mib": 0},
    )
    request = make_request(run, agent_id)
    explanation = state.models.explain(request)
    assert explanation["candidates"][0]["privacy_class"] == "restricted"
    assert explanation["candidates"][0]["provider_registered"] is True
    response = await state.models.invoke(request, "corr_explain")
    assert any("local/private" in reason for reason in response.route_explanation)
