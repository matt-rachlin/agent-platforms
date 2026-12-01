"""The store refuses illegal run/task/agent transitions, on both adapters.

Before this suite existed the following was executed against ``LocalStore`` and
every line was accepted::

    completed -> cancel_requested   ACCEPTED
    completed -> running            ACCEPTED
    completed -> cancelled          ACCEPTED
    completed -> failed             ACCEPTED
    completed -> created            ACCEPTED
    task completed -> running       ACCEPTED

Two things are under test here, and they are different:

* the **transition table**, which refuses an edge that is illegal no matter who
  else is writing -- above all any rewrite of a terminal outcome;
* the **compare-and-set**, which refuses a *legal* edge written by a caller whose
  read is stale, so a lost race is reported rather than silently clobbering the
  winner.

Every store-level test runs against SQLite and against PostgreSQL (the latter
skips when no server is reachable). That matters more than usual here: SQLite
serialises every store call behind one process-wide ``RLock`` and cannot show a
concurrent interleaving at all, so a guard proven only there is not proven.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from punty.control.lifecycle_states import (
    NON_TERMINAL_RUN_STATES,
    RESUMABLE_RUN_STATES,
)
from punty.domain import (
    TERMINAL_RUN_STATES,
    AgentState,
    RunCreate,
    RunState,
    TaskState,
    WorkspaceCreate,
)
from punty.errors import Conflict
from punty.store.base import SqlStore, forget_unguarded_state_writes
from tests.store_helpers import seed_run

TERMINAL_TASK_STATES = (TaskState.COMPLETED, TaskState.CANCELLED)
TERMINAL_AGENT_STATES = (
    AgentState.COMPLETED,
    AgentState.FAILED,
    AgentState.CANCELLED,
    AgentState.EXPIRED,
)


def _agent(store: SqlStore, run_id: str) -> Any:
    definition = store.upsert_agent_definition(
        {
            "name": "worker",
            "title": "Worker",
            "description": "does the work",
            "source": "builtin",
            "version": "1.0.0",
        },
        "sha256:worker",
    )
    return store.create_agent_instance(
        run_id, definition["id"], "worker", "Worker", "logical/general", []
    )


# -- the transition table ---------------------------------------------------------
@pytest.mark.parametrize("terminal", sorted(TERMINAL_RUN_STATES))
def test_a_terminal_run_state_is_absorbing(any_store: SqlStore, terminal: RunState) -> None:
    store = any_store
    _, run_id = seed_run(store)
    store.update_run_state(run_id, terminal)

    for target in RunState:
        if target is terminal:
            continue
        with pytest.raises(Conflict):
            store.update_run_state(run_id, target)
        assert store.get_run(run_id).state is terminal


@pytest.mark.parametrize("terminal", TERMINAL_TASK_STATES)
def test_a_terminal_task_state_is_absorbing(any_store: SqlStore, terminal: TaskState) -> None:
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(run_id, "decided", "has an outcome", 1)
    store.update_task_state(task.id, terminal)

    for target in TaskState:
        if target is terminal:
            continue
        with pytest.raises(Conflict):
            store.update_task_state(task.id, target)
        assert store.get_task(task.id).state is terminal


@pytest.mark.parametrize("terminal", TERMINAL_AGENT_STATES)
def test_a_finished_agent_outcome_cannot_be_rewritten_as_another(
    any_store: SqlStore, terminal: AgentState
) -> None:
    """A finished instance keeps its outcome — but may be reopened for a new turn.

    This test previously asserted that agent terminal states are absorbing
    outright, and that was wrong: ``_reopen_terminal_agent`` (graph_runtime.py:481),
    called from ``_process_message`` on every turn, moves a finished instance back
    to ``running`` when the operator addresses another message to it. Under the
    absorbing table that ordinary second message raised Conflict out of the store.

    Narrowed rather than deleted, because the property worth having survives: an
    outcome on record can never be rewritten as a *different* outcome. Only the
    route back to ``running`` is open, and ``expired`` keeps no route at all.
    See tests/test_agent_reopen_transition.py.
    """

    store = any_store
    _, run_id = seed_run(store)
    instance = _agent(store, run_id)
    store.update_agent_state(instance.id, terminal)

    reopenable = terminal is not AgentState.EXPIRED
    for target in AgentState:
        if target is terminal:
            continue
        if target is AgentState.RUNNING and reopenable:
            assert store.update_agent_state(instance.id, target).state is AgentState.RUNNING
            store.update_agent_state(instance.id, terminal)
            continue
        with pytest.raises(Conflict):
            store.update_agent_state(instance.id, target)
        assert store.get_agent_instance(instance.id).state is terminal


def test_a_failed_task_may_still_be_retried(any_store: SqlStore) -> None:
    """The task machine deliberately differs from the run machine on ``failed``."""
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(run_id, "flaky", "worth another go", 1)
    store.update_task_state(task.id, TaskState.FAILED)

    assert store.update_task_state(task.id, TaskState.QUEUED).state is TaskState.QUEUED


def test_a_cancel_requested_run_is_not_restarted(any_store: SqlStore) -> None:
    store = any_store
    _, run_id = seed_run(store)
    store.update_run_state(run_id, RunState.RUNNING)
    store.update_run_state(run_id, RunState.CANCEL_REQUESTED)

    with pytest.raises(Conflict):
        store.update_run_state(run_id, RunState.RUNNING)
    assert store.get_run(run_id).state is RunState.CANCEL_REQUESTED
    # It may still finish under its own power: cancellation is cooperative.
    assert store.update_run_state(run_id, RunState.CANCELLED).state is RunState.CANCELLED


def test_a_same_state_rewrite_stays_idempotent(any_store: SqlStore) -> None:
    """At-least-once delivery replays terminal events; that must not raise."""
    store = any_store
    _, run_id = seed_run(store)
    store.update_run_state(run_id, RunState.COMPLETED)

    assert store.update_run_state(run_id, RunState.COMPLETED).state is RunState.COMPLETED


def test_update_task_refuses_to_reopen_a_decided_task(any_store: SqlStore) -> None:
    """The operator edit path writes state through the same guard."""
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(run_id, "decided", "has an outcome", 1)
    store.update_task_state(task.id, TaskState.COMPLETED)

    with pytest.raises(Conflict):
        store.update_task(
            task.id,
            title="reopened",
            description="not allowed",
            state=TaskState.RUNNING,
            assignee_agent_instance_id=None,
        )
    task_now = store.get_task(task.id)
    assert task_now.state is TaskState.COMPLETED
    assert task_now.title == "decided"


# -- compare-and-set --------------------------------------------------------------
def test_expected_state_refuses_the_writer_whose_read_went_stale(any_store: SqlStore) -> None:
    """Both edges here are *legal*; only the compare-and-set can catch this."""
    store = any_store
    _, run_id = seed_run(store)
    store.update_run_state(run_id, RunState.RUNNING)
    observed = store.get_run(run_id).state

    store.update_run_state(run_id, RunState.INTERRUPTED, expected=RunState.RUNNING)

    with pytest.raises(Conflict, match="lost the race"):
        store.update_run_state(run_id, RunState.COMPLETED, expected=observed)
    assert store.get_run(run_id).state is RunState.INTERRUPTED
    # Without the guard the same write is accepted, which is the defect.
    assert store.update_run_state(run_id, RunState.COMPLETED).state is RunState.COMPLETED


def test_expected_state_accepts_the_writer_that_still_holds_the_state(
    any_store: SqlStore,
) -> None:
    store = any_store
    _, run_id = seed_run(store)
    store.update_run_state(run_id, RunState.RUNNING)

    updated = store.update_run_state(run_id, RunState.COMPLETED, expected=NON_TERMINAL_RUN_STATES)

    assert updated.state is RunState.COMPLETED


def test_try_update_reports_a_lost_race_as_none(any_store: SqlStore) -> None:
    store = any_store
    _, run_id = seed_run(store)
    store.update_run_state(run_id, RunState.RUNNING)

    assert store.try_update_run_state(run_id, RunState.INTERRUPTED, expected=RunState.RUNNING)
    assert store.try_update_run_state(run_id, RunState.COMPLETED, expected=RunState.RUNNING) is None
    assert store.get_run(run_id).state is RunState.INTERRUPTED
    assert (
        store.try_update_run_state(run_id, RunState.RUNNING, expected=RESUMABLE_RUN_STATES)
        is not None
    )


def test_try_update_task_and_agent_report_a_lost_race_as_none(any_store: SqlStore) -> None:
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(run_id, "swept", "", 1)
    instance = _agent(store, run_id)
    store.update_task_state(task.id, TaskState.COMPLETED)
    store.update_agent_state(instance.id, AgentState.COMPLETED)

    # This is exactly the run-termination sweep's shape: resolve whatever is not
    # already resolved, and leave a specific outcome alone.
    assert (
        store.try_update_task_state(
            task.id, TaskState.CANCELLED, expected=(TaskState.QUEUED, TaskState.RUNNING)
        )
        is None
    )
    assert (
        store.try_update_agent_state(
            instance.id, AgentState.CANCELLED, expected=(AgentState.CREATED, AgentState.RUNNING)
        )
        is None
    )
    assert store.get_task(task.id).state is TaskState.COMPLETED
    assert store.get_agent_instance(instance.id).state is AgentState.COMPLETED


def test_two_threads_racing_the_same_run_produce_one_winner(any_store: SqlStore) -> None:
    """The compare-and-set holds under genuine concurrency, not just simulation.

    Under PostgreSQL this exercises ``SELECT ... FOR UPDATE``; under SQLite the
    process lock plus ``BEGIN IMMEDIATE`` serialise the two transactions. Either
    way the loser must observe that the state moved.
    """
    store = any_store
    _, run_id = seed_run(store)
    before = store.update_run_state(run_id, RunState.RUNNING).version

    # Both threads ask for the *same* legal edge, so only the compare-and-set can
    # separate them: without it the loser's write is a same-state no-op that
    # reports success, and the row is written twice.
    def interrupt(_: int) -> str:
        try:
            store.update_run_state(run_id, RunState.INTERRUPTED, expected=RunState.RUNNING)
            return "won"
        except Conflict:
            return "lost"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(interrupt, [0, 1]))

    after = store.get_run(run_id)
    assert outcomes == ["lost", "won"]
    assert after.state is RunState.INTERRUPTED
    assert after.version == before + 1


def test_a_task_assignee_can_be_cleared(any_store: SqlStore) -> None:
    """``COALESCE`` could not express "unassign"; the raw-SQL call sites needed it."""
    store = any_store
    _, run_id = seed_run(store)
    instance = _agent(store, run_id)
    task = store.create_task(run_id, "assigned", "", 1)
    store.update_task_state(task.id, TaskState.ASSIGNED, instance.id)
    assert store.get_task(task.id).assignee_agent_instance_id == instance.id

    cleared = store.update_task_state(
        task.id, TaskState.QUEUED, expected=TaskState.ASSIGNED, clear_assignee=True
    )

    assert cleared.assignee_agent_instance_id is None
    assert cleared.state is TaskState.QUEUED


def test_a_malformed_expected_argument_is_refused_rather_than_silently_wrong(
    sqlite_store: SqlStore,
) -> None:
    """A state enum is a ``str``, so a bare string would iterate into characters."""
    store = sqlite_store
    _, run_id = seed_run(store)

    with pytest.raises(TypeError):
        store.update_run_state(run_id, RunState.RUNNING, expected="running")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.update_run_state(run_id, RunState.RUNNING, expected=[])
    assert store.get_run(run_id).state is RunState.CREATED


def test_an_unguarded_write_names_its_call_site_once(
    sqlite_store: SqlStore, caplog: pytest.LogCaptureFixture
) -> None:
    """The remaining unguarded call sites are reported, not silently equivalent."""
    store = sqlite_store
    _, run_id = seed_run(store)
    forget_unguarded_state_writes()

    with caplog.at_level(logging.WARNING, logger="punty.store.base"):
        for target in (RunState.RUNNING, RunState.INTERRUPTED):
            store.update_run_state(run_id, target)  # one source line, reached twice
        store.update_run_state(run_id, RunState.RUNNING, expected=RESUMABLE_RUN_STATES)

    unguarded = [r for r in caplog.records if "unguarded run state write" in r.getMessage()]
    # Two unguarded writes from one source line, one guarded write: one report.
    assert len(unguarded) == 1
    message = unguarded[0].getMessage()
    assert "expected=" in message
    assert f"{__file__}:" in message


# -- production call paths --------------------------------------------------------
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


@pytest.mark.asyncio
async def test_cancel_run_cannot_rewrite_a_run_that_finished_while_it_was_awaiting(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ControlPlaneService.cancel_run`` reads, awaits, then writes unconditionally.

    Cancellation is cooperative: the control plane records the operator's intent
    and asks the runtime to stop. The runtime may already have finished by then --
    that is the whole reason the request is cooperative -- and the run then goes
    terminal inside ``cancel_run``'s own await window, after its terminal-state
    check has passed. The write that followed was unconditional, so a ``completed``
    run became ``cancel_requested``: an outcome the journal never recorded.

    The store refuses that write, so the decided outcome survives. ``cancel_run``
    now also *handles* the refusal rather than letting it escape to the operator:
    the write is ``try_update_run_state(..., expected=CANCELLABLE_RUN_STATES)`` and
    losing takes the same exit as the guard at the top of the function -- return the
    run as it stands. An operator cancelling a run that has just finished has asked
    for something no longer possible, not made an erroneous request, and the function
    already answers that case with the run rather than a 409.
    """

    state = graph_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="race-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title="finished first"))
    state.store.update_run_state(run.id, RunState.RUNNING)

    real_request_cancellation = state.runtime.request_cancellation

    def racing_request_cancellation(run_id: str, reason: str = "operator") -> None:
        real_request_cancellation(run_id, reason)
        # The runtime was already on its last superstep and completes the run.
        state.store.update_run_state(run_id, RunState.COMPLETED)

    monkeypatch.setattr(state.runtime, "request_cancellation", racing_request_cancellation)

    result = await state.control.cancel_run(run.id)

    assert result.state is RunState.COMPLETED
    assert state.store.get_run(run.id).state is RunState.COMPLETED
    kinds = [event.event_kind for event in state.journal.list(run.id, limit=10_000)]
    assert "run.cancel_requested" not in kinds
    assert "run.cancelled" not in kinds


@pytest.mark.asyncio
async def test_the_termination_sweep_cannot_overwrite_a_task_that_finished_mid_sweep(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``resolve_run_participants`` reads the task list once, then writes per task.

    Each write is followed by an ``await``. A task that reaches its own outcome
    during one of those awaits is still carrying its *stale* state in the list the
    sweep is iterating, so the sweep's ``if task.state in TERMINAL_TASK_STATES:
    continue`` does not skip it and its unconditional write replaced a real
    ``completed`` with a swept ``cancelled``.

    The store refuses that write; the sweep now *skips* the task instead of provoking
    the refusal, which is what ``try_update_task_state(..., expected=...)`` is for.
    The suspension point moved with the fix: the sweep's per-participant write and
    its event are one offloaded transaction (``journal.append_sync`` inside
    ``unit_of_work``), and the loop-side ``await`` that follows it is the publish. The
    interleaving is driven there for that reason, and the assertions are stronger than
    they were -- no event may be appended for the task the sweep skipped.

    ``tests/test_run_termination_idempotence.py`` covers the rest of this family,
    including the same-outcome race that the transition table permits.
    """

    from punty.control.run_termination import terminate_run
    from punty.events.models import Actor

    workspace = await state.control.create_workspace(WorkspaceCreate(name="sweep-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title="swept"))
    state.store.update_run_state(run.id, RunState.RUNNING)
    first = state.store.create_task(run.id, "in flight", "", 1)
    second = state.store.create_task(run.id, "about to finish", "", 2)
    state.store.update_task_state(first.id, TaskState.RUNNING)
    state.store.update_task_state(second.id, TaskState.RUNNING)

    real_publish = state.journal.hub.publish
    landed = False

    async def racing_publish(event: Any) -> None:
        nonlocal landed
        await real_publish(event)
        if not landed and event.event_kind == "task.cancelled":
            landed = True
            # The second task's agent reported success while the sweep was
            # publishing the first task's event.
            state.store.update_task_state(second.id, TaskState.COMPLETED)

    monkeypatch.setattr(state.journal.hub, "publish", racing_publish)

    await terminate_run(
        state.store,
        state.journal,
        run.id,
        RunState.CANCELLED,
        correlation_id="corr_sweep",
        actor=Actor(type="operator", id="user_local"),
        reason="operator cancelled the run",
    )

    assert landed
    assert state.store.get_task(second.id).state is TaskState.COMPLETED
    cancelled = [
        event.task_id
        for event in state.journal.list(run.id, limit=10_000)
        if event.event_kind == "task.cancelled"
    ]
    assert cancelled == [first.id]
