"""The one path by which a run becomes terminal.

A run is not a lone row: it owns tasks and agent instances whose states the API
projects back to the operator. Terminating the run without resolving them leaves
``GET /runs/{id}/agents`` reporting agents as ``running`` on a run that ended hours
ago, and leaves the journal with no record of what became of the work in flight.

Three separate call sites used to write the terminal run state directly, and each
had to remember to unwind first. Two of them forgot. This module removes the choice:
:func:`terminate_run` unwinds participants, verifies that none is left non-terminal,
*then* writes the run state and appends the ``run.<terminal>`` event -- so the journal
always reads ``...participant terminals... -> run.<terminal>``, never the reverse.

The invariant this enforces is:

    no run may be in a terminal state while any of its tasks or agent instances is not

``tests/test_run_termination_invariant.py`` re-checks it structurally by refusing any
terminal ``update_run_state`` call outside this module, so a future call site cannot
reintroduce the defect by writing the state itself.

Idempotence used to be a claim rather than a property
-----------------------------------------------------

The docstring below said termination was idempotent; it was not. The "already
terminal?" guard is a *read* (:func:`terminate_run` line 1 of its body), and the
write that acts on it happens several ``await`` points later, after the whole
participant sweep. Two terminators -- the runtime recording ``run.failed`` and an
operator calling ``cancel_run`` -- both passed the guard, both swept, and both
committed, leaving the journal (the specification's sole source of truth) holding
``run.failed`` *and* ``run.cancelled`` for one run, plus ``task.failed`` and
``task.cancelled`` for one task. The persisted row showed whichever landed last, so
the row and the log disagreed about what had happened.

Every decision here is now a compare-and-set taken inside the same transaction as
the write it authorises, and every state write shares that transaction with the
event that records it:

* each participant is driven terminal by ``try_update_*_state(..., expected=<the
  non-terminal set>)``, so a participant that reached its *own* outcome mid-sweep is
  skipped -- state and event both -- rather than overwritten;
* the run's terminal write is ``try_update_run_state(..., expected=
  NON_TERMINAL_RUN_STATES)``, and the ``run.<terminal>`` event is appended in that
  same unit of work, so a terminator that loses the race appends nothing at all.

The public contract is unchanged: ``None`` still means "already terminal, nothing
appended". It is simply true under a race now, not only before one.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from punty.control.lifecycle_states import (
    NON_TERMINAL_AGENT_STATES,
    NON_TERMINAL_RUN_STATES,
    NON_TERMINAL_TASK_STATES,
    TERMINAL_AGENT_STATES,
    TERMINAL_TASK_STATES,
)
from punty.domain import (
    TERMINAL_RUN_STATES,
    AgentInstanceView,
    AgentState,
    RunState,
    RunView,
    TaskState,
    TaskView,
)
from punty.errors import Conflict
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.store.base import SqlStore
from punty.store.executor import offload, offload_in_transaction

logger = logging.getLogger(__name__)

__all__ = [
    "TERMINAL_AGENT_STATES",
    "TERMINAL_TASK_STATES",
    "leaked_runs",
    "non_terminal_participants",
    "resolve_run_participants",
    "terminate_run",
]

#: A task that never started cannot be said to have failed. Under a failed run,
#: work that was in flight is recorded as failed and work that was still waiting is
#: recorded as cancelled, because that is what actually happened to each.
_STARTED_TASK_STATES: frozenset[TaskState] = frozenset({TaskState.RUNNING, TaskState.ASSIGNED})

#: Terminal run state -> the agent-instance outcome its participants inherit.
_AGENT_OUTCOME: dict[RunState, AgentState] = {
    RunState.COMPLETED: AgentState.COMPLETED,
    RunState.FAILED: AgentState.FAILED,
    RunState.CANCELLED: AgentState.CANCELLED,
}


def _task_outcome(run_state: RunState, task_state: TaskState) -> TaskState:
    if run_state is RunState.CANCELLED:
        return TaskState.CANCELLED
    if run_state is RunState.FAILED:
        return TaskState.FAILED if task_state in _STARTED_TASK_STATES else TaskState.CANCELLED
    # A completed run may still own tasks nobody picked up. They were not done, so
    # they are closed as cancelled rather than silently marked completed.
    return TaskState.CANCELLED


def non_terminal_participants(
    store: SqlStore, run_id: str
) -> tuple[list[TaskView], list[AgentInstanceView]]:
    """Tasks and agent instances of ``run_id`` that have no outcome on record."""

    tasks = [t for t in store.list_tasks(run_id) if t.state not in TERMINAL_TASK_STATES]
    agents = [a for a in store.list_agent_instances(run_id) if a.state not in TERMINAL_AGENT_STATES]
    return tasks, agents


def _commit_task_outcome(
    store: SqlStore,
    journal: EventJournal,
    task: TaskView,
    outcome: TaskState,
    append: EventAppend,
) -> EventEnvelope | None:
    """Record one task's swept outcome, or nothing at all.

    Synchronous and offloaded whole: ``SqlStore`` keeps its transaction in a
    ``threading.local``, so offloading the two calls separately would give each its
    own transaction and the state could commit without its event.

    ``None`` means the task reached its own outcome between the sweep's list read
    and this write. That writer has already recorded it, so this one must skip the
    journal append too -- appending ``task.cancelled`` after another writer's
    ``task.completed`` is exactly the contradictory pair the compare-and-set exists
    to prevent.
    """

    with store.unit_of_work():
        updated = store.try_update_task_state(
            task.id,
            outcome,
            task.assignee_agent_instance_id,
            expected=NON_TERMINAL_TASK_STATES,
        )
        if updated is None:
            return None
        return journal.append_sync(append)


def _commit_agent_outcome(
    store: SqlStore,
    journal: EventJournal,
    instance: AgentInstanceView,
    outcome: AgentState,
    append: EventAppend,
) -> EventEnvelope | None:
    """Record one agent instance's swept outcome, or nothing at all.

    See :func:`_commit_task_outcome`; the reasoning is identical.
    """

    with store.unit_of_work():
        updated = store.try_update_agent_state(
            instance.id,
            outcome,
            expected=NON_TERMINAL_AGENT_STATES,
        )
        if updated is None:
            return None
        return journal.append_sync(append)


async def resolve_run_participants(
    store: SqlStore,
    journal: EventJournal,
    run: RunView,
    run_state: RunState,
    *,
    correlation_id: str,
    actor: Actor,
    reason: str,
    turn_id: str | None = None,
    causation_id: str | None = None,
) -> tuple[list[str], list[str]]:
    """Drive every non-terminal task, then every non-terminal agent instance, terminal.

    Tasks are resolved before agent instances so an instance is never recorded as
    finished while a task still claims it is working on something. Already-terminal
    participants are left exactly as they are -- a specific outcome is never
    overwritten by this sweep.

    "Already terminal" is decided *at the write*, not at the list read: the list is a
    snapshot taken before the loop, and each iteration awaits, so a participant that
    finishes mid-sweep still carries its stale state here. The compare-and-set inside
    :func:`_commit_task_outcome` is what makes the guarantee above true rather than
    merely intended; the cheap ``in TERMINAL_*_STATES`` check is kept only to skip
    the obviously-settled majority without a write.

    Returns the ids it changed, so callers and the reconciliation can report them.
    """

    changed_tasks: list[str] = []
    changed_agents: list[str] = []

    for task in await offload(store.list_tasks, run.id):
        if task.state in TERMINAL_TASK_STATES:
            continue
        outcome = _task_outcome(run_state, task.state)
        envelope = await offload_in_transaction(
            store,
            _commit_task_outcome,
            store,
            journal,
            task,
            outcome,
            EventAppend(
                event_kind=f"task.{outcome.value}",
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=turn_id,
                task_id=task.id,
                agent_instance_id=task.assignee_agent_instance_id,
                aggregate=AggregateRef(type="task", id=task.id),
                actor=actor,
                payload={"reason": reason, "previous_state": task.state.value},
                correlation_id=correlation_id,
                causation_id=causation_id,
            ),
        )
        if envelope is None:
            continue
        # Published after the commit, which is the ordering ``journal.append`` gets
        # for free outside a transaction and has to be given explicitly inside one.
        await journal.hub.publish(envelope)
        changed_tasks.append(task.id)

    agent_outcome = _AGENT_OUTCOME[run_state]
    for instance in await offload(store.list_agent_instances, run.id):
        if instance.state in TERMINAL_AGENT_STATES:
            continue
        envelope = await offload_in_transaction(
            store,
            _commit_agent_outcome,
            store,
            journal,
            instance,
            agent_outcome,
            EventAppend(
                event_kind=f"agent.instance_{agent_outcome.value}",
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=turn_id,
                agent_instance_id=instance.id,
                aggregate=AggregateRef(type="agent_instance", id=instance.id),
                actor=actor,
                payload={
                    "name": instance.name,
                    "reason": reason,
                    "previous_state": instance.state.value,
                },
                correlation_id=correlation_id,
                causation_id=causation_id,
            ),
        )
        if envelope is None:
            continue
        await journal.hub.publish(envelope)
        changed_agents.append(instance.id)

    return changed_tasks, changed_agents


def _commit_run_terminal(
    store: SqlStore,
    journal: EventJournal,
    run_id: str,
    run_state: RunState,
    append: EventAppend,
) -> EventEnvelope | None:
    """Win the run's terminal transition and record it, or do neither.

    One transaction, three steps, in this order:

    1. compare-and-set the run into ``run_state``, refused unless the run is still
       non-terminal. This is the decision: exactly one concurrent terminator can
       take it, and the loser (``None``) appends nothing;
    2. re-check the invariant this module exists for -- no terminal run may own a
       non-terminal participant. The sweep ran before this transaction, so a node
       that created an instance while the sweep was awaiting is caught here, and
       raising rolls the step-1 write back with it;
    3. append ``run.<terminal>``, which joins this transaction, so the state and
       the event that reports it cannot land separately.
    """

    with store.unit_of_work():
        if store.try_update_run_state(run_id, run_state, expected=NON_TERMINAL_RUN_STATES) is None:
            return None
        stray_tasks, stray_agents = non_terminal_participants(store, run_id)
        if stray_tasks or stray_agents:
            raise Conflict(
                f"run {run_id} cannot become {run_state.value} while "
                f"{len(stray_tasks)} task(s) and {len(stray_agents)} agent instance(s) "
                "are still non-terminal: "
                + ", ".join([t.id for t in stray_tasks] + [a.id for a in stray_agents])
            )
        return journal.append_sync(append)


async def terminate_run(
    store: SqlStore,
    journal: EventJournal,
    run_id: str,
    run_state: RunState,
    *,
    correlation_id: str,
    actor: Actor,
    reason: str,
    payload: dict[str, object] | None = None,
    causation_id: str | None = None,
    turn_id: str | None = None,
    participant_actor: Actor | None = None,
    participant_causation_id: str | None = None,
) -> EventEnvelope | None:
    """Take ``run_id`` to ``run_state``, resolving its participants first.

    Returns the appended ``run.<terminal>`` envelope, or ``None`` when another
    terminator got there first -- termination is idempotent, so a runtime and the
    control plane racing to end the same run produce one set of events, not two.
    "First" is decided by the compare-and-set in :func:`_commit_run_terminal`, not by
    the cheap guard read below, which only spares the obvious case the work of a
    sweep.

    ``participant_actor`` defaults to ``actor``; the cancel path uses it to attribute
    the sweep to the control plane while the run event carries its own actor.
    """

    if run_state not in TERMINAL_RUN_STATES:
        raise ValueError(f"{run_state.value} is not a terminal run state")

    run = await offload(store.get_run, run_id)
    if run.state in TERMINAL_RUN_STATES:
        return None

    changed_tasks, changed_agents = await resolve_run_participants(
        store,
        journal,
        run,
        run_state,
        correlation_id=correlation_id,
        actor=participant_actor or actor,
        reason=reason,
        turn_id=turn_id,
        causation_id=participant_causation_id,
    )

    envelope = await offload_in_transaction(
        store,
        _commit_run_terminal,
        store,
        journal,
        run_id,
        run_state,
        EventAppend(
            event_kind=f"run.{run_state.value}",
            workspace_id=run.workspace_id,
            run_id=run.id,
            turn_id=turn_id,
            aggregate=AggregateRef(type="run", id=run.id),
            actor=actor,
            payload=dict(payload or {}),
            correlation_id=correlation_id,
            causation_id=causation_id,
        ),
    )
    if envelope is None:
        # Another terminator won between this one's guard read and its write. It has
        # already recorded an outcome and swept the participants; a second terminal
        # event for the same run would make the journal describe two endings.
        return None
    await journal.hub.publish(envelope)
    if changed_tasks or changed_agents:
        logger.debug(
            "run %s -> %s resolved %d task(s) and %d agent instance(s)",
            run_id,
            run_state.value,
            len(changed_tasks),
            len(changed_agents),
        )
    return envelope


def leaked_runs(store: SqlStore, workspace_ids: Sequence[str] | None = None) -> list[RunView]:
    """Terminal runs that still own a non-terminal task or agent instance."""

    ids = (
        list(workspace_ids)
        if workspace_ids is not None
        else [w.id for w in store.list_workspaces()]
    )
    leaked: list[RunView] = []
    for workspace_id in ids:
        for run in store.list_runs(workspace_id):
            if run.state not in TERMINAL_RUN_STATES:
                continue
            tasks, agents = non_terminal_participants(store, run.id)
            if tasks or agents:
                leaked.append(run)
    return leaked
