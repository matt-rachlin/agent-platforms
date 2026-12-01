"""An operator cancel that lands mid-resume must not be erased.

``resume_thread`` writes ``RunState.RUNNING`` and had no terminal-state guard of
its own. Its only check lived in the caller (``resume_after_approval``) and is
separated from the write by three offloaded store reads and a checkpoint read, so
a cancellation landing inside that window was silently overwritten and the run was
resurrected out of a terminal state -- ``run.resumed`` and eventually
``run.completed`` appended *after* ``run.cancelled``, with a hash chain that still
verified.

The window is driven deterministically: the resume is parked at the checkpoint
read with an ``asyncio.Event``, the operator cancel runs the real
``ControlService.cancel_run`` path to completion while it is parked, and only then
is the resume released. No sleeps, no hoped-for thread interleaving.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langgraph", reason="requires the 'agents' optional dependency group")

from punty.domain import RunCreate, WorkspaceCreate  # noqa: E402
from punty.runtime.checkpoints import CheckpointBackend  # noqa: E402
from punty.runtime.plan import default_team_plan  # noqa: E402

RESUME_TIMEOUT_S = 90.0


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
    """Drive a run to ``interrupted`` with exactly one pending runtime approval."""

    state.runtime.planner = lambda run, goal: default_team_plan(run, goal)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="resume-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title="resume race"))
    run = state.store.update_run_model_profile(run.id, run.model_profile, "fake:demo-reasoning")
    await state.runtime.process_message(run.id, "Build the execution broker.", "execute")
    assert state.store.get_run(run.id).state.value == "interrupted"
    approvals = state.store.list_approvals(run_id=run.id)
    assert len(approvals) == 1
    return run, approvals[0]


def _park_the_resume(
    monkeypatch: pytest.MonkeyPatch, parked: asyncio.Event, release: asyncio.Event
) -> None:
    """Hold the next checkpoint read -- the last await before the RUNNING write."""

    original = CheckpointBackend.latest_checkpoint_id
    armed = True

    async def latest_checkpoint_id(self: CheckpointBackend, run_id: str, namespace: Any = None):
        nonlocal armed
        checkpoint_id = await original(self, run_id, namespace)
        if armed:
            armed = False
            parked.set()
            await release.wait()
        return checkpoint_id

    monkeypatch.setattr(CheckpointBackend, "latest_checkpoint_id", latest_checkpoint_id)


def _kinds(state, run_id: str) -> list[str]:
    return [event.event_kind for event in state.journal.list(run_id, limit=10_000)]


async def test_a_cancel_landing_inside_the_resume_window_is_not_erased(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, approval = await _interrupted_run(graph_state)
    # Approve at the store so the resume is ours to time, rather than one the control
    # service kicks off as a side effect of the decision.
    graph_state.store.decide_approval(approval.id, True, "approved", "once")

    parked, release = asyncio.Event(), asyncio.Event()
    _park_the_resume(monkeypatch, parked, release)

    resume = asyncio.create_task(graph_state.runtime.resume_after_approval(approval.id))
    await asyncio.wait_for(parked.wait(), RESUME_TIMEOUT_S)

    # The operator cancels through the real control-plane path while the resume is
    # inside its window. This is the whole race: the resume has already passed its
    # caller's terminal check.
    await asyncio.wait_for(graph_state.control.cancel_run(run.id), RESUME_TIMEOUT_S)
    assert graph_state.store.get_run(run.id).state.value == "cancelled"

    release.set()
    # Abandoning deliberately means returning, not raising: a resume that loses this
    # race is an expected outcome, not an error the operator has to interpret.
    await asyncio.wait_for(resume, RESUME_TIMEOUT_S)

    assert graph_state.store.get_run(run.id).state.value == "cancelled"

    kinds = _kinds(graph_state, run.id)
    cancelled_at = kinds.index("run.cancelled")
    # Nothing may resurrect or re-narrate the run after its terminal event.
    for kind in ("run.resumed", "graph.resumed", "run.completed", "checkpoint.restored"):
        assert kind not in kinds[cancelled_at:], f"{kind} appended after run.cancelled"
    assert graph_state.journal.verify_chain(run.id) == (True, None)


async def test_the_resume_still_works_when_nothing_cancels_it(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard must refuse the race, not the ordinary resume.

    Without this, a compare-and-set that refused *every* write would satisfy the
    test above and quietly break the only path it protects.
    """

    run, approval = await _interrupted_run(graph_state)
    graph_state.store.decide_approval(approval.id, True, "approved", "once")

    parked, release = asyncio.Event(), asyncio.Event()
    _park_the_resume(monkeypatch, parked, release)

    resume = asyncio.create_task(graph_state.runtime.resume_after_approval(approval.id))
    await asyncio.wait_for(parked.wait(), RESUME_TIMEOUT_S)
    release.set()
    await asyncio.wait_for(resume, RESUME_TIMEOUT_S)

    assert graph_state.store.get_run(run.id).state.value == "completed"
    kinds = _kinds(graph_state, run.id)
    assert "run.resumed" in kinds
    assert "checkpoint.restored" in kinds
    assert graph_state.journal.verify_chain(run.id) == (True, None)
