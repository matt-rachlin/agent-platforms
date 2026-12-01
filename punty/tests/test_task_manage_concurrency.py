"""``task.manage`` must not decide a lifecycle write from a row it read two awaits ago.

The defect, precisely. ``NativeToolExecutor._dispatch``'s ``update_state`` branch
reads the task (``await offload(self.store.get_task, task_id)``), may read the
assignee (a second ``await``), validates ``require_task_transition`` against that
*stale* copy, and then wrote with no version or state guard. Two fan-out branches
in one run therefore both validated against the same row and both wrote.

Why the store's own transition table is not enough here. Wave 1 made the table
apply inside the UPDATE's transaction, so a second write onto an absorbing
``completed`` / ``cancelled`` row is already refused. It cannot refuse the case
these tests drive, because both edges are individually legal:

    RUNNING -> FAILED     (branch A)  legal
    FAILED  -> CANCELLED  (branch B)  legal -- ``failed`` is retryable

Branch B asked to cancel a *running* task. By the time its write lands the task
has a recorded failure, and B replaces that decided outcome with a different one
while ``ToolBroker._record_managed_task_event`` emits a canonical ``task.cancelled``
next to the ``task.failed`` already in the journal. Only a guard that carries
what B *believed* -- ``expected`` / ``expected_version`` -- can tell those apart.

Determinism. Both branches are pinned by real suspension points, never a sleep:

* a ``threading.Barrier`` inside the offloaded ``get_task`` holds branch A there
  until branch B arrives, so both read the same row;
* an ``Event`` inside the offloaded ``update_task_state`` holds B's write until
  A's has returned, so the interleaving under test is the only one possible.

Both waits happen on store-executor threads, so the event loop is never blocked.

Everything under test is the shipped path: ``state.tool_broker.invoke`` with a
real ``ToolRequest`` and real grants, through registry validation, policy
preflight and the native backend.
"""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any

import pytest

from punty.domain import TaskState
from tests.test_native_tool_packs import _context, _invoke, _structured

#: A wait that expires means the interleaving never formed; fail loudly instead of
#: hanging. Nothing waits this out on the intended path.
GATE_TIMEOUT_S = 30.0

SRC = Path(__file__).resolve().parents[1] / "src" / "punty"


class _PairedTaskRead:
    """Hold the first two *offloaded* reads of one task until both have arrived.

    Only off-loop reads are gated, and only the first two of them. The dispatch
    path also reads the task on the loop thread (policy preflight, and
    ``_task_value`` when building the reply) and once more off-loop inside
    ``update_task_state``'s own transaction; none of those may be paired, and none
    of them can arrive before both branches have passed this barrier.
    """

    def __init__(self, original: Any, task_id: str, loop_thread: str) -> None:
        self._original = original
        self._task_id = task_id
        self._loop_thread = loop_thread
        self._barrier = threading.Barrier(2, timeout=GATE_TIMEOUT_S)
        self._remaining = 2
        self._lock = threading.Lock()

    def __call__(self, task_id: str) -> Any:
        row = self._original(task_id)
        pair = False
        if task_id == self._task_id and threading.current_thread().name != self._loop_thread:
            with self._lock:
                if self._remaining > 0:
                    self._remaining -= 1
                    pair = True
        if pair:
            self._barrier.wait()
        return row


class _OrderedWrite:
    """Let the ``blocked_state`` write start only after the ``first_state`` one returns."""

    def __init__(self, original: Any, first_state: TaskState, blocked_state: TaskState) -> None:
        self._original = original
        self._first = first_state
        self._blocked = blocked_state
        self.first_done = threading.Event()

    def __call__(self, task_id: str, state: TaskState, *args: Any, **kwargs: Any) -> Any:
        if state is self._blocked and not self.first_done.wait(GATE_TIMEOUT_S):
            raise AssertionError("the first writer never completed")
        try:
            return self._original(task_id, state, *args, **kwargs)
        finally:
            if state is self._first:
                self.first_done.set()


async def _running_task(state: Any, workspace: Any, compiled: Any, grants: Any) -> str:
    created = _structured(
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "task.manage",
            {"action": "create", "title": "contended"},
        )
    )
    _structured(
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "task.manage",
            {"action": "update_state", "task_id": created["id"], "state": "running"},
        )
    )
    return str(created["id"])


@pytest.mark.asyncio
async def test_a_stale_update_state_cannot_overwrite_a_decided_outcome(state: Any) -> None:
    workspace, compiled, grants, _root = await _context(state, {"task.manage"})
    task_id = await _running_task(state, workspace, compiled, grants)

    paired = _PairedTaskRead(state.store.get_task, task_id, threading.current_thread().name)
    ordered = _OrderedWrite(state.store.update_task_state, TaskState.FAILED, TaskState.CANCELLED)
    state.store.get_task = paired
    state.store.update_task_state = ordered
    try:
        loser, winner = await asyncio.gather(
            _invoke(
                state,
                workspace,
                compiled,
                grants,
                "task.manage",
                {"action": "update_state", "task_id": task_id, "state": "cancelled"},
            ),
            _invoke(
                state,
                workspace,
                compiled,
                grants,
                "task.manage",
                {"action": "update_state", "task_id": task_id, "state": "failed"},
            ),
        )
    finally:
        del state.store.get_task
        del state.store.update_task_state

    assert winner["result"]["status"] == "succeeded"
    assert winner["result"]["structured_value"]["state"] == TaskState.FAILED.value

    # The branch that decided from the stale row is refused, not silently applied.
    assert loser["result"]["status"] == "failed"
    assert loser["result"]["error"]["code"] == "Conflict"
    assert re.search(r"lost the race|version is", loser["result"]["error"]["detail"])

    # The decided outcome survives, and no second lifecycle event was emitted for it.
    assert state.store.get_task(task_id).state is TaskState.FAILED
    kinds = [
        event.event_kind
        for event in state.journal.list(compiled.instance.run_id, limit=1000)
        if event.task_id == task_id
    ]
    assert "task.failed" in kinds
    assert "task.cancelled" not in kinds


@pytest.mark.asyncio
async def test_a_stale_assign_cannot_overwrite_the_winner(state: Any) -> None:
    """The reassignment path lost its hand-rolled UPDATE; the guard must survive it.

    The raw SQL this replaced carried ``WHERE id=? AND version=?``, so a lost race
    was already refused -- but it bypassed the transition table entirely, which is
    what the replacement fixes. This binds the behaviour that must not regress with
    it: two concurrent assigns of one task leave exactly one assignee, and the
    loser is told rather than ignored.
    """

    workspace, compiled, grants, _root = await _context(state, {"task.manage"})
    other = await state.agent_factory.instantiate(
        run_id=compiled.instance.run_id,
        definition=compiled.definition,
        parent_agent_instance_id=None,
        workspace_grants=grants,
        parent_grants=grants,
        operator_grants=grants,
        correlation_id="corr_assign_race",
    )
    created = _structured(
        await _invoke(
            state, workspace, compiled, grants, "task.manage", {"action": "create", "title": "a"}
        )
    )
    task_id = str(created["id"])

    paired = _PairedTaskRead(state.store.get_task, task_id, threading.current_thread().name)
    state.store.get_task = paired
    try:
        responses = await asyncio.gather(
            _invoke(
                state,
                workspace,
                compiled,
                grants,
                "task.manage",
                {
                    "action": "assign",
                    "task_id": task_id,
                    "assignee_agent_instance_id": compiled.instance.id,
                },
            ),
            _invoke(
                state,
                workspace,
                compiled,
                grants,
                "task.manage",
                {
                    "action": "assign",
                    "task_id": task_id,
                    "assignee_agent_instance_id": other.instance.id,
                },
            ),
        )
    finally:
        del state.store.get_task

    outcomes = sorted(item["result"]["status"] for item in responses)
    assert outcomes == ["failed", "succeeded"]
    refused = next(item for item in responses if item["result"]["status"] == "failed")
    assert refused["result"]["error"]["code"] == "Conflict"

    final = state.store.get_task(task_id)
    assert final.state is TaskState.ASSIGNED
    assert final.assignee_agent_instance_id in {compiled.instance.id, other.instance.id}


@pytest.mark.asyncio
async def test_concurrent_task_creation_does_not_collide_on_ordinal(state: Any) -> None:
    """The plan needs a total order; four branches creating at once must get four.

    The count and the insert used to straddle an ``await``, so every branch read
    the same list and claimed the same ordinal (measured: ``[1, 1, 1, 1]``).
    """

    workspace, compiled, grants, _root = await _context(state, {"task.manage"})
    responses = await asyncio.gather(
        *(
            _invoke(
                state,
                workspace,
                compiled,
                grants,
                "task.manage",
                {"action": "create", "title": f"branch-{index}"},
            )
            for index in range(4)
        )
    )
    ordinals = sorted(_structured(item)["ordinal"] for item in responses)
    assert ordinals == [1, 2, 3, 4], f"duplicate ordinals: {ordinals}"


def test_the_native_backend_no_longer_spells_its_own_lifecycle_update() -> None:
    """A structural ratchet, not evidence that any of the above works.

    ``execution/backends/native.py`` held the last hand-rolled
    ``UPDATE tasks SET state=...`` in ``src/``. A raw UPDATE is invisible to the
    transition table however well the store is written, so re-introducing one here
    should cost a deliberate edit to this line.
    """

    source = (SRC / "execution" / "backends" / "native.py").read_text(encoding="utf-8")
    raw = re.findall(
        r"UPDATE\s+(?:runs|tasks|agent_instances)\s+SET\s+[^\"']*\bstate=",
        source,
        re.IGNORECASE,
    )
    assert raw == []
