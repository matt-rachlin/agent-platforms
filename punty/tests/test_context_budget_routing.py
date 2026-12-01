"""The context budget must come from the route that answers the turn.

These pin the defect that shipped: the context engine defaulted to a 120 000-token
budget, no production call site overrode it, the catalog's ``context_tokens`` was only
consulted for routing eligibility, and the Ollama adapter never sent ``num_ctx`` — so
every prompt was cut to the daemon's 4 096-token default while the manifest reported
five figures and ``omitted_count: 0``.

The existing budget tests all pass ``max_input_tokens`` explicitly, which is a parameter
no production caller supplied. Nothing here does: each test drives the real path and
asserts the accounting against the route, which is the property that was false.
"""

from __future__ import annotations

from typing import Any

import pytest

from punty.domain import RunCreate, WorkspaceCreate
from punty.models.base import ModelCatalogEntry, ModelRequest, ModelRequirements
from punty.models.budget import (
    UNRESOLVED_WINDOW_TOKENS,
    budget_for_window,
    context_policy_ceiling,
    resolve_context_budget,
)
from punty.models.providers.ollama import OllamaProvider
from punty.models.tokens import (
    UNDERESTIMATE_TOLERANCE,
    estimate_prompt_tokens,
    estimate_tokens,
    estimate_tool_payload_tokens,
    truncate_to_tokens,
)
from tests.model_helpers import make_request, make_run_and_agent

#: Total window and slot division given to the fake route under test. The usable window
#: is 32 768, which clears the built-in agent's 32 000-token ``min_context_tokens`` so
#: the route stays eligible, while being nothing like the old 120 000 default.
FAKE_TOTAL_WINDOW = 65_536
FAKE_SLOTS = 2
FAKE_USABLE_WINDOW = FAKE_TOTAL_WINDOW // FAKE_SLOTS


def _shrink_fake_route(state: Any) -> ModelCatalogEntry:
    """Give the deterministic route a probed window, as a real discovery would."""

    entry = next(item for item in state.models.list_catalog() if item.provider == "fake")
    shrunk = entry.model_copy(
        update={
            "discovered_context_tokens": FAKE_TOTAL_WINDOW,
            "context_slots": FAKE_SLOTS,
        }
    )
    state.models.register_model(shrunk)
    return shrunk


def _manifest_events(state: Any, run_id: str) -> list[dict[str, Any]]:
    return [
        event.payload
        for event in state.journal.list(run_id)
        if event.event_kind == "context.manifest_created"
    ]


# The production path, with no budget injected anywhere -------------------------------
@pytest.mark.asyncio
async def test_a_real_turn_budgets_against_the_route_that_answers_it(state) -> None:
    """The defect, stated as a test: drive a turn and read the budget it used.

    Before the fix this manifest reported ``max_input_tokens: 120000`` no matter what
    route ran, because that was a default parameter nothing overrode.
    """

    route = _shrink_fake_route(state)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="budget-route"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Budget route"))

    await state.runtime.process_message(run.id, "Summarise the execution envelope.", "discuss")

    manifests = _manifest_events(state, run.id)
    assert manifests, "a turn must record a context manifest"
    budget = manifests[-1]["budget"]

    assert budget["route"] == f"{route.provider}:{route.model}"
    assert budget["window_tokens"] == FAKE_USABLE_WINDOW
    assert budget["window_source"] == "provider_probe"
    # Derived from the window, with headroom for the estimator's measured error band.
    assert budget["max_input_tokens"] == int(FAKE_USABLE_WINDOW / (1 + UNDERESTIMATE_TOLERANCE))
    assert budget["max_input_tokens"] != 120_000


@pytest.mark.asyncio
async def test_a_real_turn_never_reports_a_budget_larger_than_the_window(state) -> None:
    """Whatever the route's window is, the prompt sent must fit inside it."""

    _shrink_fake_route(state)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="budget-fits"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Budget fits"))

    await state.runtime.process_message(run.id, "x" * 400_000, "discuss")

    payload = _manifest_events(state, run.id)[-1]
    assert payload["wire_estimated_tokens"] <= payload["budget"]["max_input_tokens"]
    assert payload["estimated_tokens"] <= payload["budget"]["max_input_tokens"]


@pytest.mark.asyncio
async def test_evicting_content_to_fit_is_recorded_rather_than_silent(state) -> None:
    """A prompt that does not fit must leave evidence in the event, not vanish.

    Journal-wide, not one of the 83 manifests written before this fix had ever recorded
    an omitted source, while the provider was discarding most of every prompt.
    """

    _shrink_fake_route(state)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="budget-omits"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Budget omits"))

    await state.runtime.process_message(run.id, "y" * 500_000, "discuss")

    payload = _manifest_events(state, run.id)[-1]
    assert payload["omitted_count"] > 0
    assert payload["omitted_sources"], "the event must name what was dropped or cut"
    assert all(item["reason"].startswith("token_budget") for item in payload["omitted_sources"])


# The window itself -------------------------------------------------------------------
def test_probed_window_beats_the_hand_entered_one() -> None:
    entry = ModelCatalogEntry(
        provider="ollama",
        model="qwen3:8b",
        profiles={"logical/general"},
        context_tokens=32_000,
        discovered_context_tokens=40_960,
        context_slots=2,
    )
    # 32 000 was the operator's guess; the model reports 40 960 and the daemon serves it
    # through two sequences, so one request gets 20 480.
    assert entry.effective_context_tokens == 20_480
    assert entry.context_window_source == "provider_probe"
    # ...and the daemon must still be asked to load the whole thing.
    assert entry.provider_context_request == 40_960


def test_an_unprobed_route_falls_back_to_the_declared_window() -> None:
    entry = ModelCatalogEntry(
        provider="ollama", model="unprobed", profiles={"logical/general"}, context_tokens=8_192
    )
    assert entry.effective_context_tokens == 8_192
    assert entry.context_window_source == "operator_declared"


def test_eligibility_asks_about_the_model_and_budgeting_about_the_request() -> None:
    """Two different questions that a single ``context_tokens`` field conflated.

    ``min_context_tokens`` selects a class of model: a 40 960-token model is still a
    40 960-token model when the daemon serves it through two sequences. What one request
    may occupy is a separate, smaller number, and it is the budget that must respect it.
    Collapsing the two would make every local route ineligible for the built-in agents
    and silently divert their turns to the deterministic provider.
    """

    entry = ModelCatalogEntry(
        provider="ollama",
        model="split",
        profiles={"logical/general"},
        context_tokens=32_000,
        discovered_context_tokens=40_960,
        context_slots=2,
    )
    assert entry.advertised_context_tokens == 40_960
    assert entry.effective_context_tokens == 20_480

    from punty.models.gateway import ModelGateway

    gateway = ModelGateway.__new__(ModelGateway)
    gateway.catalog = [entry]
    gateway.providers = {}
    gateway._provider_failures = {entry.provider: 0}

    def request_for(minimum: int) -> ModelRequest:
        return ModelRequest(
            request_id="modelreq_x",
            workspace_id="ws",
            run_id="run",
            agent_instance_id="agent",
            profile="logical/general",
            messages=[],
            requirements=ModelRequirements(min_context_tokens=minimum),
        )

    assert gateway.candidates(request_for(32_000))
    assert gateway.candidates(request_for(65_536)) == []

    # The budget for that eligible route is still the per-request window, not 40 960.
    budget = resolve_context_budget(
        gateway,
        profile="logical/general",
        requirements=ModelRequirements(min_context_tokens=32_000),
    )
    assert budget.window_tokens == 20_480


# Budget derivation -------------------------------------------------------------------
def test_reserved_output_never_consumes_a_small_window() -> None:
    """A fixed 8 000-token reservation would leave a 4 096-token route with nothing."""

    budget = budget_for_window(4_096, route="ollama:small", window_source="provider_probe")
    assert budget.reserved_output_tokens < budget.max_input_tokens
    assert budget.max_input_tokens - budget.reserved_output_tokens > 0


def test_agent_context_policy_is_a_ceiling_not_a_grant() -> None:
    """``context_policy.max_input_tokens`` existed in every definition and was read by nothing."""

    definition = {"context_policy": {"max_input_tokens": 4_000}}
    assert context_policy_ceiling(definition) == 4_000

    bounded = budget_for_window(
        40_960, route="ollama:big", window_source="provider_probe", policy_ceiling=4_000
    )
    assert bounded.max_input_tokens == 4_000
    assert bounded.policy_ceiling_tokens == 4_000

    # A ceiling above the window cannot create tokens the model does not have.
    unbounded = budget_for_window(
        8_192, route="ollama:small", window_source="provider_probe", policy_ceiling=120_000
    )
    assert unbounded.max_input_tokens < 8_192
    assert unbounded.policy_ceiling_tokens is None


def test_an_unresolvable_route_yields_a_labelled_conservative_budget(state) -> None:
    state.models.catalog = []
    budget = resolve_context_budget(state.models, profile="logical/nothing-matches")
    assert budget.window_source == "unresolved"
    assert budget.route is None
    assert budget.window_tokens == UNRESOLVED_WINDOW_TOKENS


# The provider must ask for the window ------------------------------------------------
def test_ollama_always_states_the_window_it_needs() -> None:
    """Omitting ``num_ctx`` is what pinned every route to the daemon's 4 096 default."""

    provider = OllamaProvider("http://127.0.0.1:11434")
    entry = ModelCatalogEntry(
        provider="ollama",
        model="qwen3:8b",
        profiles={"logical/general"},
        context_tokens=32_000,
        discovered_context_tokens=40_960,
        context_slots=2,
    )
    request = ModelRequest(
        request_id="modelreq_x",
        workspace_id="ws",
        run_id="run",
        agent_instance_id="agent",
        profile="logical/general",
        messages=[],
    )
    options = provider._options(entry, request)
    assert options["num_ctx"] == 40_960

    # An operator override remains the escape hatch for a provider that cannot be probed.
    overridden = entry.model_copy(update={"metadata": {"num_ctx": 8_192}})
    assert provider._options(overridden, request)["num_ctx"] == 8_192


@pytest.mark.asyncio
async def test_an_undetected_window_split_is_learned_from_the_first_truncation(state) -> None:
    """The backstop for a route nobody probed.

    If a provider evaluates a clean fraction of the window we asked it to load, that
    fraction is the window. Learning it from the response means the harness converges on
    the truth without an operator noticing anything, and it only ever shrinks its own
    assumption.
    """

    from punty.models.providers.fake import FakeModelProvider

    class HalvingProvider(FakeModelProvider):
        """Stands in for a daemon serving its loaded window through two sequences."""

        name = "fake"

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest):
            response = await super().invoke(entry, request)
            response.usage.input_tokens = entry.provider_context_request // 2
            return response

    state.models.register_provider(HalvingProvider())
    entry = next(item for item in state.models.list_catalog() if item.provider == "fake")
    state.models.register_model(
        entry.model_copy(update={"discovered_context_tokens": 8_192, "context_slots": 1})
    )
    run, agent_instance_id = await make_run_and_agent(state, "slot-learning")

    # Sized to fill the assumed 8 192-token window without exceeding it, so the gateway
    # dispatches and the halved reply is the only evidence of a split. Derived from the
    # estimator rather than hard-coded, so a recalibration cannot silently turn this
    # into a prompt too small to prove anything.
    prompt = "q"
    while estimate_tokens(prompt) < 7_800:
        prompt += "q" * 500
    assert estimate_tokens(prompt) < 8_192

    await state.models.invoke(
        make_request(
            run,
            agent_instance_id,
            prompt=prompt,
            requirements=ModelRequirements(min_context_tokens=1_000),
        ),
        "corr_slot_learning",
    )

    corrected = next(item for item in state.models.list_catalog() if item.provider == "fake")
    assert corrected.context_slots == 2
    assert corrected.effective_context_tokens == 4_096

    usage = [
        event.payload
        for event in state.journal.list(run.id)
        if event.event_kind == "model.usage_recorded"
    ]
    assert usage[-1]["prompt_accounting_status"] == "provider_truncation_suspected"
    assert usage[-1]["context_slots_corrected_to"] == 2


@pytest.mark.asyncio
async def test_a_route_too_small_for_the_prompt_is_refused_not_truncated(state) -> None:
    """Reaching the provider's own truncation is a defect, so the gateway stops first."""

    run, agent_instance_id = await make_run_and_agent(state, "window-guard")
    entry = next(item for item in state.models.list_catalog() if item.provider == "fake")
    state.models.register_model(
        entry.model_copy(update={"discovered_context_tokens": 2_048, "context_slots": 1})
    )
    request = make_request(
        run,
        agent_instance_id,
        prompt="z" * 200_000,
        requirements=ModelRequirements(min_context_tokens=1_000),
    )

    with pytest.raises(RuntimeError):
        await state.models.invoke(request, "corr_window_guard")

    refusals = [
        event.payload
        for event in state.journal.list(run.id)
        if event.event_kind == "model.request_failed"
        and "context window" in str(event.payload.get("detail", ""))
    ]
    assert refusals, "refusing on window size must be an evented routing decision"
    assert refusals[0]["context_window_tokens"] == 2_048
    assert refusals[0]["estimated_prompt_tokens"] > 2_048


@pytest.mark.asyncio
async def test_usage_events_reconcile_the_estimate_against_the_provider(state) -> None:
    """``model.usage_recorded`` must carry both numbers, or drift stays invisible."""

    run, agent_instance_id = await make_run_and_agent(state, "accounting")
    await state.models.invoke(
        make_request(run, agent_instance_id, prompt="Reply briefly."), "corr_accounting"
    )
    usage = [
        event.payload
        for event in state.journal.list(run.id)
        if event.event_kind == "model.usage_recorded"
    ]
    assert usage
    assert usage[-1]["estimated_prompt_tokens"] > 0
    assert usage[-1]["context_window_tokens"] > 0
    assert "prompt_accounting_status" in usage[-1]


# The estimator ------------------------------------------------------------------------
def test_identifier_and_timestamp_text_is_not_underestimated() -> None:
    """The old ``chars_div_3`` claimed a third of the truth for this content.

    Event payloads, ULIDs, and ISO timestamps are most of what the harness replays into
    a prompt, and they tokenize at roughly one token per character. Underestimating is
    what lets a prompt overflow a window, so this is the direction that must not fail.
    """

    dense = "2026-08-11T17:13:22.167023444-04:00 5578204118 40960 " * 200
    measured = 10_600  # live prompt_eval_count for this exact string, qwen3:8b
    old_estimator = max(1, (len(dense) + 2) // 3)
    assert old_estimator < measured * 0.4  # the defect: 3 534 against 10 600

    assert estimate_tokens(dense) >= measured * (1 - UNDERESTIMATE_TOLERANCE)


@pytest.mark.parametrize(
    "text,measured",
    [
        ("ctxsrc_01K2M9QR7XV4B8 toolinv_01K2M9QR7XV4B9 modelreq_01K2M9QR7XV4BA\n" * 150, 7_200),
        ("2026-08-11T17:13:22.167023444-04:00 5578204118 40960 " * 200, 10_600),
    ],
)
def test_estimator_stays_inside_its_stated_error_band(text: str, measured: int) -> None:
    """Calibration is only a claim if something checks it against the measurements."""

    estimated = estimate_tokens(text)
    assert estimated >= measured * (1 - UNDERESTIMATE_TOLERANCE)


def test_truncation_respects_the_estimator_rather_than_a_fixed_ratio() -> None:
    text = "ctxsrc_01K2M9QR7XV4B8 " * 2_000
    cut = truncate_to_tokens(text, 500, "\n[TRUNCATED]")
    assert estimate_tokens(cut) <= 500
    assert cut.endswith("\n[TRUNCATED]")


@pytest.mark.parametrize("count,measured", [(1, 118), (5, 530), (20, 1_541), (71, 4_676)])
def test_tool_payload_estimate_brackets_the_measured_cost(count: int, measured: int) -> None:
    """Tool definitions occupy the window and are not in ``messages``.

    They must be reserved for, but not by serialising them as text: a repetitive
    catalog tokenizes at ~7.7 characters per token, so the generic estimator reads
    4 676 real tokens as 15 911 and reserves away most of a local model's window.
    Sizes here are the live differenced ``prompt_eval_count`` for the harness catalog.
    """

    tools = [
        {
            "type": "function",
            "function": {
                "name": f"pack.tool_{index}",
                "description": "A governed tool exposed to the model.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
        }
        for index in range(count)
    ]
    estimated = estimate_tool_payload_tokens(tools)
    assert estimated >= measured, "under-reserving lets the tool catalog overflow"
    assert estimated <= measured * 3, "over-reserving refuses turns that would have fit"


def test_no_tools_costs_nothing() -> None:
    assert estimate_tool_payload_tokens(None) == 0
    assert estimate_tool_payload_tokens([]) == 0


def test_prompt_estimate_counts_the_chat_template_framing() -> None:
    from punty.models.base import ChatMessage

    messages = [
        ChatMessage(role="system", content="instructions"),
        ChatMessage(role="user", content="question"),
    ]
    assert estimate_prompt_tokens(messages) > sum(
        estimate_tokens(message.content) for message in messages
    )
