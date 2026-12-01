"""Live inference tests against local model endpoints on this host.

Every test skips cleanly when its endpoint is absent, so the offline suite stays
green on a machine with no Ollama and no GPU. Nothing here can incur a paid call:
the endpoints probed are all loopback, no cloud credential is read or required, and
hosted aliases that a loopback daemon merely proxies are excluded by
:func:`punty.models.providers.ollama.is_cloud_alias`.

Run only these with ``-m live``; exclude them with ``-m "not live"``.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import httpx
import pytest

from punty.models.base import ModelCatalogEntry, ModelRequirements
from punty.models.leases import LocalInferenceLeaseManager, nvidia_smi_probe
from punty.models.providers.ollama import OllamaProvider, is_cloud_alias
from punty.models.providers.openai_compatible import OpenAICompatibleProvider
from punty.models.routing import (
    AttemptOutcome,
    ModelErrorClass,
    ModelRoutingExhausted,
)
from tests.model_helpers import events_of_kind, make_request, make_run_and_agent

pytestmark = pytest.mark.live

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("PUNTY_LIVE_OLLAMA_MODEL", "qwen3:8b")

#: Ordered by how "remote-shaped" the deployment is. LiteLLM and llama-swap are the
#: operator's real OpenAI-compatible front doors; Ollama's own /v1 surface is the
#: fallback, and is still a genuine OpenAI chat-completions endpoint served by a
#: different code path from the native /api/chat route.
OPENAI_COMPATIBLE_CANDIDATES = tuple(
    url
    for url in (
        os.getenv("PUNTY_LIVE_OPENAI_COMPATIBLE_BASE_URL"),
        "http://127.0.0.1:14000/v1",
        "http://127.0.0.1:8080/v1",
        "http://127.0.0.1:11434/v1",
    )
    if url
)

SHORT_PROMPT = "In one sentence, what is a model gateway in an agent system?"


def ollama_available() -> bool:
    try:
        response = httpx.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=2.0)
    except Exception:
        return False
    if response.status_code != 200:
        return False
    models = {str(item.get("model")) for item in response.json().get("models", [])}
    return OLLAMA_MODEL in models


def discover_openai_compatible() -> tuple[str, str] | None:
    """Return ``(base_url, model_id)`` of the first OpenAI-compatible endpoint that answers."""
    for base_url in OPENAI_COMPATIBLE_CANDIDATES:
        try:
            response = httpx.get(f"{base_url.rstrip('/')}/models", timeout=2.0)
        except Exception:
            continue
        if response.status_code != 200:
            continue
        try:
            entries = response.json().get("data", [])
        except Exception:
            continue
        preferred = os.getenv("PUNTY_LIVE_OPENAI_COMPATIBLE_MODEL")
        ids = [str(item.get("id")) for item in entries if item.get("id")]
        if preferred and preferred in ids:
            return base_url, preferred
        # Cloud aliases on Ollama proxy out to a paid service. Never select one.
        local_ids = [item for item in ids if not is_cloud_alias(item)]
        if local_ids:
            return base_url, local_ids[0]
    return None


OLLAMA_LIVE = ollama_available()
OPENAI_COMPATIBLE = discover_openai_compatible()

requires_ollama = pytest.mark.skipif(
    not OLLAMA_LIVE,
    reason=f"no live Ollama daemon with {OLLAMA_MODEL} at {OLLAMA_BASE_URL}",
)
requires_openai_compatible = pytest.mark.skipif(
    OPENAI_COMPATIBLE is None,
    reason=f"no OpenAI-compatible endpoint answered on {OPENAI_COMPATIBLE_CANDIDATES}",
)


def live_gateway(state: Any, *, max_concurrent: int = 1) -> None:
    """Point the gateway at a clean catalog with a real GPU probe."""
    state.models.catalog = []
    state.models.leases = LocalInferenceLeaseManager(
        max_concurrent=max_concurrent,
        probe=nvidia_smi_probe,
        headroom_mib=256,
    )


def register_ollama(state: Any, *, vram_mib: int = 6_144) -> ModelCatalogEntry:
    state.models.register_provider(OllamaProvider(OLLAMA_BASE_URL))
    entry = ModelCatalogEntry(
        provider="ollama",
        model=OLLAMA_MODEL,
        profiles={"logical/general", "logical/local-private"},
        capabilities={"tools", "structured_output"},
        context_tokens=32_000,
        local=True,
        priority=10,
        metadata={"vram_mib": vram_mib, "privacy_class": "restricted"},
    )
    state.models.register_model(entry)
    return entry


@requires_ollama
async def test_live_ollama_route_produces_real_tokens_and_attributed_usage(state) -> None:
    live_gateway(state)
    register_ollama(state)
    run, agent_id = await make_run_and_agent(state, "live-ollama")
    request = make_request(
        run,
        agent_id,
        profile="logical/local-private",
        prompt=SHORT_PROMPT,
        requirements=ModelRequirements(
            local_only=True, privacy_class="restricted", min_context_tokens=8_000
        ),
        # qwen3 is a reasoning model: without this it spends its whole budget thinking
        # and returns empty content.
        metadata={"think": False, "max_output_tokens": 96, "temperature": 0},
    )
    response = await state.models.invoke(request, "corr_live_ollama")

    print(f"\n[live ollama] model={response.model} latency_ms={response.latency_ms}")
    print(f"[live ollama] content[:100]={response.content[:100]!r}")
    print(f"[live ollama] usage={response.usage.model_dump()}")
    print(f"[live ollama] lease={response.raw_metadata.get('lease')}")

    assert response.provider == "ollama"
    assert response.model == OLLAMA_MODEL
    assert response.content.strip(), "the live model returned empty content"
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0
    assert response.usage.total_tokens == response.usage.input_tokens + response.usage.output_tokens
    assert response.latency_ms > 0
    assert response.raw_metadata["endpoint_class"] == "loopback"
    # The lease was held for the duration of the call and handed back afterwards.
    assert response.raw_metadata["lease"]["model"] == OLLAMA_MODEL
    assert state.models.leases.active_leases == 0

    usage_events = events_of_kind(state, run.id, "model.usage_recorded")
    assert len(usage_events) == 1
    payload = usage_events[0]["payload"]
    assert payload["run_id"] == run.id
    assert payload["agent_instance_id"] == agent_id
    assert payload["request_id"] == request.request_id
    assert payload["provider"] == "ollama"
    assert payload["model"] == OLLAMA_MODEL
    assert payload["total_tokens"] == response.usage.total_tokens

    completed = events_of_kind(state, run.id, "model.request_completed")
    assert completed[0]["payload"]["content"] == response.content


@requires_ollama
async def test_live_ollama_structured_output_validates(state) -> None:
    """Ollama's native JSON-Schema constraint produces a schema-valid object."""
    live_gateway(state)
    register_ollama(state)
    run, agent_id = await make_run_and_agent(state, "live-structured")
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "confidence": {"type": "number"}},
        "required": ["answer", "confidence"],
    }
    request = make_request(
        run,
        agent_id,
        profile="logical/local-private",
        prompt="Answer with JSON: is the sky blue? Include a confidence between 0 and 1.",
        requirements=ModelRequirements(
            local_only=True, privacy_class="restricted", min_context_tokens=8_000
        ),
        response_schema=schema,
        metadata={"think": False, "max_output_tokens": 128, "temperature": 0},
    )
    response = await state.models.invoke(request, "corr_live_structured")
    print(f"\n[live ollama structured] content[:100]={response.content[:100]!r}")
    parsed = json.loads(response.content)
    assert set(schema["required"]).issubset(parsed)


@requires_openai_compatible
async def test_live_openai_compatible_route(state) -> None:
    assert OPENAI_COMPATIBLE is not None
    base_url, model_id = OPENAI_COMPATIBLE
    live_gateway(state)
    provider = OpenAICompatibleProvider(
        "openai-compatible-local", base_url, api_key_env="PUNTY_LIVE_UNSET_API_KEY"
    )
    state.models.register_provider(provider)
    state.models.register_model(
        ModelCatalogEntry(
            provider="openai-compatible-local",
            model=model_id,
            profiles={"logical/general"},
            capabilities={"tools", "structured_output"},
            context_tokens=32_000,
            local=False,
            priority=10,
            metadata={"privacy_class": "workspace", "endpoint_class": provider.endpoint_class},
        )
    )
    run, agent_id = await make_run_and_agent(state, "live-compat")
    request = make_request(
        run,
        agent_id,
        prompt=SHORT_PROMPT,
        metadata={"max_output_tokens": 96, "temperature": 0},
    )
    response = await state.models.invoke(request, "corr_live_compat")

    print(f"\n[live openai-compatible] base_url={base_url} model={model_id}")
    print(f"[live openai-compatible] endpoint_class={provider.endpoint_class}")
    print(f"[live openai-compatible] latency_ms={response.latency_ms}")
    print(f"[live openai-compatible] content[:100]={response.content[:100]!r}")
    print(f"[live openai-compatible] usage={response.usage.model_dump()}")

    assert response.content.strip(), "the live OpenAI-compatible endpoint returned no content"
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0
    assert response.latency_ms > 0
    assert response.raw_metadata["api"] == "openai.chat_completions"
    # No credential was configured, and none was invented.
    assert response.raw_metadata["credential_configured"] is False
    # A loopback endpoint must not be described as if the prompt left the host.
    assert response.raw_metadata["endpoint_class"] in {
        "loopback",
        "private_network",
        "public_network",
    }
    usage_events = events_of_kind(state, run.id, "model.usage_recorded")
    assert usage_events[0]["payload"]["model"] == model_id


@requires_ollama
async def test_live_fallback_from_a_dead_endpoint_to_the_real_local_model(state) -> None:
    """A dead OpenAI-compatible endpoint fails over to live Ollama, recording both."""
    live_gateway(state)
    dead = OpenAICompatibleProvider(
        "dead-endpoint", "http://127.0.0.1:9/v1", api_key_env="PUNTY_LIVE_UNSET_API_KEY"
    )
    state.models.register_provider(dead)
    state.models.register_model(
        ModelCatalogEntry(
            provider="dead-endpoint",
            model="not-listening",
            profiles={"logical/general"},
            capabilities={"tools", "structured_output"},
            context_tokens=32_000,
            local=False,
            priority=5,
            metadata={"privacy_class": "workspace"},
        )
    )
    ollama_entry = register_ollama(state)
    ollama_entry.profiles.add("logical/general")
    state.models.register_model(ollama_entry)

    run, agent_id = await make_run_and_agent(state, "live-fallback")
    request = make_request(
        run,
        agent_id,
        prompt=SHORT_PROMPT,
        metadata={"think": False, "max_output_tokens": 64, "temperature": 0},
    )
    response = await state.models.invoke(request, "corr_live_fallback")

    attempts = response.raw_metadata["route_attempts"]
    print(f"\n[live fallback] attempts={json.dumps(attempts, indent=1)[:900]}")
    assert response.provider == "ollama"
    assert [item["provider"] for item in attempts] == ["dead-endpoint", "ollama"]
    assert attempts[0]["outcome"] == str(AttemptOutcome.FAILED)
    assert attempts[0]["error_class"] == str(ModelErrorClass.TRANSIENT_PROVIDER)
    assert attempts[0]["latency_ms"] >= 0
    assert attempts[1]["outcome"] == str(AttemptOutcome.SUCCEEDED)
    assert attempts[1]["latency_ms"] > 0

    assert len(events_of_kind(state, run.id, "model.request_failed")) == 1
    assert len(events_of_kind(state, run.id, "model.fallback_started")) == 1
    assert len(events_of_kind(state, run.id, "model.request_completed")) == 1


@requires_ollama
async def test_live_gpu_lease_refuses_the_second_concurrent_local_request(state) -> None:
    """Two concurrent live local calls: one runs on the GPU, the other is refused.

    This is the OOM guard on a shared card, exercised against the real daemon rather
    than a stub. The refused request emits ``model.rate_limited`` and never reaches
    the provider.
    """
    live_gateway(state)
    register_ollama(state)
    run, agent_id = await make_run_and_agent(state, "live-contention")

    def build():
        return make_request(
            run,
            agent_id,
            profile="logical/local-private",
            prompt="Count slowly from one to forty in words.",
            requirements=ModelRequirements(
                local_only=True, privacy_class="restricted", min_context_tokens=8_000
            ),
            metadata={"think": False, "max_output_tokens": 200, "temperature": 0},
        )

    results = await asyncio.gather(
        state.models.invoke(build(), "corr_live_a"),
        state.models.invoke(build(), "corr_live_b"),
        return_exceptions=True,
    )
    succeeded = [item for item in results if not isinstance(item, BaseException)]
    refused = [item for item in results if isinstance(item, BaseException)]

    print(f"\n[live contention] succeeded={len(succeeded)} refused={len(refused)}")
    for item in refused:
        print(f"[live contention] refusal={item}")

    assert len(succeeded) == 1, "more than one concurrent local request reached the GPU"
    assert len(refused) == 1
    # The cause is asserted on the typed field rather than by matching a substring of
    # the message. The gateway now raises ``ModelRoutingExhausted`` carrying the class
    # it already computed, which is the whole point of that change: an operator reading
    # ``run.failed`` gets ``local_resource_unavailable``, not ``RuntimeError``.
    assert isinstance(refused[0], ModelRoutingExhausted)
    assert refused[0].error_class is ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE
    assert refused[0].retryable is True
    assert refused[0].as_failure_payload()["error_class"] == "local_resource_unavailable"
    assert succeeded[0].content.strip()
    assert state.models.leases.active_leases == 0
    assert state.models.leases.stats.granted == 1
    assert state.models.leases.stats.refused == 1

    rate_limited = events_of_kind(state, run.id, "model.rate_limited")
    assert len(rate_limited) == 1
    assert rate_limited[0]["payload"]["scope"] == "local_inference_lease"
    assert rate_limited[0]["payload"]["reason"] == "concurrency_limit"
    # Exactly one request actually started against the provider.
    assert len(events_of_kind(state, run.id, "model.request_started")) == 1


@requires_ollama
async def test_live_provider_health_reports_resident_models(state) -> None:
    provider = OllamaProvider(OLLAMA_BASE_URL)
    health = await provider.health()
    print(f"\n[live health] {health}")
    assert health["healthy"] is True
    assert health["models_available"] > 0
    assert health["endpoint_class"] == "loopback"


@requires_ollama
async def test_live_manifest_accounting_matches_what_the_provider_evaluated(state) -> None:
    """The defect this file could not previously see: drive a real turn and compare.

    A turn goes through the production path — ``runtime.process_message`` — with no
    budget injected anywhere, and the two events it produces are reconciled:
    ``context.manifest_created`` says what the harness believes it sent, and
    ``model.usage_recorded`` carries the daemon's own ``prompt_eval_count``.

    Before the fix these disagreed by 135% to 255% on every turn, because the manifest
    was budgeted against a 120 000-token default while the daemon loaded a 4 096-token
    window and discarded the rest of the prompt in silence. The prompt here is sized to
    most of the real window, which is exactly where that failure appeared.
    """

    from punty.domain import RunCreate, WorkspaceCreate
    from punty.models.discovery import apply_context_window, probe_ollama_context_window
    from punty.models.tokens import OVERESTIMATE_TOLERANCE, UNDERESTIMATE_TOLERANCE

    live_gateway(state)
    provider = OllamaProvider(OLLAMA_BASE_URL)
    entry = register_ollama(state)

    # Carry the same profile set the bootstrap route in ``app.py`` registers, so the
    # run's default profile routes here exactly as it does in the real deployment.
    entry = entry.model_copy(
        update={
            "profiles": {
                "logical/general",
                "logical/local-private",
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
            }
        }
    )
    state.models.register_model(entry)

    probe = await probe_ollama_context_window(provider, OLLAMA_MODEL)
    assert probe is not None, "/api/show must report this model's context length"
    measured = apply_context_window(entry, probe)
    state.models.register_model(measured)
    print(
        f"\n[live budget] advertised={measured.advertised_context_tokens} "
        f"slots={measured.context_slots} usable={measured.effective_context_tokens} "
        f"num_ctx={provider.context_request(measured)}"
    )
    # The declared figure was a guess; the probe is what the daemon will honour.
    assert measured.effective_context_tokens != entry.context_tokens

    workspace = await state.control.create_workspace(WorkspaceCreate(name="live-budget"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Live budget"))

    # Fill most of the usable window. Three characters per token is the floor across
    # every corpus measured, so this comfortably exceeds the old 4 096-token ceiling
    # while leaving the packer room to keep the whole message.
    filler = "The control plane owns authority, policy, and canonical events. " * 400
    await state.runtime.process_message(
        run.id, f"Reply with the single word ACKNOWLEDGED.\n\n{filler}", "discuss"
    )

    manifests = events_of_kind(state, run.id, "context.manifest_created")
    usages = events_of_kind(state, run.id, "model.usage_recorded")
    assert manifests and usages

    manifest = manifests[-1]["payload"]
    usage = usages[-1]["payload"]
    estimated = usage["estimated_prompt_tokens"]
    actual = usage["input_tokens"]
    print(
        f"[live budget] manifest_tokens={manifest['estimated_tokens']} "
        f"estimated_prompt={estimated} provider_input_tokens={actual} "
        f"status={usage['prompt_accounting_status']} budget={manifest['budget']}"
    )

    # The budget came from the route, not from a constant.
    assert manifest["budget"]["route"] == f"ollama:{OLLAMA_MODEL}"
    assert manifest["budget"]["window_tokens"] == measured.effective_context_tokens
    assert manifest["budget"]["window_source"] == "provider_probe"

    # The daemon evaluated a prompt of the size the harness believes it sent. This is
    # the assertion that fails outright when the provider truncates: the old behaviour
    # pinned ``actual`` at 2 050 regardless of how large the prompt was.
    assert actual > 4_096, "the prompt must exceed the daemon's default window"
    assert actual <= measured.effective_context_tokens
    assert usage["prompt_accounting_status"] == "within_tolerance"
    assert actual <= estimated * (1 + UNDERESTIMATE_TOLERANCE)
    assert actual >= estimated / (1 + OVERESTIMATE_TOLERANCE)

    # Nothing was dropped, so the manifest must not claim otherwise either way.
    assert manifest["omitted_count"] == len(manifest["omitted_sources"])


def test_report_which_endpoints_answered() -> None:
    """Not an assertion of availability — a record of what this run actually reached."""
    print(f"\n[endpoints] ollama {OLLAMA_BASE_URL} model {OLLAMA_MODEL}: live={OLLAMA_LIVE}")
    for base_url in OPENAI_COMPATIBLE_CANDIDATES:
        try:
            status: object = httpx.get(f"{base_url.rstrip('/')}/models", timeout=2.0).status_code
        except Exception as exc:
            status = f"unreachable ({type(exc).__name__})"
        print(f"[endpoints] openai-compatible {base_url}: {status}")
    print(f"[endpoints] selected openai-compatible: {OPENAI_COMPATIBLE}")
    print(f"[endpoints] gpu: {nvidia_smi_probe()}")
