"""Current workspace authority checks for every executable platform boundary."""

from __future__ import annotations

from typing import Protocol

from punty.domain import (
    WorkspaceState,
    WorkspaceTrustState,
    WorkspaceView,
)
from punty.errors import PolicyDenied


class WorkspaceAuthorityStore(Protocol):
    def get_workspace(self, workspace_id: str) -> WorkspaceView: ...


def require_trusted_workspace(
    store: WorkspaceAuthorityStore,
    workspace_id: str,
    *,
    operation: str,
) -> WorkspaceView:
    """Resolve current trust for a read-only workspace authority boundary.

    Archived workspaces intentionally retain operator-visible read projections. Trust
    revocation still removes access to workspace content, while archive state is handled
    by the stronger execution/mutation helper below.
    """

    workspace = store.get_workspace(workspace_id)
    if workspace.trust_state is not WorkspaceTrustState.TRUSTED:
        raise PolicyDenied(f"{operation} requires current workspace trust")
    return workspace


def require_active_trusted_workspace(
    store: WorkspaceAuthorityStore,
    workspace_id: str,
    *,
    operation: str,
) -> WorkspaceView:
    """Resolve live workspace authority instead of trusting a stale child record.

    Runs, agents, approvals, Git repositories, and execution envelopes can outlive a
    trust decision.  Every boundary that may read workspace content or start work
    must therefore re-read the workspace immediately before acting.
    """

    workspace = require_trusted_workspace(
        store,
        workspace_id,
        operation=operation,
    )
    if workspace.state is not WorkspaceState.ACTIVE:
        raise PolicyDenied(f"{operation} is unavailable for archived workspaces")
    return workspace
