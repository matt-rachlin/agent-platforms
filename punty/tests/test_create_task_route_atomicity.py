"""``POST /runs/{run_id}/tasks`` decided from reads it had already let go stale.

Two defects, one shape. The route read the run, checked ``require_open_run``, then
awaited twice more before inserting; and it computed the new task's ordinal as
``len(await offload(app.store.list_tasks, run_id)) + 1`` -- a yield *inside the
argument list of the write*.

* An operator cancelling the run in that gap got a task on a terminal run, which
  ``require_open_run`` exists to forbid.
* Concurrent creates all read the same count and all claimed the same ordinal
  (measured by the audit: ``[1, 1, 1]`` on PostgreSQL, ``[1, 2, 2]`` on SQLite).
  ``list_tasks`` sorts by that column and ``context/engine.py`` renders it into the
  agent's prompt as ``f"{task.ordinal}. ..."``, so the model is shown "1. / 1. /
  1." and the plan has no total order.

Both now happen inside one offloaded transaction (``_insert_task``).

Determinism. The cancellation test does not sleep: it wraps the offloaded
``list_tasks`` so the first create parks *after* its count, cancels the run while
that create is suspended, and then releases it. That is exactly the interleaving
the gap allows, driven by an explicit suspension point.

The route function, ``ControlService.cancel_run``, the journal and the store are
all the shipped code.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import Any

import pytest

from punty.api.routers import core
from punty.domain import RunCreate, TaskState
from punty.errors import Conflict

GATE_TIMEOUT_S = 30.0


def _workspace(state: Any, name: str):
    root = state.settings.workspace_root / name
    root.mkdir(parents=True, exist_ok=True)
    return state.store.create_workspace(name=name, root_path=str(root))


async def _run(state: Any, name: str) -> tuple[Any, Any]:
    workspace = _workspace(state, name)
    run = await core.create_run(workspace.id, RunCreate(title=name), state, idempotency_key=None)
    return workspace, run


def _agent(state: Any, run_id: str):
    from punty.agents.builtins import builtins

    definition = state.agent_registry.register(builtins()[1])
    return state.store.create_agent_instance(
        run_id,
        definition["id"],
        definition["name"],
        definition["title"],
        "logical/general",
        set(),
    )


class _ParkAfterRead:
    """Suspend the first offloaded read *after* it has its answer.

    The park is deliberately on ``get_agent_instance`` -- the last await the route
    takes before the write -- and not on anything inside the transaction. Parking
    inside ``unit_of_work`` would deadlock rather than demonstrate anything:
    ``LocalStore`` holds a process-wide lock for the whole of ``transaction()``, so
    the concurrent cancel could not even start. That exclusivity is the fix; the
    window this test drives is the one *outside* it, which is where the route's
    stale ``require_open_run`` decision lived.
    """

    def __init__(self, original: Any) -> None:
        self._original = original
        self.entered = threading.Event()
        self.release = threading.Event()
        self._first = True
        self._lock = threading.Lock()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        value = self._original(*args, **kwargs)
        with self._lock:
            park = self._first
            self._first = False
        if park:
            self.entered.set()
            if not self.release.wait(GATE_TIMEOUT_S):  # pragma: no cover - deadlock guard
                raise AssertionError("the parked read was never released")
        return value


@pytest.mark.asyncio
async def test_a_task_cannot_land_on_a_run_cancelled_mid_request(state: Any) -> None:
    _workspace_view, run = await _run(state, "task-cancel-race")
    agent = _agent(state, run["id"])
    gate = _ParkAfterRead(state.store.get_agent_instance)
    state.store.get_agent_instance = gate
    try:
        creating = asyncio.create_task(
            core.create_task(
                run["id"],
                {"title": "lands on a dead run", "assignee_agent_instance_id": agent.id},
                state,
            )
        )
        entered = await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
        assert entered, "the create never reached its assignee read"
        await state.control.cancel_run(run["id"])
        gate.release.set()
        outcome = await asyncio.gather(creating, return_exceptions=True)
    finally:
        with contextlib.suppress(AttributeError):
            del state.store.get_agent_instance

    assert isinstance(outcome[0], Conflict), outcome[0]
    assert "cancel" in outcome[0].detail
    assert state.store.list_tasks(run["id"]) == []


@pytest.mark.asyncio
async def test_concurrent_creates_get_distinct_ordinals(state: Any) -> None:
    _workspace_view, run = await _run(state, "task-ordinal-race")

    created = await asyncio.gather(
        *(core.create_task(run["id"], {"title": f"task-{index}"}, state) for index in range(4))
    )

    ordinals = sorted(int(task.ordinal) for task in created)
    assert ordinals == [1, 2, 3, 4], f"concurrent creates produced ordinals {ordinals}"
    # The projection the operator and the agent both read agrees with the writes.
    assert [item.ordinal for item in state.store.list_tasks(run["id"])] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_the_created_task_and_its_events_are_unchanged(state: Any) -> None:
    """Folding the insert into a transaction must not change what the route produces."""

    _workspace_view, run = await _run(state, "task-shape")
    agent = _agent(state, run["id"])

    plain = await core.create_task(run["id"], {"title": "plain", "description": "d"}, state)
    assert plain.ordinal == 1
    assert plain.state is TaskState.QUEUED
    assert plain.assignee_agent_instance_id is None

    assigned = await core.create_task(
        run["id"],
        {"title": "assigned", "assignee_agent_instance_id": agent.id},
        state,
    )
    # An assignee promotes a queued request to assigned, exactly as before.
    assert assigned.state is TaskState.ASSIGNED
    assert assigned.assignee_agent_instance_id == agent.id
    assert assigned.ordinal == 2

    kinds = [
        event.event_kind
        for event in state.journal.list(run["id"], limit=1000)
        if event.task_id in {plain.id, assigned.id}
    ]
    assert kinds.count("task.created") == 2
    assert kinds.count("task.assigned") == 1


@pytest.mark.asyncio
async def test_a_terminal_run_is_still_refused_up_front(state: Any) -> None:
    """The early check keeps its place, so the error precedence does not move."""

    _workspace_view, run = await _run(state, "task-terminal")
    await state.control.cancel_run(run["id"])

    with pytest.raises(Conflict):
        await core.create_task(run["id"], {"title": "too late"}, state)
    # A blank title on a live run is still a ValueError, not a Conflict.
    _workspace_view2, live = await _run(state, "task-blank")
    with pytest.raises(ValueError):
        await core.create_task(live["id"], {"title": "   "}, state)
