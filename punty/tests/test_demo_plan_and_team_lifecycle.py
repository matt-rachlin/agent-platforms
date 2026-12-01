"""``DemoRuntime._create_plan_and_team``: its transaction, and its states.

**This method has no caller.** ``grep -rn _create_plan_and_team`` over the
repository finds the definition and the offload baseline, nothing else -- the seed
demo turn goes through ``_process_message``, and
``tests/test_demo_runtime.py::test_seed_demo_execute_turn_does_not_materialize_unrelated_team``
asserts that no team is materialized. So the coverage here is a direct call, which
is the only way to reach it, and pretending otherwise would be worse than saying so.

It is kept rather than deleted because the project treats demo seams as supported
offline surface. It is hardened, and tested, because it holds nine lifecycle writes
and the runtime's last transaction that ran on the event loop -- and dead code that
is revived is revived exactly as it was left.

The two things worth binding are the two that a reviewer cannot check by reading:

* the interrupt block is **one** transaction. Offloading a ``unit_of_work`` body
  call by call rather than whole is the mistake that silently deleted ten
  transactions earlier in this effort; it is invisible to ruff, to mypy, and to any
  test that only checks the happy path, because N successful commits look exactly
  like one. Failing the last statement in the block is what tells them apart.
* it runs **off** the event loop. A transaction that still blocks the loop is the
  defect the conversion exists to remove, and the conversion is equally invisible
  to a happy-path assertion.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.agents.factory import CompiledAgent
from punty.domain import AgentState, RunState, TaskState
from punty.events.journal import EventJournal
from punty.events.models import EventAppend
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.runtime.demo import DemoRuntime, demo_approval_continuation_id


async def _root(state: Any, name: str) -> tuple[Any, CompiledAgent]:
    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(workspace.id, name, "root-architect", "logical/general", 2.0)
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id=new_id("corr"),
    )
    started = state.store.update_agent_state(
        compiled.instance.id, AgentState.RUNNING, expected=AgentState.CREATED
    )
    # The method writes `running -> interrupted`, which is what a real turn would
    # have left behind by the time it is reached.
    state.store.update_run_state(run.id, RunState.RUNNING, expected=RunState.CREATED)
    return run, CompiledAgent(compiled.definition, started, compiled.grants)


def _tool_outcome(
    state: Any, monkeypatch: pytest.MonkeyPatch, outcome: dict[str, Any]
) -> list[Any]:
    """Answer the fixture's one tool call without needing a shell on this host.

    ``shell.exec`` is disabled in the offline test configuration
    (``PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION=false``), so the real broker raises
    ``PolicyDenied`` and the fixture never reaches the lifecycle writes at all. The
    broker is a collaborator here, and its two answers are exactly what the method
    branches on; both branches are exercised below.
    """

    calls: list[Any] = []

    async def invoke(request: Any, _grants: Any) -> dict[str, Any]:
        calls.append(request)
        return outcome

    monkeypatch.setattr(state.runtime.tools, "invoke", invoke)
    return calls


@pytest.mark.asyncio
async def test_the_interrupt_lands_as_one_transaction_off_the_event_loop(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, root = await _root(state, "plan-atomicity")
    _tool_outcome(state, monkeypatch, {"result": {"status": "succeeded"}})
    threads: list[str] = []
    original = EventJournal.append_sync

    def append_sync(self: EventJournal, request: EventAppend):
        if request.event_kind == "approval.requested":
            threads.append(threading.current_thread().name)
            raise RuntimeError("authority database rejected the approval event")
        return original(self, request)

    monkeypatch.setattr(EventJournal, "append_sync", append_sync)

    with pytest.raises(RuntimeError, match="rejected the approval event"):
        await state.runtime._create_plan_and_team(
            run.id, root, "build the slice", new_id("corr"), new_id("turn")
        )

    # Off the loop. `punty-store-*` is the dedicated store executor's thread name
    # prefix; `MainThread` would mean the transaction still blocks every other
    # request, SSE stream and in-flight run for its duration.
    assert threads and all(name.startswith("punty-store") for name in threads)
    assert threading.current_thread().name == "MainThread"

    # One transaction. The failing append is the *last* statement in the block, so
    # if the approval, the run state, the task state and the agent state were four
    # separate commits, every one of them would have survived this failure.
    assert state.store.list_approvals(run_id=run.id) == []
    assert state.store.get_run(run.id).state is RunState.RUNNING
    tasks = sorted(state.store.list_tasks(run.id), key=lambda item: item.ordinal)
    assert tasks[2].state is TaskState.RUNNING
    assert state.store.get_agent_instance(tasks[2].assignee_agent_instance_id).state is (
        AgentState.RUNNING
    )


@pytest.mark.asyncio
async def test_the_scripted_fixture_records_a_succeeding_tool_call(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, root = await _root(state, "plan-happy-path")
    _tool_outcome(state, monkeypatch, {"result": {"status": "succeeded"}})

    await state.runtime._create_plan_and_team(
        run.id, root, "build the slice", new_id("corr"), new_id("turn")
    )

    approvals = state.store.list_approvals(run_id=run.id)
    assert [item.continuation_id for item in approvals] == [demo_approval_continuation_id(run.id)]
    assert state.store.get_run(run.id).state is RunState.INTERRUPTED
    tasks = sorted(state.store.list_tasks(run.id), key=lambda item: item.ordinal)
    assert len(tasks) == 4
    assert tasks[0].state is TaskState.COMPLETED
    assert state.store.get_agent_instance(tasks[0].assignee_agent_instance_id).state is (
        AgentState.COMPLETED
    )
    # The reviewer's task is parked on the operator, its agent is waiting on the
    # same decision, and the untouched fourth task is still queued.
    assert tasks[2].state is TaskState.BLOCKED
    assert tasks[3].state is TaskState.QUEUED
    assert state.store.get_agent_instance(tasks[2].assignee_agent_instance_id).state is (
        AgentState.WAITING
    )

    kinds = [event.event_kind for event in state.journal.list(run.id, limit=10_000)]
    assert kinds.count("approval.requested") == 1
    assert kinds.count("task.completed") == 1
    assert "graph.interrupted" in kinds
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_the_scripted_fixture_records_a_refused_tool_call(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other branch: `running -> failed`, with the agent left alone.

    Only the task takes an outcome here. The worker agent that ran the tool is not
    terminalized by this branch, and must not be: it still owns task 1.
    """

    assert isinstance(state.runtime, DemoRuntime)
    run, root = await _root(state, "plan-refused-tool")
    _tool_outcome(state, monkeypatch, {"decision": {"reason": "the sandbox is unavailable"}})

    await state.runtime._create_plan_and_team(
        run.id, root, "build the slice", new_id("corr"), new_id("turn")
    )

    tasks = sorted(state.store.list_tasks(run.id), key=lambda item: item.ordinal)
    assert tasks[0].state is TaskState.FAILED
    assert state.store.get_agent_instance(tasks[1].assignee_agent_instance_id).state is (
        AgentState.RUNNING
    )
    failures = [
        event
        for event in state.journal.list(run.id, limit=10_000)
        if event.event_kind == "task.failed"
    ]
    assert len(failures) == 1
    assert failures[0].payload["reason"] == "the sandbox is unavailable"
    assert state.store.get_run(run.id).state is RunState.INTERRUPTED
    assert state.journal.verify_chain(run.id) == (True, None)
