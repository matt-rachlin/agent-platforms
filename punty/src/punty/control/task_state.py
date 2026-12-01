"""The task state machine, shared by every authority that mutates a task.

Enum membership is not a state machine: without this table the API accepted
``completed -> running``, ``cancelled -> completed``, and ``completed -> queued``,
so the projected task list and the ``task.*`` event stream could describe a history
that never happened.

Consulting this table was optional -- two of roughly thirty task-state write sites
did. :class:`punty.store.base.SqlStore` now applies it to every write instead, in
the same transaction as the UPDATE; see :mod:`punty.control.lifecycle_states` for
the sibling run and agent-instance machines.
"""

from __future__ import annotations

from punty.control.lifecycle_states import require_transition
from punty.domain import TERMINAL_RUN_STATES, RunState, TaskState
from punty.errors import Conflict

#: Legal successors for each state. Staying in the same state is always legal and is
#: not listed. ``completed`` and ``cancelled`` are terminal: a decided outcome is not
#: rewritten, it is superseded by a new task. ``failed`` may be retried, because a
#: failure is a result the operator is entitled to have another go at.
TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.QUEUED: frozenset(
        {
            TaskState.ASSIGNED,
            TaskState.RUNNING,
            TaskState.BLOCKED,
            # Forward progress: an operator may close out work that turned out to be
            # unnecessary or already done without staging it through "running".
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.ASSIGNED: frozenset(
        {
            TaskState.QUEUED,
            TaskState.RUNNING,
            TaskState.BLOCKED,
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.BLOCKED,
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.BLOCKED: frozenset(
        {
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.RUNNING,
            # Same forward progress the three states above allow, and omitting it
            # here was an inconsistency with real consequences: a task blocked
            # pending an approval is exactly what `_interrupt_for_approval` writes,
            # so once the operator approved, the resume's write of `completed` was
            # an illegal edge. `try_update_task_state` does not absorb an illegal
            # transition -- only a lost race -- so it raised, the resume was
            # released for retry, and every retry raised identically. The run could
            # never complete.
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.COMPLETED: frozenset(),
    TaskState.CANCELLED: frozenset(),
    TaskState.FAILED: frozenset(
        {TaskState.QUEUED, TaskState.ASSIGNED, TaskState.RUNNING, TaskState.CANCELLED}
    ),
}

#: States a freshly created task may be given directly.
CREATABLE_TASK_STATES: frozenset[TaskState] = frozenset(
    {TaskState.QUEUED, TaskState.ASSIGNED, TaskState.RUNNING, TaskState.BLOCKED}
)


def require_task_transition(current: TaskState, requested: TaskState) -> TaskState:
    """Return ``requested`` when the transition is legal, otherwise raise."""
    return require_transition("task", TASK_TRANSITIONS, current, requested)


def require_creatable_task_state(requested: TaskState) -> TaskState:
    if requested in CREATABLE_TASK_STATES:
        return requested
    raise Conflict(
        f"A task cannot be created directly in state {requested.value}; "
        "create it and then record the transition"
    )


def require_open_run(state: RunState, operation: str) -> None:
    """Refuse task authority changes on a run that has already ended."""
    if state in TERMINAL_RUN_STATES:
        raise Conflict(f"Cannot {operation} on a {state.value} run")


__all__ = [
    "CREATABLE_TASK_STATES",
    "TASK_TRANSITIONS",
    "require_creatable_task_state",
    "require_open_run",
    "require_task_transition",
]
