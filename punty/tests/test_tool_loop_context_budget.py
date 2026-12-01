"""The bounded tool loop must stay inside the model's context window.

The context engine budgets the *first* request of a turn. Every round after it appends
an assistant message and one tool result per call, and before this change nothing
re-measured the total: tool results were capped at 32 768 *characters*, which is not the
unit a context window is measured in — 32 KB of identifiers and timestamps is roughly
four times the tokens of 32 KB of prose. Enough rounds overflow the window, every
candidate route is then refused for size, and the run dies of a prompt the harness grew
itself.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.ids import new_id
from punty.models.base import (
    ChatMessage,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelToolCall,
)
from punty.models.tokens import estimate_request_tokens, estimate_tokens
from punty.policy.models import GrantSet
from punty.runtime.tool_loop import (
    MIN_TOOL_RESULT_TOKENS,
    invoke_with_tools,
    tool_schema,
)
from punty.tools.builtins import builtin_tools

TOOL_NAMES = {"task.manage", "workspace.read", "memory.create"}


async def _agent(state: Any, name: str) -> tuple[Any, Any]:
    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(workspace.id, name, "budget-test", "logical/general", 5.0)
    definition = deepcopy(builtins()[0])
    definition.update({"id": None, "name": "budget-test", "title": "Budget test"})
    definition["capabilities"]["tools"] = sorted(TOOL_NAMES)
    ceiling = GrantSet(
        tools=TOOL_NAMES,
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_budget",
    )
    return run, compiled


def _manifests() -> list[Any]:
    return [item for item in builtin_tools() if item.name in TOOL_NAMES]


def _request(run: Any, agent_instance_id: str) -> ModelRequest:
    return ModelRequest(
        request_id=new_id("modelreq"),
        workspace_id=run.workspace_id,
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        profile="logical/general",
        messages=[
            ChatMessage(role="system", content="You are a careful assistant."),
            ChatMessage(role="user", content="Inspect the workspace."),
        ],
        requirements=ModelRequirements(min_context_tokens=8_000),
    )


class _BulkyToolModel:
    """Calls a tool every round, and records the exact prompt it was sent each time."""

    def __init__(self, rounds: int) -> None:
        self.rounds = rounds
        self.prompts: list[list[ChatMessage]] = []
        self.tools: list[list[dict[str, Any]]] = []

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        self.prompts.append(list(request.messages))
        self.tools.append(list(request.tools))
        if len(self.prompts) > self.rounds:
            return ModelResponse(
                request_id=request.request_id,
                provider="native",
                model="scripted",
                content="done",
            )
        return ModelResponse(
            request_id=request.request_id,
            provider="native",
            model="scripted",
            content="",
            tool_calls=[
                ModelToolCall(
                    id=f"call_{len(self.prompts)}",
                    name="workspace.read",
                    # A distinct path each round, so the repeat-call refusal never fires.
                    arguments={"path": f"report-{len(self.prompts)}.txt"},
                )
            ],
        )


class _BulkyTools:
    """A broker stand-in returning a very large, token-dense result every time."""

    def __init__(self, payload_chars: int = 30_000) -> None:
        # Identifier- and digit-dense, which is where characters and tokens diverge most.
        self.payload = " ".join(
            f"evt_01K2P{index:05d}QRSTUVWXYZ 2026-08-11T17:13:22.167023-04:00"
            for index in range(payload_chars // 60)
        )

    async def invoke(self, request: Any) -> dict[str, Any]:
        return {
            "decision": {"requires_approval": False},
            "result": {"status": "succeeded", "structured_value": {"content": self.payload}},
        }


@pytest.mark.asyncio
async def test_a_tool_result_is_capped_in_tokens_not_characters(state: Any) -> None:
    run, compiled = await _agent(state, "loop-token-cap")
    models = _BulkyToolModel(rounds=1)
    budget = 6_000

    await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,
        tools=_BulkyTools(),
        manifests=_manifests(),
        granted_names=TOOL_NAMES,
        correlation_id="corr_token_cap",
        max_rounds=3,
        max_prompt_tokens=budget,
    )

    tool_messages = [
        message for prompt in models.prompts for message in prompt if message.role == "tool"
    ]
    assert tool_messages, "the loop never delivered a tool result"
    for message in tool_messages:
        # The character ceiling alone would have allowed ~20 000 tokens here.
        assert (
            estimate_tokens(message.content) <= max(MIN_TOOL_RESULT_TOKENS, int(budget * 0.25)) + 1
        )


@pytest.mark.asyncio
async def test_every_round_is_re_budgeted_against_the_window(state: Any) -> None:
    """Not just the first request — the loop is what grows the prompt."""

    run, compiled = await _agent(state, "loop-rebudget")
    models = _BulkyToolModel(rounds=5)
    budget = 6_000

    result = await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,
        tools=_BulkyTools(),
        manifests=_manifests(),
        granted_names=TOOL_NAMES,
        correlation_id="corr_rebudget",
        max_rounds=6,
        max_calls=12,
        max_prompt_tokens=budget,
    )

    assert len(models.prompts) >= 4, "the loop did not run enough rounds to grow"
    for index, prompt in enumerate(models.prompts):
        sent = estimate_request_tokens(prompt, models.tools[index], None)
        assert sent <= budget, f"round {index} sent {sent} tokens against a {budget} budget"
    assert result.degradations, "eviction happened but was not reported"
    assert result.degradations[0]["reason"] == "tool_loop_round_evicted"


@pytest.mark.asyncio
async def test_eviction_keeps_the_operator_prompt_and_pairs_calls_with_results(
    state: Any,
) -> None:
    """A tool result whose assistant call was evicted is a protocol error."""

    run, compiled = await _agent(state, "loop-pairing")
    models = _BulkyToolModel(rounds=5)

    await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,
        tools=_BulkyTools(),
        manifests=_manifests(),
        granted_names=TOOL_NAMES,
        correlation_id="corr_pairing",
        max_rounds=6,
        max_calls=12,
        max_prompt_tokens=6_000,
    )

    final = models.prompts[-1]
    # The operator's own message is never what gets evicted.
    assert any(
        message.role == "user" and "Inspect the workspace." in message.content for message in final
    )
    # Every tool message is preceded by an assistant message carrying tool calls.
    open_calls: set[str] = set()
    for message in final:
        if message.role == "assistant" and message.tool_calls:
            open_calls = {
                str(call.get("id") or call.get("function", {}).get("name"))
                for call in message.tool_calls
            }
        elif message.role == "tool":
            assert open_calls, "a tool result survived without its assistant call"


@pytest.mark.asyncio
async def test_the_model_is_told_when_earlier_rounds_were_removed(state: Any) -> None:
    run, compiled = await _agent(state, "loop-notice")
    models = _BulkyToolModel(rounds=5)

    await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,
        tools=_BulkyTools(),
        manifests=_manifests(),
        granted_names=TOOL_NAMES,
        correlation_id="corr_notice",
        max_rounds=6,
        max_calls=12,
        max_prompt_tokens=6_000,
    )

    final = "\n".join(message.content for message in models.prompts[-1])
    assert "were removed from this conversation" in final
    # One notice, not one per eviction.
    assert final.count("were removed from this conversation") == 1


@pytest.mark.asyncio
async def test_no_budget_preserves_the_previous_behaviour(state: Any) -> None:
    """Callers that pass no window keep the old unbounded behaviour, unchanged."""

    run, compiled = await _agent(state, "loop-nobudget")
    models = _BulkyToolModel(rounds=2)

    result = await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,
        tools=_BulkyTools(),
        manifests=_manifests(),
        granted_names=TOOL_NAMES,
        correlation_id="corr_nobudget",
        max_rounds=4,
    )
    assert result.degradations == []
    tool_messages = [message for message in models.prompts[-1] if message.role == "tool"]
    assert tool_messages
    assert all(len(message.content) <= 32_768 + 64 for message in tool_messages)


def test_the_tool_schemas_are_counted_against_the_round_budget() -> None:
    """Tool definitions occupy the same window and must be part of the measurement."""

    manifests = _manifests()
    schemas = [tool_schema(manifest) for manifest in manifests]
    messages = [ChatMessage(role="user", content="hello")]
    assert estimate_request_tokens(messages, schemas, None) > estimate_request_tokens(
        messages, [], None
    )


def test_the_bulky_payload_really_is_denser_than_the_character_cap_assumed() -> None:
    """Guards the premise: characters are a bad proxy for this content."""

    payload = _BulkyTools().payload
    content = json.dumps({"ok": True, "outcome": payload})
    assert len(content) > 20_000
    # Well above the ~1 token per 4 characters a character cap implicitly assumes.
    assert estimate_tokens(content) > len(content) / 4
