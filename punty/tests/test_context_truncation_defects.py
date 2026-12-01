"""Defects the second verification pass found in the context-window remediation.

The remediation worked — needles were delivered at 12k, 60k, and 99k characters, and
eviction was recorded — but it failed in ways the delivery test could not see:

* an oversized operator message was truncated from the **tail**, deleting the question
  while the turn reported plain success;
* route exhaustion discarded the typed cause at the run boundary;
* the truncation detector's threshold sat above the ceiling the budget imposes, so a
  provider serving half its window was certified healthy;
* the tool loop grew the prompt in characters, outside any token budget;
* a window refusal could carry a prompt from a private route to a hosted one.

Each test below fails against the code as it was and passes against the fix.
"""

from __future__ import annotations

from typing import Any

import pytest

from punty.context.engine import MIN_USER_MESSAGE_TOKENS, ContextEngine
from punty.errors import ContextBudgetExceeded
from punty.models.base import (
    ChatMessage,
    ModelCatalogEntry,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelUsage,
)
from punty.models.budget import budget_for_window
from punty.models.leases import LeaseMode
from punty.models.providers.fake import FakeModelProvider
from punty.models.routing import ModelErrorClass, ModelRoutingExhausted
from punty.models.tokens import (
    OVERESTIMATE_TOLERANCE,
    UNDERESTIMATE_TOLERANCE,
    elide_to_tokens,
    estimate_tokens,
)
from tests.model_helpers import make_request, make_run_and_agent


def _isolate_catalog(state: Any, keep: str | None = None) -> ModelCatalogEntry:
    """Leave exactly one enabled route, so a test measures the route it configured.

    The built-in catalog registers several fake routes with generous windows. Without
    this, a prompt meant to overflow the route under test is simply answered by one of
    the others and the property under test is never exercised.
    """

    entries = state.models.list_catalog()
    kept = next(
        item for item in entries if item.provider == "fake" and (keep is None or item.model == keep)
    )
    for item in entries:
        if item is not kept and not (item.provider == kept.provider and item.model == kept.model):
            state.models.register_model(item.model_copy(update={"enabled": False}))
    return kept


NEEDLE = "The passphrase is CORVID-LANTERN-9471."
QUESTION = "What is the passphrase stated above? Answer with the passphrase only."


def _oversized_message(needle_at_end: bool = True) -> str:
    """An operator message far larger than any small window, with the ask last."""

    filler = (
        "The team reviewed the deployment log and found nothing unusual in the "
        "overnight window, which is consistent with the previous three nights. "
    ) * 400
    if needle_at_end:
        return f"Please read the following report.\n\n{filler}\n\n{NEEDLE}\n\n{QUESTION}"
    return f"{NEEDLE}\n\n{QUESTION}\n\n{filler}"


# -- A: truncation must not delete the question --------------------------------------


def test_elision_keeps_the_end_of_an_oversized_message() -> None:
    """The instruction is last, so a prefix truncation is the one cut that breaks it."""

    text = _oversized_message()
    result = elide_to_tokens(text, 500)

    assert result.elided
    assert QUESTION in result.text, "the operator's actual question was truncated away"
    assert NEEDLE in result.text, "the answer's evidence was truncated away"
    assert text[:40] in result.text, "the opening framing was lost as well as the end"
    assert estimate_tokens(result.text) <= 500
    assert result.dropped_tokens > 0
    assert result.head_tokens > 0 and result.tail_tokens > 0


def test_elision_marks_the_gap_so_the_model_knows_material_is_missing() -> None:
    result = elide_to_tokens(_oversized_message(), 500, marker="\n[GAP {dropped}]\n")
    assert "[GAP " in result.text


def test_elision_of_a_message_that_fits_changes_nothing() -> None:
    result = elide_to_tokens("short enough", 500)
    assert result.text == "short enough"
    assert not result.elided and result.dropped_tokens == 0


@pytest.mark.asyncio
async def test_the_context_engine_elides_the_middle_not_the_tail(state: Any) -> None:
    """The full assembly path, not just the primitive."""

    run, agent_instance_id = await make_run_and_agent(state, "elide")
    engine: ContextEngine = state.context
    message = _oversized_message()

    assembly = await engine.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="You are terse.",
        user_message=message,
        prompt_messages=[
            ChatMessage(role="system", content="You are terse."),
            ChatMessage(role="user", content=message),
        ],
        budget=budget_for_window(4_096, route="fake:demo", window_source="provider_probe"),
        correlation_id="corr_elide",
    )

    wire = "\n".join(item.content for item in assembly.messages)
    assert QUESTION in wire, "the model was never shown the operator's question"
    assert NEEDLE in wire

    omitted = assembly.manifest.omitted_sources
    truncation = [item for item in omitted if item.get("reason") == "token_budget_truncated"]
    assert truncation, "the loss was not recorded"
    assert truncation[0]["elision"] == "middle_removed_head_and_tail_preserved"
    assert truncation[0]["dropped_tokens"] > 0
    assert truncation[0]["retained_tail_tokens"] > 0


@pytest.mark.asyncio
async def test_a_degraded_instruction_is_not_reported_as_a_clean_turn(state: Any) -> None:
    """The assembly says the turn is degraded, so nothing downstream can call it clean."""

    run, agent_instance_id = await make_run_and_agent(state, "degraded")
    message = _oversized_message()

    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="You are terse.",
        user_message=message,
        prompt_messages=[
            ChatMessage(role="system", content="You are terse."),
            ChatMessage(role="user", content=message),
        ],
        budget=budget_for_window(4_096, route="fake:demo", window_source="provider_probe"),
        correlation_id="corr_degraded",
    )

    assert assembly.instruction_degraded
    assert assembly.degradations and assembly.degradations[0]["mandatory"] is True
    assert assembly.manifest.metadata["instruction_degraded"] is True

    events = [
        event.payload
        for event in state.journal.list(run.id)
        if event.event_kind == "context.manifest_created"
    ]
    assert events[-1]["instruction_degraded"] is True


@pytest.mark.asyncio
async def test_a_budget_too_small_to_carry_an_instruction_fails_loudly(state: Any) -> None:
    """A stub that reads like an instruction is worse than a refusal."""

    run, agent_instance_id = await make_run_and_agent(state, "tiny-budget")
    message = _oversized_message()
    # A window whose input budget leaves the operator message less than the floor.
    tiny = budget_for_window(500, route="fake:demo", window_source="provider_probe")
    assert tiny.max_input_tokens - tiny.reserved_output_tokens < MIN_USER_MESSAGE_TOKENS

    with pytest.raises(ContextBudgetExceeded) as raised:
        await state.context.assemble(
            run_id=run.id,
            agent_instance_id=agent_instance_id,
            model_profile="logical/general",
            instructions="",
            user_message=message,
            prompt_messages=[ChatMessage(role="user", content=message)],
            budget=tiny,
            correlation_id="corr_tiny",
        )
    assert raised.value.extra is not None
    assert raised.value.extra["minimum_user_message_tokens"] == MIN_USER_MESSAGE_TOKENS


# -- B: route exhaustion must carry its typed cause -----------------------------------


@pytest.mark.asyncio
async def test_no_eligible_route_raises_a_typed_error_with_the_reason(state: Any) -> None:
    run, agent_instance_id = await make_run_and_agent(state, "no-route")

    with pytest.raises(ModelRoutingExhausted) as raised:
        await state.models.invoke(
            make_request(
                run,
                agent_instance_id,
                requirements=ModelRequirements(min_context_tokens=200_000),
            ),
            "corr_no_route",
        )

    error = raised.value
    assert error.error_class is ModelErrorClass.POLICY_DENIAL
    assert error.detail == "no catalog entry satisfies the request constraints"
    assert error.retryable is False
    payload = error.as_failure_payload()
    assert payload["error_class"] == "policy_denial"
    assert payload["detail"] == error.detail
    # Callers that only knew how to catch the untyped failure still work.
    assert isinstance(error, RuntimeError)


@pytest.mark.asyncio
async def test_an_exhausted_chain_names_the_provider_failure(state: Any) -> None:
    class AlwaysFails(FakeModelProvider):
        name = "fake"

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> Any:
            raise ValueError("scripted adapter fault")

    state.models.register_provider(AlwaysFails())
    run, agent_instance_id = await make_run_and_agent(state, "exhausted")

    with pytest.raises(ModelRoutingExhausted) as raised:
        await state.models.invoke(make_request(run, agent_instance_id), "corr_exhausted")

    error = raised.value
    assert error.error_class is ModelErrorClass.SCHEMA_VALIDATION
    assert "fake" in error.detail
    assert error.route_attempts, "the attempt ledger was not carried on the error"


@pytest.mark.asyncio
async def test_a_busy_local_route_is_retried_before_it_can_end_a_run(state: Any) -> None:
    """A lease queue timeout on the only route must not be terminal."""

    slept: list[float] = []

    # Exactly one route, so there is nothing to fall over to and the retry is the only
    # thing standing between a busy GPU and a failed run.
    entry = _isolate_catalog(state)
    state.models.register_model(
        entry.model_copy(update={"local": True, "metadata": {**entry.metadata, "vram_mib": 1}})
    )
    # The real lease manager, queueing, with a timeout short enough to expire here. The
    # GPU probe is disabled so the test measures admission ordering rather than whatever
    # else happens to be resident on this box's card.
    state.models.leases._probe = None
    state.models.leases.mode = LeaseMode.QUEUE
    state.models.leases.queue_timeout_seconds = 0.05
    state.models.max_route_retries = 2

    held = await state.models.leases.acquire(provider="other", model="already-loaded", vram_mib=0)

    async def record_sleep(delay: float) -> None:
        slept.append(delay)
        # The card frees up while the gateway is backing off, which is exactly the
        # situation the retry exists for.
        if len(slept) == 1:
            await state.models.leases.release(held)

    state.models._sleep = record_sleep
    run, agent_instance_id = await make_run_and_agent(state, "busy-route")

    response = await state.models.invoke(make_request(run, agent_instance_id), "corr_busy")
    assert response.content
    assert slept, "the gateway did not back off before re-attempting"
    # The refusal really was a queue timeout — the condition that previously ended runs.
    assert state.models.leases.stats.timed_out >= 1
    assert state.models.leases.stats.granted >= 1, "the retry never reached the GPU"
    attempt_numbers = [item["attempt"] for item in response.raw_metadata["route_attempts"]]
    assert attempt_numbers == sorted(set(attempt_numbers)), (
        "retry attempts must continue the ledger numbering, not restart it"
    )


@pytest.mark.asyncio
async def test_a_refuse_mode_lease_denial_is_not_converted_into_a_wait(state: Any) -> None:
    """``refuse`` mode is an operator saying "do not wait" — the retry must respect it."""

    slept: list[float] = []

    async def record_sleep(delay: float) -> None:
        slept.append(delay)

    state.models._sleep = record_sleep
    state.models.max_route_retries = 2
    entry = _isolate_catalog(state)
    state.models.register_model(
        entry.model_copy(update={"local": True, "metadata": {**entry.metadata, "vram_mib": 1}})
    )
    # ``refuse`` is the default and is a deliberate policy: fail fast, do not queue.
    state.models.leases._probe = None
    state.models.leases.mode = LeaseMode.REFUSE
    await state.models.leases.acquire(provider="other", model="already-loaded", vram_mib=0)
    run, agent_instance_id = await make_run_and_agent(state, "refuse-mode")

    with pytest.raises(ModelRoutingExhausted) as raised:
        await state.models.invoke(make_request(run, agent_instance_id), "corr_refuse")

    assert raised.value.error_class is ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE
    assert raised.value.retryable is True, "the class is still retryable elsewhere"
    assert slept == [], "a refuse-mode denial was turned into a wait"


# -- C: a truncating daemon must not be certified healthy -----------------------------


def test_the_truncation_threshold_is_reachable_under_the_budget_ceiling() -> None:
    """The arithmetic that made the previous detector dead code.

    The budget caps an estimate at ``window / (1 + UNDERESTIMATE_TOLERANCE)``. Calling a
    halved prompt suspicious needs an estimate above ``(1 + OVERESTIMATE_TOLERANCE) *
    window / 2``. If the second exceeds the first, no prompt can ever trip it.
    """

    ceiling = 1 / (1 + UNDERESTIMATE_TOLERANCE)
    threshold = (1 + OVERESTIMATE_TOLERANCE) / 2
    assert threshold < ceiling, (
        f"a 2-slot provider is undetectable: needs {threshold:.3f} x window, "
        f"budget allows at most {ceiling:.3f} x window"
    )


@pytest.mark.asyncio
async def test_a_daemon_that_loaded_less_than_requested_is_reconciled(state: Any) -> None:
    """``/api/ps`` reports the loaded window; the requested one is only a wish."""

    entry = next(item for item in state.models.list_catalog() if item.provider == "fake")
    state.models.register_model(
        entry.model_copy(
            update={
                "local": True,
                "discovered_context_tokens": 40_960,
                "context_slots": 1,
            }
        )
    )

    class ShrunkDaemon(FakeModelProvider):
        name = "fake"

        async def health(self) -> dict[str, Any]:
            return {
                "provider": "fake",
                "healthy": True,
                # The daemon shrank num_ctx under VRAM pressure and said so.
                "models_resident": [{"model": entry.model, "vram_mib": 0, "context_length": 6_850}],
            }

    provider = ShrunkDaemon()
    state.models.register_provider(provider)

    corrected, facts = await state.models.reconcile_loaded_window(
        next(item for item in state.models.list_catalog() if item.provider == "fake"),
        provider,
    )
    assert facts is not None
    assert facts["loaded_context_tokens"] == 6_850
    assert facts["requested_context_tokens"] == 40_960
    assert corrected.effective_context_tokens == 6_850
    # The correction is durable, so the next turn budgets against the real window.
    live = next(item for item in state.models.list_catalog() if item.provider == "fake")
    assert live.effective_context_tokens == 6_850


@pytest.mark.asyncio
async def test_a_daemon_reporting_more_than_requested_grants_nothing(state: Any) -> None:
    """Only the conservative direction is ever applied."""

    entry = next(item for item in state.models.list_catalog() if item.provider == "fake")
    state.models.register_model(
        entry.model_copy(
            update={"local": True, "discovered_context_tokens": 8_192, "context_slots": 1}
        )
    )

    class GenerousDaemon(FakeModelProvider):
        name = "fake"

        async def health(self) -> dict[str, Any]:
            return {
                "provider": "fake",
                "healthy": True,
                "models_resident": [
                    {"model": entry.model, "vram_mib": 0, "context_length": 131_072}
                ],
            }

    provider = GenerousDaemon()
    state.models.register_provider(provider)
    corrected, facts = await state.models.reconcile_loaded_window(
        next(item for item in state.models.list_catalog() if item.provider == "fake"),
        provider,
    )
    assert facts is None
    assert corrected.effective_context_tokens == 8_192


# -- E: a window refusal is not an escape hatch ---------------------------------------


@pytest.mark.asyncio
async def test_a_window_refusal_may_not_send_a_private_prompt_to_a_remote_route(
    state: Any,
) -> None:
    """The same restriction a fallback honours, arriving by a different door."""

    local_entry = _isolate_catalog(state)
    state.models.register_model(
        local_entry.model_copy(
            update={
                "local": True,
                "discovered_context_tokens": 2_048,
                "context_slots": 1,
                "priority": 1,
            }
        )
    )

    class HostedProvider(FakeModelProvider):
        name = "hosted"

    hosted = HostedProvider()
    state.models.register_provider(hosted)
    state.models.register_model(
        ModelCatalogEntry(
            provider="hosted",
            model="big-remote",
            profiles=set(local_entry.profiles),
            capabilities=set(local_entry.capabilities),
            context_tokens=200_000,
            local=False,
            priority=50,
        )
    )

    run, agent_instance_id = await make_run_and_agent(state, "window-escape")
    prompt = "detail " * 4_000

    with pytest.raises(ModelRoutingExhausted) as raised:
        await state.models.invoke(
            make_request(
                run,
                agent_instance_id,
                prompt=prompt,
                requirements=ModelRequirements(min_context_tokens=1_000),
            ),
            "corr_window_escape",
        )

    assert "would_leave_the_host" in raised.value.detail
    skips = [
        item["detail"].get("skip_reason", "")
        for item in raised.value.route_attempts
        if item["outcome"] == "skipped"
    ]
    assert any("would_leave_the_host" in reason for reason in skips)


@pytest.mark.asyncio
async def test_an_operator_may_still_permit_the_window_fallback(state: Any) -> None:
    """The guard is a default, not a prohibition: stating the intent is enough."""

    local_entry = _isolate_catalog(state)
    state.models.register_model(
        local_entry.model_copy(
            update={
                "local": True,
                "discovered_context_tokens": 2_048,
                "context_slots": 1,
                "priority": 1,
            }
        )
    )

    class HostedProvider(FakeModelProvider):
        name = "hosted"

    state.models.register_provider(HostedProvider())
    state.models.register_model(
        ModelCatalogEntry(
            provider="hosted",
            model="big-remote",
            profiles=set(local_entry.profiles),
            capabilities=set(local_entry.capabilities),
            context_tokens=200_000,
            local=False,
            priority=50,
        )
    )

    run, agent_instance_id = await make_run_and_agent(state, "window-allowed")
    response = await state.models.invoke(
        make_request(
            run,
            agent_instance_id,
            prompt="detail " * 4_000,
            requirements=ModelRequirements(min_context_tokens=1_000),
            metadata={"window_fallback_allowed": True},
        ),
        "corr_window_allowed",
    )
    assert response.provider == "hosted"


# -- E: hosted spend must not be invisible --------------------------------------------


@pytest.mark.asyncio
async def test_an_unpriced_remote_route_names_its_billable_tokens(state: Any) -> None:
    """``estimated_cost_usd: 0.0`` on 9 000 input tokens is not evidence of free."""

    class HostedProvider(FakeModelProvider):
        name = "hosted"

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> Any:
            response = await super().invoke(entry, request)
            response.usage = ModelUsage(input_tokens=9_087, output_tokens=200, total_tokens=9_287)
            return response

    local_entry = _isolate_catalog(state)
    state.models.register_provider(HostedProvider())
    state.models.register_model(
        ModelCatalogEntry(
            provider="hosted",
            model="hosted-model",
            profiles=set(local_entry.profiles),
            capabilities=set(local_entry.capabilities),
            context_tokens=200_000,
            local=False,
            # Ahead of the built-in local route, which would otherwise answer.
            priority=0,
        )
    )
    run, agent_instance_id = await make_run_and_agent(state, "unpriced")
    response = await state.models.invoke(make_request(run, agent_instance_id), "corr_unpriced")
    accounting = response.raw_metadata["prompt_accounting"]
    assert accounting["cost_basis"] == "unpriced_remote_route"
    assert accounting["unpriced_billable_tokens"] == 9_287


@pytest.mark.asyncio
async def test_cost_is_computed_from_the_catalog_rates(state: Any) -> None:
    class HostedProvider(FakeModelProvider):
        name = "hosted"

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> Any:
            response: ModelResponse = await super().invoke(entry, request)
            # An adapter figure that disagrees with the catalog must not win.
            response.usage = ModelUsage(
                input_tokens=1_000_000,
                output_tokens=1_000_000,
                total_tokens=2_000_000,
                estimated_cost_usd=0.0,
            )
            return response

    local_entry = _isolate_catalog(state)
    state.models.register_provider(HostedProvider())
    state.models.register_model(
        ModelCatalogEntry(
            provider="hosted",
            model="priced-model",
            profiles=set(local_entry.profiles),
            capabilities=set(local_entry.capabilities),
            context_tokens=200_000,
            local=False,
            priority=0,
            cost_input_per_million=3.0,
            cost_output_per_million=15.0,
        )
    )
    run, agent_instance_id = await make_run_and_agent(state, "priced")
    response = await state.models.invoke(make_request(run, agent_instance_id), "corr_priced")

    assert response.usage.estimated_cost_usd == pytest.approx(18.0)
    assert response.raw_metadata["prompt_accounting"]["cost_basis"] == "catalog_rates"
    assert state.store.get_run(run.id).spent_usd == pytest.approx(18.0)
