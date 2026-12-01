"""Two terminators, one ending: the journal must record exactly one.

``terminate_run``'s docstring has always claimed idempotence. It was not true. The
"already terminal?" guard is a read; the write that acts on it happens after the
whole participant sweep, several ``await`` points later. The audit reproduced the
consequence on unpatched production paths: the runtime recording ``run.failed``
(``_record_unhandled_run_error``) while an operator cancelled the same run
(``ControlService.cancel_run``) left the journal holding ``run.failed`` *and*
``run.cancelled`` for one run, and ``task.failed`` *and* ``task.cancelled`` for one
task. The journal is the specification's sole source of truth for the transcript and
the audit record, so "which of these two endings happened" became unanswerable.

How the interleaving is driven
------------------------------
Never by a sleep and never by a thread race hoped to land. Each test parks the first
terminator at a real suspension point in the shipped code -- the
``await journal.hub.publish(...)`` that follows each participant's committed
outcome -- using an ``asyncio.Event``. While it is parked, the second writer runs to
completion. Only then is the first released, so "the first terminator resumes into a
world that moved under it" is a fact of the test rather than a coincidence of
scheduling.

What each test binds
--------------------
Two of these fail under the *pre-store-machine* code by appending a duplicate event,
and would still fail under a fix that only leaned on the store's transition table:
they race two writers to the *same* outcome, which the table permits as an idempotent
same-state rewrite (``lifecycle_states.require_transition``: ``requested is
current`` is always legal). Only the ``expected=`` compare-and-set in
``run_termination`` suppresses the second event. The rest bind the response to a lost
race: ``None`` or the winner's row, never an exception raised at a caller that has
nothing left to do.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from punty.domain import (
    AgentState,
    RunCreate,
    RunState,
    TaskState,
    WorkspaceCreate,
)
from punty.events.models import Actor, EventEnvelope

PARK_TIMEOUT_S = 15.0

SYSTEM = Actor(type="system", id="control_plane")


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


class Park:
    """Hold the first publish of one event kind until the test lets it go.

    ``resolve_run_participants`` publishes each participant's envelope on the loop
    thread *after* its transaction commits, so this is a suspension point that
    exists in the shipped path -- not one manufactured for the test. Parking there
    puts the terminator provably past its guard read and mid-sweep, with its write
    of the run state still ahead of it.
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.event: EventEnvelope | None = None

    def install(self, state: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        real_publish = state.journal.hub.publish

        async def publish(event: EventEnvelope) -> None:
            await real_publish(event)
            if event.event_kind == self.kind and self.event is None:
                self.event = event
                self.reached.set()
                await self.release.wait()

        monkeypatch.setattr(state.journal.hub, "publish", publish)

    async def wait(self) -> EventEnvelope:
        await asyncio.wait_for(self.reached.wait(), timeout=PARK_TIMEOUT_S)
        assert self.event is not None
        return self.event


def _kinds(state: Any, run_id: str) -> list[str]:
    return [event.event_kind for event in state.journal.list(run_id, limit=10_000)]


def _events(state: Any, run_id: str, kind: str) -> list[EventEnvelope]:
    return [e for e in state.journal.list(run_id, limit=10_000) if e.event_kind == kind]


async def _running_run(state: Any, title: str):
    workspace = await state.control.create_workspace(WorkspaceCreate(name=f"ws-{title[:12]}"))
    run = await state.control.create_run(workspace.id, RunCreate(title=title))
    state.store.update_run_state(run.id, RunState.RUNNING, expected={RunState.CREATED})
    return run


def _instance(state: Any, run_id: str, name: str, *, ordinal: int = 0):
    definition = state.store.list_agent_definitions()[0]
    return state.store.create_agent_instance(
        run_id,
        definition["id"],
        f"{name}-{ordinal}",
        name,
        "logical/general",
        [],
        state=AgentState.RUNNING,
    )


# -- the run's own terminal transition ------------------------------------------------
@pytest.mark.asyncio
async def test_the_losing_terminator_appends_no_second_terminal_run_event(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two terminators, same outcome: one ``run.cancelled``, not two.

    Same outcome on purpose. ``cancelled -> cancelled`` is a legal same-state rewrite
    in ``RUN_TRANSITIONS`` -- it has to be, so an at-least-once redelivery stays
    idempotent -- so the store's transition table does *not* refuse the loser's
    write. Nothing but ``terminate_run``'s own ``expected=NON_TERMINAL_RUN_STATES``
    compare-and-set stops the second ``run.cancelled`` from being appended, which is
    what makes this the test that binds the fix rather than the layer beneath it.
    """

    from punty.control.run_termination import terminate_run

    state = graph_state
    run = await _running_run(state, "double-cancel")
    task = state.store.create_task(run.id, "in flight", "", 1)
    state.store.update_task_state(task.id, TaskState.RUNNING, expected={TaskState.QUEUED})

    park = Park("task.cancelled")
    park.install(state, monkeypatch)

    loser = asyncio.create_task(
        terminate_run(
            state.store,
            state.journal,
            run.id,
            RunState.CANCELLED,
            correlation_id="corr_loser",
            actor=SYSTEM,
            reason="the runtime observed the cancellation token",
        )
    )
    await park.wait()

    # The second terminator runs start to finish while the first is parked mid-sweep.
    winner = await terminate_run(
        state.store,
        state.journal,
        run.id,
        RunState.CANCELLED,
        correlation_id="corr_winner",
        actor=SYSTEM,
        reason="the operator cancelled the run",
    )
    park.release.set()
    loser_result = await asyncio.wait_for(loser, timeout=PARK_TIMEOUT_S)

    assert winner is not None
    assert loser_result is None, "the terminator that lost the race must append nothing"
    assert _kinds(state, run.id).count("run.cancelled") == 1
    assert state.store.get_run(run.id).state is RunState.CANCELLED


@pytest.mark.asyncio
async def test_a_cancelled_run_is_not_also_recorded_as_failed(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit's realistic trigger, both entry points real.

    The runtime records the run FAILED (what ``_record_unhandled_run_error`` calls)
    while the operator cancels it through ``ControlService.cancel_run``. Both read a
    non-terminal run, both sweep. Before the fix the journal ended with two terminal
    run events describing two different endings, and the row agreed with whichever
    committed last.
    """

    from punty.control.run_termination import terminate_run

    state = graph_state
    run = await _running_run(state, "fail-vs-cancel")
    task = state.store.create_task(run.id, "in flight", "", 1)
    state.store.update_task_state(task.id, TaskState.RUNNING, expected={TaskState.QUEUED})

    park = Park("task.failed")
    park.install(state, monkeypatch)

    failing = asyncio.create_task(
        terminate_run(
            state.store,
            state.journal,
            run.id,
            RunState.FAILED,
            correlation_id="corr_unhandled",
            actor=SYSTEM,
            reason="the run raised an unhandled error",
        )
    )
    await park.wait()

    cancelled = await state.control.cancel_run(run.id)
    park.release.set()
    failing_result = await asyncio.wait_for(failing, timeout=PARK_TIMEOUT_S)

    assert cancelled.state is RunState.CANCELLED
    assert failing_result is None, (
        "losing the terminal transition is a no-op, not an error and not a second event"
    )
    kinds = _kinds(state, run.id)
    assert "run.failed" not in kinds
    assert kinds.count("run.cancelled") == 1
    # The row and the log agree on the single ending that was recorded.
    assert state.store.get_run(run.id).state is RunState.CANCELLED


# -- the participant sweep -------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_sweep_skips_a_task_that_reached_its_own_outcome_mid_sweep(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task that finishes between the list read and its write keeps its outcome.

    The sweep iterates a snapshot taken before the loop and awaits inside it, so a
    task that reaches its own terminal state mid-sweep is still carrying its stale
    ``running`` here: the cheap ``in TERMINAL_TASK_STATES`` skip does not fire. The
    compare-and-set at the write is what makes the docstring's "a specific outcome is
    never overwritten by this sweep" true.
    """

    from punty.control.run_termination import terminate_run

    state = graph_state
    run = await _running_run(state, "task-mid-sweep")
    first = state.store.create_task(run.id, "swept first", "", 1)
    second = state.store.create_task(run.id, "finishes mid-sweep", "", 2)
    for task_id in (first.id, second.id):
        state.store.update_task_state(task_id, TaskState.RUNNING, expected={TaskState.QUEUED})

    park = Park("task.cancelled")
    park.install(state, monkeypatch)

    sweeping = asyncio.create_task(
        terminate_run(
            state.store,
            state.journal,
            run.id,
            RunState.CANCELLED,
            correlation_id="corr_sweep",
            actor=SYSTEM,
            reason="operator cancelled the run",
        )
    )
    parked_on = await park.wait()
    # Whichever task the sweep has just written, the *other* one reports success
    # while the sweep is between participants.
    finishing = second.id if parked_on.task_id == first.id else first.id
    state.store.update_task_state(finishing, TaskState.COMPLETED, expected={TaskState.RUNNING})
    park.release.set()

    envelope = await asyncio.wait_for(sweeping, timeout=PARK_TIMEOUT_S)

    assert envelope is not None, "the sweep still terminates the run"
    assert state.store.get_task(finishing).state is TaskState.COMPLETED
    cancelled_task_ids = [e.task_id for e in _events(state, run.id, "task.cancelled")]
    assert finishing not in cancelled_task_ids, (
        "the sweep appended a task.cancelled for a task another writer had completed"
    )
    assert len(cancelled_task_ids) == 1


@pytest.mark.asyncio
async def test_the_sweep_appends_no_duplicate_event_for_a_task_another_writer_cancelled(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same race with the *same* outcome, which the transition table permits.

    ``cancelled -> cancelled`` is a legal idempotent rewrite, so an unguarded write
    here succeeds and appends a second ``task.cancelled`` for one task. Only the
    ``expected=NON_TERMINAL_TASK_STATES`` compare-and-set turns that into a skip.
    """

    from punty.control.run_termination import terminate_run

    state = graph_state
    run = await _running_run(state, "task-dup")
    first = state.store.create_task(run.id, "swept first", "", 1)
    second = state.store.create_task(run.id, "cancels itself", "", 2)
    for task_id in (first.id, second.id):
        state.store.update_task_state(task_id, TaskState.RUNNING, expected={TaskState.QUEUED})

    park = Park("task.cancelled")
    park.install(state, monkeypatch)

    sweeping = asyncio.create_task(
        terminate_run(
            state.store,
            state.journal,
            run.id,
            RunState.CANCELLED,
            correlation_id="corr_dup",
            actor=SYSTEM,
            reason="operator cancelled the run",
        )
    )
    parked_on = await park.wait()
    racing = second.id if parked_on.task_id == first.id else first.id
    state.store.update_task_state(racing, TaskState.CANCELLED, expected={TaskState.RUNNING})
    park.release.set()

    await asyncio.wait_for(sweeping, timeout=PARK_TIMEOUT_S)

    cancelled_task_ids = [e.task_id for e in _events(state, run.id, "task.cancelled")]
    assert cancelled_task_ids.count(racing) == 0
    assert len(cancelled_task_ids) == 1


@pytest.mark.asyncio
async def test_the_sweep_appends_no_duplicate_event_for_an_instance_another_writer_ended(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent half of the same defect, again with a same-state rewrite.

    ``AGENT_TRANSITIONS`` lets a finished instance be reopened to ``running``, so its
    terminal set is not absorbing; but ``cancelled -> cancelled`` is legal here for
    the same idempotence reason, and an unguarded sweep therefore appends a second
    ``agent.instance_cancelled`` for one instance.
    """

    from punty.control.run_termination import terminate_run

    state = graph_state
    run = await _running_run(state, "agent-dup")
    first = _instance(state, run.id, "root", ordinal=1)
    second = _instance(state, run.id, "child", ordinal=2)

    park = Park("agent.instance_cancelled")
    park.install(state, monkeypatch)

    sweeping = asyncio.create_task(
        terminate_run(
            state.store,
            state.journal,
            run.id,
            RunState.CANCELLED,
            correlation_id="corr_agent_dup",
            actor=SYSTEM,
            reason="operator cancelled the run",
        )
    )
    parked_on = await park.wait()
    racing = second.id if parked_on.agent_instance_id == first.id else first.id
    state.store.update_agent_state(racing, AgentState.CANCELLED, expected={AgentState.RUNNING})
    park.release.set()

    await asyncio.wait_for(sweeping, timeout=PARK_TIMEOUT_S)

    ended = [e.agent_instance_id for e in _events(state, run.id, "agent.instance_cancelled")]
    assert ended.count(racing) == 0
    assert len(ended) == 1
    assert state.store.get_agent_instance(racing).state is AgentState.CANCELLED


# -- the state write and its event are one commit ---------------------------------------
@pytest.mark.asyncio
async def test_a_refused_run_terminal_leaves_neither_state_nor_event(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stray-participant refusal rolls the terminal write back with it.

    The invariant check now runs *inside* the transaction that writes the terminal
    state, after the compare-and-set rather than before it. Raising therefore has to
    undo a write that already happened -- so this asserts the rollback, not just the
    exception: a run refused termination must be left exactly as it was, with no
    ``run.cancelled`` on the record and no version of it half-applied.
    """

    from punty.control.run_termination import terminate_run
    from punty.errors import Conflict

    state = graph_state
    run = await _running_run(state, "stray")
    _instance(state, run.id, "root", ordinal=1)

    # Parked on the *agent* half of the sweep, which is the last read before the
    # terminal write: an instance created now is invisible to the list already in
    # hand, which is exactly the participant the invariant check has to catch.
    park = Park("agent.instance_cancelled")
    park.install(state, monkeypatch)

    sweeping = asyncio.create_task(
        terminate_run(
            state.store,
            state.journal,
            run.id,
            RunState.CANCELLED,
            correlation_id="corr_stray",
            actor=SYSTEM,
            reason="operator cancelled the run",
        )
    )
    await park.wait()
    # A graph node spawned a child while the sweep was publishing.
    late = _instance(state, run.id, "late", ordinal=9)
    park.release.set()

    with pytest.raises(Conflict):
        await asyncio.wait_for(sweeping, timeout=PARK_TIMEOUT_S)

    assert state.store.get_run(run.id).state is RunState.RUNNING
    assert "run.cancelled" not in _kinds(state, run.id)
    assert state.store.get_agent_instance(late.id).state is AgentState.RUNNING


# -- cancel_run ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_run_returns_the_finished_run_instead_of_dragging_it_backwards(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that finishes inside cancel_run's await window is reported, not rewritten.

    ``cancel_run`` reads the run, dispatches ``RUN_ON_CANCEL``, asks the runtime to
    stop, and only then writes ``cancel_requested``. Cancellation is cooperative
    precisely because the runtime may already be on its last superstep, so the run
    can go terminal inside that window -- after the guard read has passed.

    The write is now conditional on the run still being cancellable, and losing that
    race takes the *same* exit the guard at the top of the function already takes:
    return the run as it stands. Before this change the write raised out of the
    operator's request; before the store's transition table it silently rewrote a
    ``completed`` run to ``cancel_requested`` and then to ``cancelled``.
    """

    state = graph_state
    run = await _running_run(state, "finished-first")

    real_request_cancellation = state.runtime.request_cancellation

    def racing_request_cancellation(run_id: str, reason: str = "operator") -> None:
        real_request_cancellation(run_id, reason)
        # The runtime was already on its last superstep and completed the run.
        state.store.update_run_state(run_id, RunState.COMPLETED, expected={RunState.RUNNING})

    monkeypatch.setattr(state.runtime, "request_cancellation", racing_request_cancellation)

    result = await state.control.cancel_run(run.id)

    assert result.state is RunState.COMPLETED
    assert state.store.get_run(run.id).state is RunState.COMPLETED
    kinds = _kinds(state, run.id)
    assert "run.cancel_requested" not in kinds
    assert "run.cancelled" not in kinds


@pytest.mark.asyncio
async def test_cancel_run_still_cancels_a_live_run(graph_state: Any) -> None:
    """The unraced path is unchanged: intent recorded, participants resolved, run ended.

    Without this, the test above is satisfied by a ``cancel_run`` that never cancels
    anything.
    """

    state = graph_state
    run = await _running_run(state, "live-cancel")
    instance = _instance(state, run.id, "root", ordinal=1)
    task = state.store.create_task(run.id, "left over", "queued work", 1)

    result = await state.control.cancel_run(run.id)

    assert result.state is RunState.CANCELLED
    assert state.store.get_task(task.id).state is TaskState.CANCELLED
    assert state.store.get_agent_instance(instance.id).state is AgentState.CANCELLED
    kinds = _kinds(state, run.id)
    assert kinds.count("run.cancel_requested") == 1
    assert kinds.count("run.cancelled") == 1
    assert kinds.index("task.cancelled") < kinds.index("agent.instance_cancelled")
    assert kinds.index("agent.instance_cancelled") < kinds.index("run.cancelled")
