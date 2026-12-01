"""The run and agent-instance state machines, and the shared transition validator.

``control/task_state.py`` already made the argument for tasks: enum membership is
not a state machine. Runs and agent instances had no table at all, so the store
accepted every illegal transition. Executed against ``LocalStore`` before this
module existed:

    completed -> cancel_requested   ACCEPTED
    completed -> running            ACCEPTED
    completed -> cancelled          ACCEPTED
    completed -> failed             ACCEPTED
    completed -> created            ACCEPTED

Every one of those rewrites a decided outcome. The projected run list and the
``run.*`` event stream would then describe a history that never happened -- the
same corruption the task table exists to prevent -- and the journal, which is
append-only, would keep the *original* ``run.completed`` next to the later
``run.cancelled``, so no reader could tell which one was true.

The tables live here rather than at the call sites because the call sites are the
problem: roughly thirty of them write a lifecycle state and two consulted a
transition table. :class:`punty.store.base.SqlStore` validates against these
tables inside the same transaction as the UPDATE, so a write that never learned
about this module is still refused.

Terminal states are *absorbing*: their successor set is empty, and the only write
they accept is a no-op rewrite of the same state (so an at-least-once delivery
that replays ``run.completed`` stays idempotent instead of raising).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum

from punty.domain import TERMINAL_RUN_STATES, AgentState, RunState, TaskState
from punty.errors import Conflict

#: Legal successors for each run state. Staying in the same state is always legal
#: and is not listed.
#:
#: ``created -> running`` is the ``run.started`` edge (08_API_EVENT_CONTRACTS
#: section 5); ``interrupted -> running`` is ``run.resumed``. ``interrupted`` is a
#: resumable pause, so it is the only non-terminal state a run may re-enter
#: ``running`` from. ``cancel_requested`` is in-flight -- cancellation is
#: cooperative, so the run may still finish under its own power (``completed`` /
#: ``failed``) or park at a checkpoint before the sweep lands -- but it may not go
#: back to ``running``: honouring an operator's cancellation means not restarting.
#:
#: ``completed``, ``failed`` and ``cancelled`` are exactly
#: :data:`punty.domain.TERMINAL_RUN_STATES`, "states after which no further
#: canonical lifecycle event may be appended", and are absorbing here. Unlike a
#: task, a failed run is not retried in place -- ``run.forked`` creates a new run
#: -- so ``failed`` has no successors either.
RUN_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.CREATED: frozenset(
        {
            RunState.RUNNING,
            RunState.INTERRUPTED,
            RunState.CANCEL_REQUESTED,
            # A run may be resolved before it ever starts: a workspace that lost
            # trust, a budget refused at admission, an operator who cancelled it
            # immediately.
            RunState.COMPLETED,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.RUNNING: frozenset(
        {
            RunState.INTERRUPTED,
            RunState.CANCEL_REQUESTED,
            RunState.COMPLETED,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.INTERRUPTED: frozenset(
        {
            RunState.RUNNING,
            RunState.CANCEL_REQUESTED,
            RunState.COMPLETED,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.CANCEL_REQUESTED: frozenset(
        {
            RunState.INTERRUPTED,
            RunState.COMPLETED,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.COMPLETED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.CANCELLED: frozenset(),
}

#: Agent-instance lifecycle. ``waiting`` is the interrupt/approval pause and is the
#: only state other than ``created`` that may (re-)enter ``running``.
#:
#: All four of ``completed``, ``failed``, ``cancelled`` and ``expired`` are
#: terminal. ``expired`` is terminal even though no current code path produces it:
#: an expired instance is finished, and sweeping it to ``cancelled`` would replace
#: a specific outcome with a vaguer one. A failed instance is not restarted -- the
#: factory creates a *new* instance with lineage -- so ``failed`` is absorbing here
#: even though ``failed`` is retryable for a task.
AGENT_TRANSITIONS: dict[AgentState, frozenset[AgentState]] = {
    AgentState.CREATED: frozenset(
        {
            AgentState.RUNNING,
            AgentState.WAITING,
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.EXPIRED,
        }
    ),
    AgentState.RUNNING: frozenset(
        {
            AgentState.WAITING,
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.EXPIRED,
        }
    ),
    AgentState.WAITING: frozenset(
        {
            AgentState.RUNNING,
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.EXPIRED,
        }
    ),
    # An agent instance is not a run: a finished instance can be addressed again.
    # ``LangGraphRuntime._reopen_terminal_agent`` (graph_runtime.py:481), reached
    # from ``_process_message``, moves a finished instance back to ``running`` when
    # a further operator turn is addressed to it — the alternative being an instance
    # the transcript calls done that keeps answering. That is a real product flow,
    # so the table permits it rather than raising Conflict on a normal message.
    #
    # It is deliberately the only way out of these three: reopening is a return to
    # ``running``, never a jump straight to another outcome, so a finished instance
    # can still never have its recorded outcome overwritten in place.
    AgentState.COMPLETED: frozenset({AgentState.RUNNING}),
    AgentState.FAILED: frozenset({AgentState.RUNNING}),
    AgentState.CANCELLED: frozenset({AgentState.RUNNING}),
    # ``expired`` stays absorbing. Nothing reopens it: the lease is gone, and
    # ``_reopen_terminal_agent`` does not list it among the states it revives.
    AgentState.EXPIRED: frozenset(),
}

#: A task in one of these states has an outcome on record.
TERMINAL_TASK_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED}
)

#: Likewise for agent instances.
TERMINAL_AGENT_STATES: frozenset[AgentState] = frozenset(
    {
        AgentState.COMPLETED,
        AgentState.FAILED,
        AgentState.CANCELLED,
        AgentState.EXPIRED,
    }
)

#: Ready-made ``expected=`` arguments for the compare-and-set store writes. A call
#: site that read a state, awaited something, and then wrote passes the set it
#: believed it was in; if the row left that set while it was awaiting, the write is
#: refused instead of clobbering whoever won.
NON_TERMINAL_RUN_STATES: frozenset[RunState] = frozenset(RunState) - TERMINAL_RUN_STATES
NON_TERMINAL_TASK_STATES: frozenset[TaskState] = frozenset(TaskState) - TERMINAL_TASK_STATES
NON_TERMINAL_AGENT_STATES: frozenset[AgentState] = frozenset(AgentState) - TERMINAL_AGENT_STATES

#: A run the operator may still ask to cancel. Already-``cancel_requested`` is
#: included so a repeated request is idempotent rather than a conflict.
CANCELLABLE_RUN_STATES: frozenset[RunState] = NON_TERMINAL_RUN_STATES

#: A run that can be resumed from a checkpoint.
RESUMABLE_RUN_STATES: frozenset[RunState] = frozenset(
    {RunState.CREATED, RunState.RUNNING, RunState.INTERRUPTED}
)


def require_transition[StateT: StrEnum](
    kind: str,
    transitions: Mapping[StateT, frozenset[StateT]],
    current: StateT,
    requested: StateT,
) -> StateT:
    """Return ``requested`` when the transition is legal, otherwise raise ``Conflict``.

    Shared by all three machines so their refusals cannot drift apart in wording
    or in the treatment of a same-state rewrite.
    """
    if requested is current or requested in transitions[current]:
        return requested
    allowed = sorted(state.value for state in transitions[current])
    raise Conflict(
        f"A {current.value} {kind} cannot become {requested.value}"
        + (f"; legal transitions are {', '.join(allowed)}" if allowed else " (it is terminal)")
    )


def require_run_transition(current: RunState, requested: RunState) -> RunState:
    """Return ``requested`` when the run transition is legal, otherwise raise."""
    return require_transition("run", RUN_TRANSITIONS, current, requested)


def require_agent_transition(current: AgentState, requested: AgentState) -> AgentState:
    """Return ``requested`` when the agent transition is legal, otherwise raise."""
    return require_transition("agent instance", AGENT_TRANSITIONS, current, requested)


def expected_states[StateT: StrEnum](
    expected: StateT | Iterable[StateT] | None,
) -> frozenset[StateT] | None:
    """Normalise an ``expected=`` argument to a set, or ``None`` for "unguarded".

    A single state and a set of states are both accepted so the common case --
    "I read ``running``, write only if it is still ``running``" -- costs no
    ceremony at the call site.
    """
    if expected is None:
        return None
    if isinstance(expected, StrEnum):
        return frozenset({expected})
    if isinstance(expected, str):
        # A StrEnum member is a str and is handled above. A bare str is not: it
        # would iterate into a set of characters and refuse every write, so say so.
        raise TypeError(f"expected= takes state enums, not the string {expected!r}")
    states = frozenset(expected)
    if not states:
        raise ValueError("expected= must name at least one state; pass None for an unguarded write")
    return states


__all__ = [
    "AGENT_TRANSITIONS",
    "CANCELLABLE_RUN_STATES",
    "NON_TERMINAL_AGENT_STATES",
    "NON_TERMINAL_RUN_STATES",
    "NON_TERMINAL_TASK_STATES",
    "RESUMABLE_RUN_STATES",
    "RUN_TRANSITIONS",
    "TERMINAL_AGENT_STATES",
    "TERMINAL_RUN_STATES",
    "TERMINAL_TASK_STATES",
    "expected_states",
    "require_agent_transition",
    "require_run_transition",
    "require_transition",
]
