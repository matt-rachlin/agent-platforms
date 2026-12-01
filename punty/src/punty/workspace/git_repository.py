"""SQL-backed repository for Git workspace authority records.

The integration migration owns table creation.  This module deliberately uses only
the public :class:`~punty.store.base.SqlStore` transaction, execute, fetch,
and JSON helpers so SQLite and PostgreSQL retain one behavioral implementation.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from punty.errors import Conflict, NotFound
from punty.ids import new_id
from punty.store.base import SqlStore, loads
from punty.time import iso_now
from punty.workspace.git_models import (
    GitCleanupState,
    GitIntegrationState,
    GitIntegrationView,
    GitOperationState,
    GitOperationView,
    GitRemoteVisibility,
    GitRepositoryStatus,
    GitRepositoryView,
    GitTrustState,
    GitWorktreeState,
    GitWorktreeView,
)


class GitWorkspaceRepository:
    """Authority persistence over the integration-owned Git tables."""

    def __init__(self, store: SqlStore) -> None:
        self.store = store

    @staticmethod
    def _repository(row: Mapping[str, Any]) -> GitRepositoryView:
        return GitRepositoryView(
            id=str(row["id"]),
            workspace_id=str(row["workspace_id"]),
            canonical_root=str(row["canonical_root"]),
            common_git_dir=str(row["common_git_dir"]),
            default_branch=str(row["default_branch"]),
            head_commit=None if row["head_commit"] is None else str(row["head_commit"]),
            remote_name=None if row["remote_name"] is None else str(row["remote_name"]),
            remote_url=None if row["remote_url"] is None else str(row["remote_url"]),
            remote_visibility=GitRemoteVisibility(str(row["remote_visibility"])),
            trust_state=GitTrustState(str(row["trust_state"])),
            status=GitRepositoryStatus(str(row["status"])),
            provenance=dict(loads(row["provenance_json"], {})),
            version=int(row["version"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _worktree(row: Mapping[str, Any]) -> GitWorktreeView:
        return GitWorktreeView(
            id=str(row["id"]),
            repository_id=str(row["repository_id"]),
            workspace_id=str(row["workspace_id"]),
            run_id=None if row["run_id"] is None else str(row["run_id"]),
            agent_instance_id=(
                None if row["agent_instance_id"] is None else str(row["agent_instance_id"])
            ),
            task_id=None if row["task_id"] is None else str(row["task_id"]),
            path=str(row["path"]),
            branch=str(row["branch"]),
            base_commit=str(row["base_commit"]),
            current_commit=str(row["current_commit"]),
            state=GitWorktreeState(str(row["state"])),
            writable=bool(row["writable"]),
            lease_expires_at=(
                None if row["lease_expires_at"] is None else str(row["lease_expires_at"])
            ),
            lock_reason=None if row["lock_reason"] is None else str(row["lock_reason"]),
            sandbox_ref=None if row["sandbox_ref"] is None else str(row["sandbox_ref"]),
            cleanup_state=GitCleanupState(str(row["cleanup_state"])),
            version=int(row["version"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _integration(row: Mapping[str, Any]) -> GitIntegrationView:
        return GitIntegrationView(
            id=str(row["id"]),
            repository_id=str(row["repository_id"]),
            workspace_id=str(row["workspace_id"]),
            run_id=None if row["run_id"] is None else str(row["run_id"]),
            base_commit=str(row["base_commit"]),
            source_refs=list(loads(row["source_refs_json"], [])),
            merge_order=[str(item) for item in loads(row["merge_order_json"], [])],
            state=GitIntegrationState(str(row["state"])),
            conflict_refs=dict(loads(row["conflict_refs_json"], {})),
            evidence_refs=[str(item) for item in loads(row["evidence_refs_json"], [])],
            integrated_commit=(
                None if row["integrated_commit"] is None else str(row["integrated_commit"])
            ),
            gate_result=dict(loads(row["gate_result_json"], {})),
            promotion_target=(
                None if row["promotion_target"] is None else str(row["promotion_target"])
            ),
            promotion_commit=(
                None if row["promotion_commit"] is None else str(row["promotion_commit"])
            ),
            version=int(row["version"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _operation(row: Mapping[str, Any]) -> GitOperationView:
        return GitOperationView(
            id=str(row["id"]),
            repository_id=str(row["repository_id"]),
            worktree_id=None if row["worktree_id"] is None else str(row["worktree_id"]),
            integration_id=(None if row["integration_id"] is None else str(row["integration_id"])),
            operation=str(row["operation"]),
            state=GitOperationState(str(row["state"])),
            idempotency_key=str(row["idempotency_key"]),
            request=dict(loads(row["request_json"], {})),
            result=dict(loads(row["result_json"], {})),
            error=None if row["error"] is None else str(row["error"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def create_repository(
        self,
        *,
        repository_id: str,
        workspace_id: str,
        canonical_root: str,
        common_git_dir: str,
        default_branch: str,
        head_commit: str | None,
        remote_name: str | None,
        remote_url: str | None,
        remote_visibility: GitRemoteVisibility,
        trust_state: GitTrustState,
        status: GitRepositoryStatus,
        provenance: dict[str, Any],
    ) -> GitRepositoryView:
        now = iso_now()
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                """INSERT INTO git_repositories(
                       id,workspace_id,canonical_root,common_git_dir,default_branch,head_commit,
                       remote_name,remote_url,remote_visibility,trust_state,status,provenance_json,
                       version,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    repository_id,
                    workspace_id,
                    canonical_root,
                    common_git_dir,
                    default_branch,
                    head_commit,
                    remote_name,
                    remote_url,
                    remote_visibility.value,
                    trust_state.value,
                    status.value,
                    self.store.json_param(provenance),
                    1,
                    now,
                    now,
                ),
            )
        return self.get_repository(repository_id)

    def get_repository(self, repository_id: str) -> GitRepositoryView:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM git_repositories WHERE id=?", (repository_id,)
            )
        if row is None:
            raise NotFound("Git repository", repository_id)
        return self._repository(row)

    def get_workspace_repository(self, workspace_id: str) -> GitRepositoryView | None:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM git_repositories WHERE workspace_id=?", (workspace_id,)
            )
        return None if row is None else self._repository(row)

    def list_repositories(self) -> list[GitRepositoryView]:
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection, "SELECT * FROM git_repositories ORDER BY created_at,id"
            )
        return [self._repository(row) for row in rows]

    def update_repository(
        self,
        repository_id: str,
        *,
        expected_version: int,
        canonical_root: str,
        common_git_dir: str,
        default_branch: str,
        head_commit: str | None,
        remote_name: str | None,
        remote_url: str | None,
        remote_visibility: GitRemoteVisibility,
        trust_state: GitTrustState,
        status: GitRepositoryStatus,
        provenance: dict[str, Any],
    ) -> GitRepositoryView:
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE git_repositories SET
                       canonical_root=?,common_git_dir=?,default_branch=?,head_commit=?,
                       remote_name=?,remote_url=?,remote_visibility=?,trust_state=?,status=?,
                       provenance_json=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (
                    canonical_root,
                    common_git_dir,
                    default_branch,
                    head_commit,
                    remote_name,
                    remote_url,
                    remote_visibility.value,
                    trust_state.value,
                    status.value,
                    self.store.json_param(provenance),
                    iso_now(),
                    repository_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("Git repository was updated concurrently")
        return self.get_repository(repository_id)

    def create_worktree(
        self,
        *,
        worktree_id: str,
        repository_id: str,
        workspace_id: str,
        run_id: str | None,
        agent_instance_id: str | None,
        task_id: str | None,
        path: str,
        branch: str,
        base_commit: str,
        current_commit: str,
        state: GitWorktreeState,
        writable: bool,
        lease_expires_at: str | None,
        lock_reason: str | None,
        sandbox_ref: str | None,
        cleanup_state: GitCleanupState,
    ) -> GitWorktreeView:
        now = iso_now()
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                """INSERT INTO git_worktrees(
                       id,repository_id,workspace_id,run_id,agent_instance_id,task_id,path,branch,
                       base_commit,current_commit,state,writable,lease_expires_at,lock_reason,
                       sandbox_ref,cleanup_state,version,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    worktree_id,
                    repository_id,
                    workspace_id,
                    run_id,
                    agent_instance_id,
                    task_id,
                    path,
                    branch,
                    base_commit,
                    current_commit,
                    state.value,
                    writable,
                    lease_expires_at,
                    lock_reason,
                    sandbox_ref,
                    cleanup_state.value,
                    1,
                    now,
                    now,
                ),
            )
        return self.get_worktree(worktree_id)

    def get_worktree(self, worktree_id: str) -> GitWorktreeView:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM git_worktrees WHERE id=?", (worktree_id,)
            )
        if row is None:
            raise NotFound("Git worktree", worktree_id)
        return self._worktree(row)

    def list_worktrees(self, repository_id: str) -> list[GitWorktreeView]:
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                "SELECT * FROM git_worktrees WHERE repository_id=? ORDER BY created_at,id",
                (repository_id,),
            )
        return [self._worktree(row) for row in rows]

    def update_worktree(
        self,
        worktree_id: str,
        *,
        expected_version: int,
        current_commit: str,
        state: GitWorktreeState,
        lease_expires_at: str | None,
        lock_reason: str | None,
        sandbox_ref: str | None,
        cleanup_state: GitCleanupState,
    ) -> GitWorktreeView:
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE git_worktrees SET current_commit=?,state=?,lease_expires_at=?,
                       lock_reason=?,sandbox_ref=?,cleanup_state=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (
                    current_commit,
                    state.value,
                    lease_expires_at,
                    lock_reason,
                    sandbox_ref,
                    cleanup_state.value,
                    iso_now(),
                    worktree_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("Git worktree was updated concurrently")
        return self.get_worktree(worktree_id)

    def relocate_worktree(
        self,
        worktree_id: str,
        *,
        expected_version: int,
        path: str,
        current_commit: str,
        state: GitWorktreeState,
        lease_expires_at: str | None,
        lock_reason: str | None,
        sandbox_ref: str | None,
        cleanup_state: GitCleanupState,
    ) -> GitWorktreeView:
        """Persist one verified linked-worktree relocation with optimistic concurrency."""

        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE git_worktrees SET path=?,current_commit=?,state=?,lease_expires_at=?,
                       lock_reason=?,sandbox_ref=?,cleanup_state=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (
                    path,
                    current_commit,
                    state.value,
                    lease_expires_at,
                    lock_reason,
                    sandbox_ref,
                    cleanup_state.value,
                    iso_now(),
                    worktree_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("Git worktree was updated concurrently")
        return self.get_worktree(worktree_id)

    def create_integration(
        self,
        *,
        integration_id: str,
        repository_id: str,
        workspace_id: str,
        run_id: str | None,
        base_commit: str,
        source_refs: list[dict[str, Any]],
        merge_order: list[str],
        state: GitIntegrationState,
        conflict_refs: dict[str, Any],
        evidence_refs: list[str],
        integrated_commit: str | None,
        gate_result: dict[str, Any],
        promotion_target: str | None,
        promotion_commit: str | None,
    ) -> GitIntegrationView:
        now = iso_now()
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                """INSERT INTO git_integrations(
                       id,repository_id,workspace_id,run_id,base_commit,source_refs_json,
                       merge_order_json,state,conflict_refs_json,evidence_refs_json,
                       integrated_commit,gate_result_json,promotion_target,promotion_commit,
                       version,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    integration_id,
                    repository_id,
                    workspace_id,
                    run_id,
                    base_commit,
                    self.store.json_param(source_refs),
                    self.store.json_param(merge_order),
                    state.value,
                    self.store.json_param(conflict_refs),
                    self.store.json_param(evidence_refs),
                    integrated_commit,
                    self.store.json_param(gate_result),
                    promotion_target,
                    promotion_commit,
                    1,
                    now,
                    now,
                ),
            )
        return self.get_integration(integration_id)

    def get_integration(self, integration_id: str) -> GitIntegrationView:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM git_integrations WHERE id=?", (integration_id,)
            )
        if row is None:
            raise NotFound("Git integration", integration_id)
        return self._integration(row)

    def list_integrations(self, repository_id: str) -> list[GitIntegrationView]:
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                "SELECT * FROM git_integrations WHERE repository_id=? ORDER BY created_at,id",
                (repository_id,),
            )
        return [self._integration(row) for row in rows]

    def update_integration(
        self,
        integration_id: str,
        *,
        expected_version: int,
        source_refs: list[dict[str, Any]],
        merge_order: list[str],
        state: GitIntegrationState,
        conflict_refs: dict[str, Any],
        evidence_refs: list[str],
        integrated_commit: str | None,
        gate_result: dict[str, Any],
        promotion_target: str | None,
        promotion_commit: str | None,
    ) -> GitIntegrationView:
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE git_integrations SET source_refs_json=?,merge_order_json=?,state=?,
                       conflict_refs_json=?,evidence_refs_json=?,integrated_commit=?,
                       gate_result_json=?,promotion_target=?,promotion_commit=?,
                       version=version+1,updated_at=? WHERE id=? AND version=?""",
                (
                    self.store.json_param(source_refs),
                    self.store.json_param(merge_order),
                    state.value,
                    self.store.json_param(conflict_refs),
                    self.store.json_param(evidence_refs),
                    integrated_commit,
                    self.store.json_param(gate_result),
                    promotion_target,
                    promotion_commit,
                    iso_now(),
                    integration_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("Git integration was updated concurrently")
        return self.get_integration(integration_id)

    def begin_operation(
        self,
        *,
        repository_id: str,
        operation: str,
        idempotency_key: str,
        request: dict[str, Any],
        worktree_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[GitOperationView, bool]:
        with self.store.transaction() as connection:
            existing = self.store.fetchone(
                connection,
                "SELECT * FROM git_operations WHERE idempotency_key=?",
                (idempotency_key,),
            )
            if existing is not None:
                view = self._operation(existing)
                if (
                    view.repository_id != repository_id
                    or view.operation != operation
                    or view.request != request
                ):
                    raise Conflict("idempotency key was already used for a different Git command")
                return view, False
            now = iso_now()
            operation_id = new_id("gitop")
            self.store.execute(
                connection,
                """INSERT INTO git_operations(
                       id,repository_id,worktree_id,integration_id,operation,state,
                       idempotency_key,request_json,result_json,error,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    operation_id,
                    repository_id,
                    worktree_id,
                    integration_id,
                    operation,
                    GitOperationState.RUNNING.value,
                    idempotency_key,
                    self.store.json_param(request),
                    self.store.json_param({}),
                    None,
                    now,
                    now,
                ),
            )
        return self.get_operation(operation_id), True

    def get_operation(self, operation_id: str) -> GitOperationView:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM git_operations WHERE id=?", (operation_id,)
            )
        if row is None:
            raise NotFound("Git operation", operation_id)
        return self._operation(row)

    def complete_operation(self, operation_id: str, result: dict[str, Any]) -> GitOperationView:
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                """UPDATE git_operations SET state=?,result_json=?,error=NULL,updated_at=?
                   WHERE id=?""",
                (
                    GitOperationState.COMPLETED.value,
                    self.store.json_param(result),
                    iso_now(),
                    operation_id,
                ),
            )
        return self.get_operation(operation_id)

    def fail_operation(
        self, operation_id: str, error: str, *, recovery_required: bool
    ) -> GitOperationView:
        state = (
            GitOperationState.RECOVERY_REQUIRED if recovery_required else GitOperationState.FAILED
        )
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                "UPDATE git_operations SET state=?,error=?,updated_at=? WHERE id=?",
                (state.value, error[:2000], iso_now(), operation_id),
            )
        return self.get_operation(operation_id)

    def list_recoverable_operations(self, repository_id: str) -> list[GitOperationView]:
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                """SELECT * FROM git_operations WHERE repository_id=? AND state IN (?,?)
                   ORDER BY created_at,id""",
                (
                    repository_id,
                    GitOperationState.RUNNING.value,
                    GitOperationState.RECOVERY_REQUIRED.value,
                ),
            )
        return [self._operation(row) for row in rows]


__all__ = ["GitWorkspaceRepository"]
