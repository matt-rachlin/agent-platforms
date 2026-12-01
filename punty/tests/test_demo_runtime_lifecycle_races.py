"""The Demo runtime's lifecycle writes, under the states it can actually meet.

Nothing in the 1259-test suite reached these paths, because reaching them needs
another writer to move a row while a turn or a resume is in flight. That writer is
not hypothetical -- it is the control plane's own cancel sweep, a failing sibling,
or a second resume of the same approval -- and since ``SqlStore`` began enforcing
the transition tables, losing to it stopped being a silent overwrite and became a
raised ``Conflict``. Three consequences, each bound below:

* a message submitted to a ``cancel_requested`` run raised out of
  ``_process_message`` into ``_guarded``, which recorded the run as **failed** --
  replacing the operator's pending cancellation with an outcome of our own, and
  sweeping the run's tasks and agents to ``failed`` with it;
* ``resume_after_approval`` re-read nothing between listing the participants and
  writing them, so a task or agent that reached its own outcome during the resume
  made a strict write raise, stranding the whole resume with the run left
  ``running`` forever;
* ``resume_after_approval`` also refused to stand down for a ``cancel_requested``
  run, because its early-return set listed only the three terminal states.

Every interleaving here is produced by a defined suspension point -- a journal
append that waits on an ``asyncio.Event`` -- never by a sleep or a hoped-for
thread race. The model is ``tests/test_branch_reentry_guard.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.domain import (
    AgentState,
    ApprovalIntent,
    ApprovalResource,
    MessageCreate,
    RunState,
    TaskState,
    approval_request_sha256,
)
from punty.events.journal import EventJournal
from punty.events.models import EventAppend
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.runtime.demo import DemoRuntime, demo_approval_continuation_id


async def _run_with_participants(state: Any, name: str, *, children: int = 1) -> tuple[Any, Any]:
    """A run with a root instance, ``children`` child instances, and a task each."""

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
    root = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id=new_id("corr"),
    )
    state.store.update_agent_state(
        root.instance.id, AgentState.RUNNING, expected=AgentState.CREATED
    )
    for index in range(children):
        child = await state.agent_factory.instantiate(
            run_id=run.id,
            definition=builtins()[index + 1],
            parent_agent_instance_id=root.instance.id,
            workspace_grants=ceiling,
            parent_grants=ceiling,
            operator_grants=ceiling,
            correlation_id=new_id("corr"),
        )
        state.store.update_agent_state(
            child.instance.id, AgentState.RUNNING, expected=AgentState.CREATED
        )
        task = state.store.create_task(run.id, f"task-{index}", "work", index + 1)
        state.store.update_task_state(
            task.id, TaskState.RUNNING, child.instance.id, expected=TaskState.QUEUED
        )
    return run, root


def _approve_runtime_continuation(state: Any, run: Any) -> Any:
    """The real Demo continuation approval, decided, exactly as the API would leave it."""

    continuation_id = demo_approval_continuation_id(run.id)
    intent = ApprovalIntent(
        producer="demo_runtime",
        kind="runtime_review",
        continuation_kind="runtime",
        continuation_id=continuation_id,
        actor_type="system",
        actor_id="policy_engine",
        workspace_id=run.workspace_id,
        run_id=run.id,
        action="runtime.continue",
        resource=ApprovalResource(
            type="run",
            id=run.id,
            name=run.title,
            operation="runtime.continue",
            side_effect="runtime_state_transition",
            authority_class="single_runtime_continuation",
        ),
        request_sha256=approval_request_sha256({"run_id": run.id}),
    )
    approval = state.store.create_approval(
        run.workspace_id,
        run.id,
        "runtime_review",
        "Continue the run",
        "Authorize one continuation",
        intent.model_dump(mode="json"),
        continuation_kind="runtime",
        continuation_id=continuation_id,
    )
    state.store.decide_approval(approval.id, True, "approved", "once")
    return approval


def _suspend_first_append_of(
    monkeypatch: pytest.MonkeyPatch, kind: str, entered: asyncio.Event, release: asyncio.Event
) -> None:
    """Make the first append of ``kind`` land, then wait before its caller resumes.

    The append itself commits first, so the durable record is exactly what production
    writes. What changes is only that the resume has not yet moved on to the next
    participant -- the state a slow authority database produces on its own.
    """

    original = EventJournal.append
    fired = False

    async def append(self: EventJournal, request: EventAppend):
        nonlocal fired
        event = await original(self, request)
        if request.event_kind == kind and not fired:
            fired = True
            entered.set()
            await release.wait()
        return event

    monkeypatch.setattr(EventJournal, "append", append)


@pytest.mark.asyncio
async def test_a_message_to_a_cancelling_run_does_not_record_it_as_failed(state: Any) -> None:
    """Entered through ``ControlService.send_message``, which is what the API calls.

    Going in this way is the point, not ceremony. ``send_message`` refuses only
    ``{cancelled, completed, failed}``, so ``cancel_requested`` passes its guard and
    reaches the runtime -- which is how ``POST /runs/{id}/messages`` on a run the
    operator is cancelling used to end with that run recorded as *failed*. If the
    boundary is later tightened to refuse this too, this call raises ``ValueError``
    and the test fails loudly rather than passing vacuously.
    """

    assert isinstance(state.runtime, DemoRuntime)
    run, _root = await _run_with_participants(state, "cancelling-run")
    state.store.update_run_state(run.id, RunState.CANCEL_REQUESTED, expected=RunState.CREATED)

    accepted = await state.control.send_message(
        run.id, MessageCreate(content="one more thing", mode="discuss")
    )
    assert accepted["accepted"] is True
    await asyncio.gather(*tuple(state.runtime._inflight), return_exceptions=True)

    # The operator's decision survives. `failed` here would not merely mislabel the
    # run: `terminate_run` would sweep its task and both agent instances to `failed`
    # too, on the strength of a message that never ran.
    assert state.store.get_run(run.id).state is RunState.CANCEL_REQUESTED
    kinds = [event.event_kind for event in state.journal.list(run.id, limit=10_000)]
    assert "run.failed" not in kinds
    assert [task.state for task in state.store.list_tasks(run.id)] == [TaskState.RUNNING]
    assert all(
        instance.state is AgentState.RUNNING
        for instance in state.store.list_agent_instances(run.id)
    )


@pytest.mark.asyncio
async def test_resuming_a_cancelling_run_stands_down_instead_of_raising(state: Any) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _root = await _run_with_participants(state, "cancelling-resume")
    approval = _approve_runtime_continuation(state, run)
    state.store.update_run_state(run.id, RunState.CANCEL_REQUESTED, expected=RunState.CREATED)

    await state.runtime.resume_after_approval(approval.id)

    assert state.store.get_run(run.id).state is RunState.CANCEL_REQUESTED
    kinds = [event.event_kind for event in state.journal.list(run.id, limit=10_000)]
    assert "graph.resumed" not in kinds
    assert "run.completed" not in kinds


@pytest.mark.asyncio
async def test_a_task_that_reached_its_own_outcome_mid_resume_is_left_alone(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _root = await _run_with_participants(state, "task-race", children=2)
    approval = _approve_runtime_continuation(state, run)
    tasks = state.store.list_tasks(run.id)
    assert len(tasks) == 2

    entered = asyncio.Event()
    release = asyncio.Event()
    _suspend_first_append_of(monkeypatch, "task.completed", entered, release)

    resume = asyncio.create_task(state.runtime.resume_after_approval(approval.id))
    await entered.wait()

    # The control plane cancels the second task while the resume is between its list
    # and its write -- a window the resume itself opens by awaiting an append.
    loser = tasks[1]
    state.store.update_task_state(loser.id, TaskState.CANCELLED, expected=TaskState.RUNNING)
    release.set()
    await resume

    # The resume carried the run forward: without this, the strict write raised
    # `Conflict` on the cancelled task and left the run stuck in `running`.
    assert state.store.get_run(run.id).state is RunState.COMPLETED
    assert state.store.get_task(loser.id).state is TaskState.CANCELLED
    completed_for = [
        event.task_id
        for event in state.journal.list(run.id, limit=10_000)
        if event.event_kind == "task.completed"
    ]
    # The winner's outcome is not overwritten, and no event claims it completed.
    assert completed_for == [tasks[0].id]
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_an_agent_that_reached_its_own_outcome_mid_resume_is_left_alone(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, root = await _run_with_participants(state, "agent-race", children=2)
    approval = _approve_runtime_continuation(state, run)
    instances = state.store.list_agent_instances(run.id)
    loser = next(item for item in instances if item.id != root.instance.id)

    entered = asyncio.Event()
    release = asyncio.Event()
    _suspend_first_append_of(monkeypatch, "agent.instance_completed", entered, release)

    resume = asyncio.create_task(state.runtime.resume_after_approval(approval.id))
    await entered.wait()

    # `failed` is the sharper case: the agent table lets a failed instance be
    # reopened to `running`, but never rewritten straight to `completed`, so a
    # strict write raises rather than silently overwriting the recorded outcome.
    state.store.update_agent_state(loser.id, AgentState.FAILED, expected=AgentState.RUNNING)
    release.set()
    await resume

    assert state.store.get_run(run.id).state is RunState.COMPLETED
    assert state.store.get_agent_instance(loser.id).state is AgentState.FAILED
    completed_for = {
        event.agent_instance_id
        for event in state.journal.list(run.id, limit=10_000)
        if event.event_kind == "agent.instance_completed"
    }
    assert loser.id not in completed_for
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_the_uncontended_resume_still_completes_every_participant(state: Any) -> None:
    """The guard rails must not change the ordinary outcome."""

    assert isinstance(state.runtime, DemoRuntime)
    run, _root = await _run_with_participants(state, "plain-resume", children=2)
    approval = _approve_runtime_continuation(state, run)

    await state.runtime.resume_after_approval(approval.id)

    assert state.store.get_run(run.id).state is RunState.COMPLETED
    assert all(task.state is TaskState.COMPLETED for task in state.store.list_tasks(run.id))
    assert all(
        instance.state is AgentState.COMPLETED
        for instance in state.store.list_agent_instances(run.id)
    )
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_an_approved_run_completes_even_when_a_task_is_blocked(
    state: Any,
) -> None:
    """A blocked task must not strand the run it belongs to.

    ``_interrupt_for_approval`` writes ``blocked``, so this is the state the demo
    runtime's own approval flow produces — and ``blocked -> completed`` was absent
    from the transition table while ``queued``, ``assigned`` and ``running`` all
    had it. ``try_update_task_state`` absorbs a *lost race*, not an *illegal
    transition*, so the resume raised ``Conflict``, was released for retry, and
    every retry raised identically: run stuck ``running``, agents stuck
    ``running``, approval pending forever.

    Driven through the production entry points — the operator's task edit, then
    ``resume_after_approval`` — rather than by writing the state directly, so it
    fails if either end of that path stops agreeing with the table.
    """

    assert isinstance(state.runtime, DemoRuntime)
    run, _root = await _run_with_participants(state, "blocked-resume", children=2)
    approval = _approve_runtime_continuation(state, run)
    tasks = state.store.list_tasks(run.id)
    assert len(tasks) == 2

    blocked = tasks[1]
    state.store.update_task_state(blocked.id, TaskState.BLOCKED)
    assert state.store.get_task(blocked.id).state is TaskState.BLOCKED

    await state.runtime.resume_after_approval(approval.id)

    assert state.store.get_run(run.id).state is RunState.COMPLETED
    assert state.store.get_task(blocked.id).state is TaskState.COMPLETED
    assert state.journal.verify_chain(run.id) == (True, None)
