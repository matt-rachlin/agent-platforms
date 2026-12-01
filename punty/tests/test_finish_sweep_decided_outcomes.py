"""The end-of-run sweep must not overwrite an outcome decided while it ran.

``_finish_hook`` resolves whatever the plan left behind: any task or agent
instance still short of a terminal state is swept to ``completed`` so a finished
run never reports a participant as still working. It decided which ones to sweep
from a list snapshot taken *before* the loop and applied the writes *after* it,
with awaits in between.

That is now a live defect in both directions. Before the store enforced the
lifecycle tables it silently rewrote a cancellation as a completion. Now the
store refuses that edge, so the same race raises ``Conflict`` out of the finish
node instead -- which ``_invoke_graph`` turns into an interrupted run and a
re-raised error, failing a run that actually succeeded.

The interleaving is driven, not hoped for: the concurrent writer runs inside the
seam between the snapshot and the writes, so the snapshot is stale by
construction on every execution. Nothing here sleeps or races threads.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langgraph", reason="requires the 'agents' optional dependency group")

import punty.runtime.graph_runtime as graph_runtime  # noqa: E402
from punty.domain import (  # noqa: E402
    AgentState,
    RunCreate,
    TaskState,
    WorkspaceCreate,
)
from punty.runtime.plan import default_team_plan  # noqa: E402

TIMEOUT_S = 90.0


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


async def _interrupted_run(state):
    state.runtime.planner = lambda run, goal: default_team_plan(run, goal)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="sweep-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title="finish sweep"))
    run = state.store.update_run_model_profile(run.id, run.model_profile, "fake:demo-reasoning")
    await state.runtime.process_message(run.id, "Build the execution broker.", "execute")
    assert state.store.get_run(run.id).state.value == "interrupted"
    approvals = state.store.list_approvals(run_id=run.id)
    assert len(approvals) == 1
    return run, approvals[0]


def _decide_between_snapshot_and_write(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reader: str,
    nth: int,
    writer,
) -> None:
    """Run ``writer`` in the gap the finish sweep leaves open.

    ``_finish_hook`` reads its participants with ``await offload(self.store.<reader>,
    ...)`` and writes them afterwards. Wrapping that offload lets another authority
    commit its decision after the snapshot is taken and before the first write --
    which is exactly the interleaving the awaits inside the loop permit, made
    deterministic.
    """

    original = graph_runtime.offload
    seen = 0

    async def offload(fn, *args: Any, **kwargs: Any):
        nonlocal seen
        result = await original(fn, *args, **kwargs)
        if getattr(fn, "__name__", "") == reader:
            seen += 1
            if seen == nth:
                await writer()
        return result

    monkeypatch.setattr(graph_runtime, "offload", offload)


async def test_a_task_cancelled_mid_sweep_keeps_its_cancellation(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, approval = await _interrupted_run(graph_state)

    # A task the plan did not dispatch: exactly what the sweep exists to resolve, and
    # therefore the only kind it actually writes.
    stray = graph_state.store.create_task(
        run.id,
        "operator follow-up",
        "Left behind by the plan.",
        len(graph_state.store.list_tasks(run.id)) + 1,
    )
    assert stray.state is TaskState.QUEUED

    async def operator_cancels_it() -> None:
        await graph_state.control.update_task(stray.id, {"state": "cancelled"})

    _decide_between_snapshot_and_write(
        monkeypatch, reader="list_tasks", nth=1, writer=operator_cancels_it
    )

    graph_state.store.decide_approval(approval.id, True, "approved", "once")
    # No Conflict may escape: the run really did finish, and losing a sweep race is
    # not a reason to report it as interrupted.
    await graph_state.runtime.resume_after_approval(approval.id)

    assert graph_state.store.get_task(stray.id).state is TaskState.CANCELLED
    completions = [
        event
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "task.completed" and event.aggregate.id == stray.id
    ]
    assert completions == [], "the sweep announced a completion the store refused"
    assert graph_state.store.get_run(run.id).state.value == "completed"
    assert graph_state.journal.verify_chain(run.id) == (True, None)


async def test_an_agent_cancelled_mid_sweep_keeps_its_cancellation(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, approval = await _interrupted_run(graph_state)
    root = next(
        instance
        for instance in graph_state.store.list_agent_instances(run.id)
        if instance.parent_agent_instance_id is None
    )

    async def the_cancel_unwind_reaches_it() -> None:
        # Exactly what ``run_termination.resolve_run_participants`` writes when the
        # control plane unwinds a run.
        graph_state.store.update_agent_state(root.id, AgentState.CANCELLED)

    # The agent snapshot is the finish node's, not ``resume_thread``'s: the resume
    # lists instances first, so the sweep's read is the second one.
    _decide_between_snapshot_and_write(
        monkeypatch, reader="list_agent_instances", nth=2, writer=the_cancel_unwind_reaches_it
    )

    graph_state.store.decide_approval(approval.id, True, "approved", "once")
    await graph_state.runtime.resume_after_approval(approval.id)

    assert graph_state.store.get_agent_instance(root.id).state is AgentState.CANCELLED
    completions = [
        event
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "agent.instance_completed" and event.aggregate.id == root.id
    ]
    assert completions == [], "the sweep announced a completion the store refused"
    assert graph_state.journal.verify_chain(run.id) == (True, None)
