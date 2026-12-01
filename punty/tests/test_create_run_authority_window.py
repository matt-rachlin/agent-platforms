"""Workspace authority is re-checked after the run.before_start hook, not before it.

``ControlService.create_run`` read the workspace, checked that it was neither
archived nor untrusted, and then dispatched ``RUN_BEFORE_START`` before inserting the
run. That lifecycle point is *not* in ``OBSERVER_LIFECYCLE_POINTS``, so the dispatch
takes the governed path and is awaited to completion; with any ``run.before_start``
hook bound it runs a hook command, which is a multi-second window. An operator who
archived the workspace or revoked its trust inside that window still got a run
created in it, because ``SqlStore.create_run`` resolves the workspace for *existence*
and re-validates neither state nor trust.

``punty.workspace.authority`` already states the rule this violated -- "Runs, agents,
approvals, Git repositories, and execution envelopes can outlive a trust decision.
Every boundary that may read workspace content or start work must therefore re-read
the workspace immediately before acting" -- and ``send_message`` obeys it. Starting a
run did not.

Scope, stated plainly: the re-check narrows the window to the offloaded read's own
resume latency. It does not close it, because the check and the ``INSERT`` are still
separate transactions. Closing it needs the validation inside ``SqlStore.create_run``,
which is a store-layer change and is recorded as a cross-track request rather than
implied by this test.

The window is driven through ``_dispatch_hooks`` -- the seam the finding names, and
the exact call whose duration is the window -- rather than by a sleep, so the
interleaving is a fact of the test.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from punty.domain import (
    RunCreate,
    WorkspaceCreate,
    WorkspaceState,
    WorkspaceTrustState,
)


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


def _during_the_hook_window(state: Any, monkeypatch: pytest.MonkeyPatch, action: Any) -> None:
    """Run ``action`` inside ``create_run``'s ``RUN_BEFORE_START`` dispatch."""

    real_dispatch = state.control._dispatch_hooks
    fired = False

    async def dispatching(point: Any, **kwargs: Any) -> Any:
        nonlocal fired
        result = await real_dispatch(point, **kwargs)
        if not fired and point.value == "run.before_start":
            fired = True
            action()
        return result

    monkeypatch.setattr(state.control, "_dispatch_hooks", dispatching)


@pytest.mark.asyncio
async def test_a_run_is_refused_when_the_workspace_is_archived_during_the_hook(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = graph_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="archived-mid-start"))

    _during_the_hook_window(
        state,
        monkeypatch,
        lambda: state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED),
    )

    with pytest.raises(ValueError, match="archived workspace"):
        await state.control.create_run(workspace.id, RunCreate(title="too late"))

    assert state.store.list_runs(workspace.id) == []


@pytest.mark.asyncio
async def test_a_run_is_refused_when_trust_is_revoked_during_the_hook(
    graph_state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = graph_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="untrusted-mid-start"))

    def revoke_now() -> None:
        # The store write rather than ``control.decide_workspace_trust``: the hook
        # seam is synchronous, and what matters here is that the row moved, not which
        # caller moved it.
        state.store.update_workspace_trust(
            workspace.id,
            WorkspaceTrustState.BLOCKED,
            {"reason": "operator revoked it mid-start", "actor": "user_local"},
        )

    _during_the_hook_window(state, monkeypatch, revoke_now)

    with pytest.raises(ValueError, match="workspace trust"):
        await state.control.create_run(workspace.id, RunCreate(title="too late"))

    assert state.store.list_runs(workspace.id) == []


@pytest.mark.asyncio
async def test_a_run_is_still_created_when_nothing_changes_during_the_hook(
    graph_state: Any,
) -> None:
    """Without this, both tests above are satisfied by a create_run that never creates."""

    state = graph_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="normal-start"))

    run = await state.control.create_run(workspace.id, RunCreate(title="fine"))

    assert [r.id for r in state.store.list_runs(workspace.id)] == [run.id]
    assert "run.created" in [e.event_kind for e in state.journal.list(run.id, limit=100)]
