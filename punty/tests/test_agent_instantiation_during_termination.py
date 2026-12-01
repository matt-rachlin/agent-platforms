"""Instantiating an agent onto a run that is ending, and the bookkeeping that follows.

Two defects, both introduced by state that moves while ``AgentFactory.instantiate``
is awaiting something.

**A new instance on a dying run.** ``create_agent_instance`` is a creation, not a
transition, so the run state machine the store now enforces does not see it: the
INSERT succeeds against a run in any state at all. ``instantiate`` read the run
once, at the top, and then awaited a hook dispatch, two offloaded reads and a
journal append before creating the instance -- so the state it checked (nothing,
in fact, beyond the workspace) was four awaits old by the time it mattered.

``ControlService.cancel_run`` writes ``cancel_requested`` and then calls
``terminate_run``, which resolves every task and agent instance, re-reads them, and
*refuses to finish* if a new one has appeared. An instance created during that
sweep therefore turns the operator's cancellation into a 409 and leaves the run
parked at ``cancel_requested`` owning a live agent: it neither stopped nor
continued. An instance created just after the sweep instead leaves a terminal run
owning a non-terminal agent -- the leak ``run_termination`` was written to remove.

**A conflict replacing the real failure.** ``instantiate`` wraps its Git
provisioning in ``except BaseException: <mark the instance failed>; raise``. Now
that the store enforces the agent state machine, that bookkeeping write raises
``Conflict`` when the instance has already been resolved by a concurrent sweep --
and an exception raised inside an ``except`` block is what the caller sees. The
operator would get "a cancelled agent instance cannot become failed" in place of
the provisioning error that actually broke the run.

Every interleaving here is driven by ``asyncio.Event`` through ``EventHub.publish``,
which both paths reach. Nothing sleeps and nothing races. See ``_park_on`` for why
the seam is the hub and not the journal.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.control.run_termination import leaked_runs
from punty.domain import AgentState, RunState
from punty.errors import Conflict
from punty.events.hub import EventHub
from punty.events.models import EventEnvelope
from punty.policy.models import GrantSet


def _ceiling(state: Any) -> GrantSet:
    return GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=4,
    )


def _live_run(state: Any, name: str) -> Any:
    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(workspace.id, name, "worker-engineer", "logical/general", 2.0)
    return state.store.update_run_state(run.id, RunState.RUNNING, expected=RunState.CREATED)


def _instantiate(state: Any, run_id: str, correlation_id: str) -> Awaitable[Any]:
    definition = next(item for item in builtins() if item["name"] == "worker-engineer")
    ceiling = _ceiling(state)
    return state.agent_factory.instantiate(
        run_id=run_id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id=correlation_id,
    )


def _park_on(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
    gates: dict[str, tuple[asyncio.Event, asyncio.Event]],
) -> None:
    """Suspend on named event kinds until each gate is released.

    The seam is ``EventHub.publish``, not ``EventJournal.append``. This test was
    written against a tree where the cancellation sweep awaited ``journal.append``;
    the sweep now records each participant's outcome and its event in one
    transaction and appends through the *synchronous* ``append_sync``, so patching
    the async ``append`` stopped intercepting ``task.cancelled`` altogether and
    ``await sweep_reached.wait()`` blocked forever.

    Two independently correct changes, landing in parallel worktrees, that only
    conflict once merged — which is what integration is for. ``publish`` is the
    seam both paths still share: it is the first thing that runs after the
    completion transaction commits, so parking there means the durable write has
    landed and only the caller's continuation is outstanding. That is a better
    defined instant than "just before the append" anyway.
    """

    original = EventHub.publish

    async def publish(self: EventHub, event: EventEnvelope) -> None:
        await original(self, event)
        gate = gates.get(event.event_kind)
        if gate is not None:
            reached, release = gate
            reached.set()
            await release.wait()

    monkeypatch.setattr(EventHub, "publish", publish)


@pytest.mark.asyncio
async def test_an_instantiate_that_spans_a_cancellation_is_refused(
    state: Any, harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proven failure, driven deterministically.

    ``instantiate`` starts on a live run and is parked at its ``agent.validated``
    append. The whole cancellation then runs. When ``instantiate`` resumes, the
    state it checked at the top is stale and the run is already ``cancelled`` --
    so the re-read immediately before the INSERT is the only thing standing
    between this and an agent instance attached to a finished run.
    """

    run = _live_run(state, "spanning")
    reached, release = asyncio.Event(), asyncio.Event()
    _park_on(state, monkeypatch, {"agent.validated": (reached, release)})

    spawning = asyncio.create_task(_instantiate(state, run.id, "corr_spanning"))
    await reached.wait()

    # The run ends entirely while the spawn is parked mid-flight.
    await state.control.cancel_run(run.id)
    assert state.store.get_run(run.id).state is RunState.CANCELLED

    release.set()
    with pytest.raises(Conflict, match="cannot gain an agent instance"):
        await spawning

    assert state.store.list_agent_instances(run.id) == []
    assert leaked_runs(state.store, [run.workspace_id]) == []


@pytest.mark.asyncio
async def test_a_spawn_landing_inside_the_cancellation_sweep_does_not_abandon_it(
    state: Any, harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator-visible half: the cancellation must still complete.

    ``terminate_run`` sweeps participants, then re-reads them and raises if a new
    one appeared. Parking the sweep on its first ``task.cancelled`` append puts a
    concurrent ``instantiate`` in exactly that window. Unguarded, the instance
    lands, and the operator's cancel returns 409 with the run stuck at
    ``cancel_requested``.
    """

    run = _live_run(state, "sweeping")
    state.store.create_task(run.id, "in flight", "work the sweep must resolve", 1)

    spawn_reached, spawn_release = asyncio.Event(), asyncio.Event()
    sweep_reached, sweep_release = asyncio.Event(), asyncio.Event()
    _park_on(
        state,
        monkeypatch,
        {
            "agent.validated": (spawn_reached, spawn_release),
            "task.cancelled": (sweep_reached, sweep_release),
        },
    )

    # Both are in flight, each parked at a chosen instant: the spawn past its
    # opening read, the cancellation past `cancel_requested` and mid-sweep.
    spawning = asyncio.create_task(_instantiate(state, run.id, "corr_sweeping"))
    await spawn_reached.wait()
    cancelling = asyncio.create_task(state.control.cancel_run(run.id))
    await sweep_reached.wait()
    assert state.store.get_run(run.id).state is RunState.CANCEL_REQUESTED

    # Release the spawn first, so its INSERT would land between the sweep and the
    # verification that follows it -- the window the invariant check cannot survive.
    spawn_release.set()
    with pytest.raises(Conflict, match="cannot gain an agent instance"):
        await spawning

    sweep_release.set()
    await cancelling

    assert state.store.get_run(run.id).state is RunState.CANCELLED, (
        "the cancellation was abandoned by a spawn that landed inside its sweep"
    )
    assert state.store.list_agent_instances(run.id) == []
    assert leaked_runs(state.store, [run.workspace_id]) == []


@pytest.mark.asyncio
async def test_a_finished_run_gains_no_agent_events_from_a_refused_instantiate(
    state: Any, harness_env: Path
) -> None:
    """The refusal must land before anything is written, not just before the INSERT.

    Between the opening read and the instance INSERT, ``instantiate`` dispatches a
    lifecycle hook, registers the definition and appends ``agent.validated`` to the
    canonical journal. Refusing only at the INSERT still leaves that event on a run
    whose ``run.cancelled`` is already in the stream -- an agent event after the
    run's terminal event, for an instance that never existed. The API transcript is
    a projection of these events, so the operator would see the run acquire an
    agent after it ended.
    """

    run = _live_run(state, "finished")
    await state.control.cancel_run(run.id)
    before = {event.event_id for event in state.store.list_events(run.id)}

    with pytest.raises(Conflict, match="cannot gain an agent instance"):
        await _instantiate(state, run.id, "corr_finished")

    added = [event for event in state.store.list_events(run.id) if event.event_id not in before]
    assert added == [], f"a finished run gained {[event.event_kind for event in added]}"
    assert state.store.list_agent_instances(run.id) == []


class ProvisioningBoom(RuntimeError):
    """A distinctive stand-in for whatever really broke the Git provisioning."""


@pytest.mark.asyncio
async def test_the_provisioning_failure_survives_the_failed_state_bookkeeping(
    state: Any, harness_env: Path
) -> None:
    """The except handler must re-raise the real cause, not a Conflict about itself.

    The instance is resolved by a concurrent sweep *before* provisioning fails --
    modelled here by resolving it inside the failing step, which is what a
    cancellation running alongside would do. The handler then tries to record
    ``failed`` on an already-``cancelled`` instance. With an unconditional
    ``update_agent_state`` that raises Conflict and the caller never learns why the
    agent could not be provisioned.
    """

    run = _live_run(state, "bookkeeping")
    original = state.git.allocate_worktree

    def resolve_then_fail(*args: Any, **kwargs: Any) -> object:
        request = args[1]
        state.store.update_agent_state(
            request.agent_instance_id,
            AgentState.CANCELLED,
            expected=AgentState.CREATED,
        )
        raise ProvisioningBoom("the worktree could not be allocated")

    state.git.allocate_worktree = resolve_then_fail  # type: ignore[method-assign]
    try:
        with pytest.raises(ProvisioningBoom):
            await _instantiate(state, run.id, "corr_bookkeeping")
    finally:
        state.git.allocate_worktree = original  # type: ignore[method-assign]

    instances = state.store.list_agent_instances(run.id)
    assert [item.state for item in instances] == [AgentState.CANCELLED], (
        "the bookkeeping write overwrote an outcome that was already on record"
    )


@pytest.mark.asyncio
async def test_a_provisioning_failure_on_a_live_instance_is_still_recorded(
    state: Any, harness_env: Path
) -> None:
    """The control: with no race, the handler still marks the instance failed."""

    run = _live_run(state, "recorded")
    original = state.git.allocate_worktree

    def fail(*args: Any, **kwargs: Any) -> object:
        raise ProvisioningBoom("the worktree could not be allocated")

    state.git.allocate_worktree = fail  # type: ignore[method-assign]
    try:
        with pytest.raises(ProvisioningBoom):
            await _instantiate(state, run.id, "corr_recorded")
    finally:
        state.git.allocate_worktree = original  # type: ignore[method-assign]

    instances = state.store.list_agent_instances(run.id)
    assert [item.state for item in instances] == [AgentState.FAILED]


def test_the_guarded_insert_contains_no_suspension_point() -> None:
    """A structural guard for the property the behavioural tests above depend on.

    ``_create_instance_on_a_live_run`` is correct only because the state read and
    the INSERT run in one uninterrupted slice of the event loop thread. Introducing
    an ``await`` between them -- or making the helper itself ``async`` -- would
    reopen the window silently: the tests above would keep passing, because they
    park the *other* coroutine at a fixed point rather than at whatever new one an
    await here would create. This does not replace them; it protects their premise.
    """

    import ast
    import inspect
    import textwrap

    from punty.agents.factory import AgentFactory

    source = textwrap.dedent(inspect.getsource(AgentFactory._create_instance_on_a_live_run))
    definition = ast.parse(source).body[0]
    assert isinstance(definition, ast.FunctionDef), (
        "the guarded INSERT became a coroutine; it may now be suspended mid-check"
    )
    suspensions = [
        node
        for node in ast.walk(definition)
        if isinstance(node, ast.Await | ast.AsyncWith | ast.AsyncFor | ast.Yield | ast.YieldFrom)
    ]
    assert suspensions == [], "a suspension point reopened the read-then-INSERT window"
