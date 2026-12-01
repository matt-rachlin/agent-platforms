"""Cancellation actually stops work, and a fan-out never half-materializes a team.

Both behaviours were reproduced live: a cancelled run kept emitting
``agent.message_sent``/``turn.completed`` after ``run.cancelled``, and a fan-out wider
than ``delegation.max_children`` created every task row and half the children before
refusing, leaving running instances and allocated worktrees behind.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from punty.domain import AgentState, RunCreate, RunState, TaskState, WorkspaceCreate
from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)


@pytest.fixture()
async def graph_state(harness_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PUNTY_RUNTIME", "langgraph")
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    state = build_state()
    state.control.seed_definitions()
    try:
        yield state
    finally:
        await state.runtime.close()


class SlowProvider(ModelProvider):
    """A provider whose call is long enough for a cancellation to land mid-flight."""

    name = "slow-fake"

    def __init__(self, delay: float = 0.2) -> None:
        self.delay = delay
        self.started = asyncio.Event()
        self.calls = 0

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        self.started.set()
        await asyncio.sleep(self.delay)
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content="an answer produced while the operator was cancelling",
            usage=ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        )

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True}


def _install_slow_provider(state: Any, delay: float = 0.2) -> SlowProvider:
    provider = SlowProvider(delay)
    state.models.register_provider(provider)
    state.models.register_model(
        ModelCatalogEntry(
            provider=provider.name,
            model="slow-1",
            profiles={
                "logical/general",
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
            },
            capabilities={"tools", "structured_output"},
            context_tokens=128_000,
            priority=1,
        )
    )
    return provider


async def _new_run(
    state: Any, title: str = "cancellation run", *, selection: str = "slow-fake:slow-1"
):
    workspace = await state.control.create_workspace(WorkspaceCreate(name="cancel-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title=title))
    return state.store.update_run_model_profile(run.id, run.model_profile, selection)


def _kinds(state: Any, run_id: str) -> list[str]:
    return [event.event_kind for event in state.journal.list(run_id, limit=10_000)]


def _narrow_delegation_ceiling(state: Any, max_children: int) -> None:
    """Lower the operator ceiling so the fan-out parser's own cap is not the binding one."""
    narrowed = state.runtime.operator_grants.model_copy(update={"max_children": max_children})
    state.runtime.operator_grants = narrowed
    state.runtime.workspace_grants = narrowed


# -- B3: cancellation ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_discards_an_in_flight_turn_instead_of_completing_it(
    graph_state,
) -> None:
    state = graph_state
    provider = _install_slow_provider(state, delay=0.4)
    run = await _new_run(state)

    turn = asyncio.create_task(state.runtime.process_message(run.id, "Say something.", "discuss"))
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await state.control.cancel_run(run.id)
    await asyncio.wait_for(turn, timeout=10)

    assert state.store.get_run(run.id).state is RunState.CANCELLED
    kinds = _kinds(state, run.id)
    after_terminal = kinds[kinds.index("run.cancelled") + 1 :]
    # The answer the model was still producing is discarded, not appended: no run,
    # turn, task, or agent lifecycle event may follow the terminal event.
    assert not [
        kind
        for kind in after_terminal
        if kind.startswith(("run.", "turn.", "task.", "agent.", "plan.", "team."))
    ], after_terminal
    # Cancellation is cooperative, so the one already-dispatched provider request may
    # still land. Its cost is recorded rather than silently dropped.
    assert set(after_terminal) <= {"model.request_completed", "model.usage_recorded"}
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_cancel_resolves_every_agent_instance_and_task(graph_state) -> None:
    state = graph_state
    _install_slow_provider(state, delay=0.05)
    run = await _new_run(state, "unwind run")
    await state.runtime.process_message(run.id, "Say something.", "discuss")
    task = state.store.create_task(run.id, "left over", "queued work", 1)

    await state.control.cancel_run(run.id)

    assert state.store.get_task(task.id).state is TaskState.CANCELLED
    assert all(
        instance.state is AgentState.CANCELLED
        for instance in state.store.list_agent_instances(run.id)
    )
    kinds = _kinds(state, run.id)
    assert kinds.index("task.cancelled") < kinds.index("run.cancelled")
    assert kinds.index("agent.instance_cancelled") < kinds.index("run.cancelled")


@pytest.mark.asyncio
async def test_a_queued_message_cannot_resurrect_a_cancelled_run(graph_state) -> None:
    state = graph_state
    _install_slow_provider(state, delay=0.01)
    run = await _new_run(state, "resurrection")
    await state.control.cancel_run(run.id)
    before = len(state.journal.list(run.id, limit=10_000))

    await state.runtime.process_message(run.id, "Anything at all.", "discuss")

    assert state.store.get_run(run.id).state is RunState.CANCELLED
    assert len(state.journal.list(run.id, limit=10_000)) == before


@pytest.mark.asyncio
async def test_cancel_refuses_to_overwrite_a_failed_run(graph_state) -> None:
    state = graph_state
    run = await _new_run(state, "already failed")
    state.store.update_run_state(run.id, RunState.FAILED)

    result = await state.control.cancel_run(run.id)

    assert result.state is RunState.FAILED
    assert "run.cancel_requested" not in _kinds(state, run.id)


# -- B2: fan-out ceiling ---------------------------------------------------------------
def _fanout_prompt(count: int) -> str:
    replies = " ".join(f"respond with 'reply-{index}'" for index in range(1, count + 1))
    return f"Fan out {count} agents and {replies}."


@pytest.mark.asyncio
async def test_fanout_beyond_max_children_materializes_nothing(graph_state) -> None:
    state = graph_state
    _install_slow_provider(state, delay=0.01)
    _narrow_delegation_ceiling(state, 2)
    run = await _new_run(state, "over-wide fan-out")
    # The root's ceiling is its definition's delegation.max_children, attenuated
    # against the operator ceiling; ask for strictly more than that.
    root = await state.runtime.ensure_root_agent(state.store.get_run(run.id), "corr_test")
    ceiling = root.grants.max_children
    assert ceiling == 2

    await state.runtime.process_message(run.id, _fanout_prompt(ceiling + 1), "execute")

    assert state.store.list_tasks(run.id) == []
    assert [
        instance
        for instance in state.store.list_agent_instances(run.id)
        if instance.parent_agent_instance_id is not None
    ] == []
    assert state.store.list_team_instances(run.id) == []
    kinds = _kinds(state, run.id)
    assert "agent.rejected" in kinds
    assert "run.failed" not in kinds
    assert "task.created" not in kinds
    completed = [
        event
        for event in state.journal.list(run.id, limit=10_000)
        if event.event_kind == "turn.completed"
    ]
    assert completed[-1].payload["status"] == "fanout_refused"
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_fanout_within_the_ceiling_completes_and_closes_the_team(
    graph_state,
) -> None:
    state = graph_state
    _install_slow_provider(state, delay=0.01)
    run = await _new_run(state, "sized fan-out")
    root = await state.runtime.ensure_root_agent(state.store.get_run(run.id), "corr_test")
    width = min(2, root.grants.max_children)

    await state.runtime.process_message(run.id, _fanout_prompt(width), "execute")

    tasks = state.store.list_tasks(run.id)
    assert len(tasks) == width
    assert {task.state for task in tasks} == {TaskState.COMPLETED}
    teams = state.store.list_team_instances(run.id)
    assert len(teams) == 1 and teams[0].state.value == "completed"
    assert all(
        instance.state is AgentState.COMPLETED
        for instance in state.store.list_agent_instances(run.id)
    )
    kinds = _kinds(state, run.id)
    assert "team.completed" in kinds
    assert kinds[-1] == "turn.completed"
