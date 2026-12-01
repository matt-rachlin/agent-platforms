from __future__ import annotations

from pathlib import Path

import pytest

from punty.api.routers.core import list_files
from punty.domain import (
    RunCreate,
    WorkspaceCreate,
    WorkspaceTrustDecision,
    WorkspaceTrustState,
)
from punty.errors import PolicyDenied


@pytest.mark.asyncio
async def test_existing_content_is_inert_until_operator_trust(state, tmp_path: Path) -> None:
    project = tmp_path / "existing-project"
    project.mkdir()
    (project / "project.toml").write_text("[project]\nname = 'untrusted'\n")

    workspace = await state.control.create_workspace(
        WorkspaceCreate(name="existing", root_path=str(project))
    )

    assert workspace.trust_state is WorkspaceTrustState.PENDING
    assert workspace.trust_evidence["requires_confirmation"] is True
    workspace_events = [
        event
        for event in state.store.read_events_from()
        if event.workspace_id == workspace.id and event.run_id is None
    ]
    assert [event.event_kind for event in workspace_events] == [
        "workspace.created",
        "workspace.trust_requested",
    ]
    with pytest.raises(PolicyDenied):
        list_files(workspace.id, ".", state)
    with pytest.raises(ValueError, match="until workspace trust is granted"):
        await state.control.create_run(workspace.id, RunCreate(title="must not start"))

    trusted = await state.control.decide_workspace_trust(
        workspace.id,
        WorkspaceTrustDecision(
            decision="trust",
            reason="operator reviewed the selected path",
            evidence_refs=["review:workspace-path"],
        ),
    )

    assert trusted.trust_state is WorkspaceTrustState.TRUSTED
    assert {entry["path"] for entry in list_files(workspace.id, ".", state)} == {"project.toml"}
    assert [event.event_kind for event in state.store.read_events_from()][-2:] == [
        "workspace.trust_granted",
        "git.repository_initialized",
    ]
    assert state.git.records.get_workspace_repository(workspace.id) is not None


def test_startup_does_not_baseline_legacy_migration_default_trust(state, tmp_path: Path) -> None:
    root = tmp_path / "legacy-default-trust"
    root.mkdir()
    (root / "unreviewed.txt").write_text("do not baseline\n", encoding="utf-8")
    workspace = state.store.create_workspace(
        "legacy",
        str(root),
        trust_evidence={},
    )

    state.control.ensure_trusted_git_repositories()

    assert state.git.records.get_workspace_repository(workspace.id) is None
    assert not (root / ".git").exists()


def test_workspace_scoped_approval_does_not_require_a_run(sqlite_store) -> None:
    workspace = sqlite_store.create_workspace("approval", "/tmp/approval")

    approval = sqlite_store.create_approval(
        workspace.id,
        None,
        "workspace_trust",
        "Trust selected workspace",
        "The path contains existing files.",
        {"root": "/tmp/approval"},
        continuation_kind="hook",
        continuation_id="hookinv_test",
    )

    assert approval.run_id is None
    assert approval.continuation_kind == "hook"
    assert approval.continuation_id == "hookinv_test"
