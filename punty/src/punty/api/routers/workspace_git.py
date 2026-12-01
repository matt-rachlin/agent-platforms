"""Typed Git workspace commands and backend-authoritative projections."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from punty.api.dependencies import state
from punty.app_state import AppState
from punty.domain import CommandActor, CommandEnvelope, WorkspaceView
from punty.errors import Conflict, PolicyDenied
from punty.hooks.commands import (
    CommandHookLifecycle,
    SuspendedCommand,
    replay_command_validation_rejection,
    resume_suspended_command,
    validate_claimed_command,
)
from punty.hooks.dispatch import dispatch_before, dispatch_observer
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.ids import new_id
from punty.time import iso_now
from punty.workspace.authority import (
    require_active_trusted_workspace,
    require_trusted_workspace,
)
from punty.workspace.git import (
    GitReadError,
    GitReadTimeout,
    GitReadUnavailable,
    WorkspaceGitDiffView,
    WorkspaceGitStatusView,
    read_diff,
    read_status,
)
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitBranchCleanupRequest,
    GitBranchCleanupResult,
    GitCommitRequest,
    GitCommitResult,
    GitHostedRemoteCreateRequest,
    GitIntegrationAbortRequest,
    GitIntegrationContinueRequest,
    GitIntegrationCreateRequest,
    GitIntegrationPromoteRequest,
    GitIntegrationVerifyRequest,
    GitIntegrationView,
    GitRecoveryView,
    GitRemoteConfigureRequest,
    GitRemoteFetchRequest,
    GitRemoteFetchResult,
    GitRemotePushRequest,
    GitRemotePushResult,
    GitRemoteView,
    GitRepositoryCreateRequest,
    GitRepositoryView,
    GitWorktreeAllocateRequest,
    GitWorktreeLockRequest,
    GitWorktreeMoveRequest,
    GitWorktreePruneRequest,
    GitWorktreePruneResult,
    GitWorktreeReleaseRequest,
    GitWorktreeRemoveRequest,
    GitWorktreeRepairRequest,
    GitWorktreeUnlockRequest,
    GitWorktreeView,
)
from punty.workspace.git_service import GitWorkspaceService

router = APIRouter(prefix="/api/v1")


def _workspace_root(app: AppState, workspace_id: str) -> tuple[WorkspaceView, Path]:
    workspace = require_trusted_workspace(
        app.store,
        workspace_id,
        operation="Git workspace inspection",
    )
    root = app.workspace.authorize_workspace_root(Path(workspace.root_path))
    return workspace, root


def _translate_git_error(exc: GitReadError) -> HTTPException:
    if isinstance(exc, GitReadUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, GitReadTimeout):
        return HTTPException(status_code=504, detail=str(exc))
    return HTTPException(status_code=409, detail=str(exc))


def _service(app: AppState) -> GitWorkspaceService:
    """Return the application-wide Git authority singleton."""

    return app.git


def _operator() -> GitActor:
    return GitActor(role=GitActorRole.OPERATOR, actor_id="user_local")


def _require_authenticated_remote_operator(app: AppState) -> None:
    if not app.settings.auth_required:
        raise PolicyDenied("network Git operations require authenticated operator confirmation")


def _git_call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except GitReadError as exc:
        raise _translate_git_error(exc) from exc


def _git_command_envelope(
    command_type: str,
    workspace_id: str,
    body: Any,
) -> CommandEnvelope:
    key = str(body.idempotency_key)
    request_json = body.model_dump_json(exclude={"idempotency_key"}, exclude_none=False)
    fingerprint = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
    digest = hashlib.sha256(f"{command_type}\0{workspace_id}\0{key}".encode()).hexdigest()
    command_id = f"cmd_{digest[:32]}"
    return CommandEnvelope(
        command_id=command_id,
        command_type=command_type,
        workspace_id=workspace_id,
        actor=CommandActor(type="operator", id="user_local"),
        idempotency_key=key,
        correlation_id=f"corr_{digest[:32]}",
        run_id=getattr(body, "run_id", None),
        task_id=getattr(body, "task_id", None),
        agent_instance_id=getattr(body, "agent_instance_id", None),
        expected_version=getattr(body, "expected_version", None),
        payload={"request_sha256": fingerprint},
        submitted_at=iso_now(),
    )


async def _run_git_command[T](
    app: AppState,
    command_type: str,
    workspace_id: str,
    body: Any,
    operation: Callable[[], Awaitable[T]],
    *,
    replay_operation: Callable[[], Awaitable[T]] | None = None,
) -> T:
    require_active_trusted_workspace(
        app.store,
        workspace_id,
        operation="Git command",
    )
    envelope = _git_command_envelope(command_type, workspace_id, body)
    request_sha256 = str(envelope.payload["request_sha256"])
    scope = f"{command_type}:{workspace_id}"
    state, _cached = app.store.claim_idempotent_command(
        scope,
        envelope.idempotency_key,
        request_sha256,
        envelope.model_dump(mode="json"),
    )
    if state == "mismatch":
        raise Conflict("idempotency key was already used for a different Git command")
    if state == "rejected":
        replay_command_validation_rejection(_cached)
    lifecycle = CommandHookLifecycle(app.hooks)
    if state == "suspended":
        if _cached is None:
            raise Conflict("stored idempotent Git suspension is invalid")
        await resume_suspended_command(
            app.store,
            lifecycle,
            envelope,
            SuspendedCommand(_cached),
            scope=scope,
            key=envelope.idempotency_key,
            request_sha256=request_sha256,
        )
    if state == "pending":
        raise Conflict("Git command is already in progress or indeterminate")
    if state == "completed":
        # The Git authority service owns typed result reconstruction and independently
        # validates this same key/request tuple. Re-enter only that idempotent readback;
        # lifecycle Hooks remain exact-once at the outer command claim.
        return await (replay_operation or operation)()
    if state == "claimed":
        await validate_claimed_command(
            app.store,
            lifecycle,
            envelope,
            scope=scope,
            key=envelope.idempotency_key,
            request_sha256=request_sha256,
        )
    result = await operation()
    if hasattr(result, "model_dump"):
        response = result.model_dump(mode="json")
    elif isinstance(result, dict):
        response = result
    else:
        raise TypeError("Git command results must be typed models or mappings")
    app.store.complete_idempotent_command(
        scope,
        envelope.idempotency_key,
        request_sha256,
        response,
    )
    await lifecycle.after_accept(envelope)
    return result


async def _dispatch_git_hook(
    app: AppState,
    lifecycle_point: LifecyclePoint,
    *,
    workspace_id: str,
    payload: dict[str, object],
    run_id: str | None = None,
) -> None:
    context = HookInvocationContext(
        workspace_id=workspace_id,
        run_id=run_id,
        payload=payload,
        actor_type="operator",
        actor_id="user_local",
        correlation_id=new_id("corr"),
    )
    if ".before_" in lifecycle_point.value:
        await dispatch_before(app.hooks, lifecycle_point, context)
    else:
        await dispatch_observer(app.hooks, lifecycle_point, context)


@router.get(
    "/workspaces/{workspace_id}/git/status",
    response_model=WorkspaceGitStatusView,
)
def workspace_git_status(
    workspace_id: str,
    app: AppState = Depends(state),
) -> WorkspaceGitStatusView:
    workspace, root = _workspace_root(app, workspace_id)
    try:
        return read_status(
            root,
            workspace_id=workspace.id,
            workspace_state=workspace.state,
        )
    except GitReadError as exc:
        raise _translate_git_error(exc) from exc


@router.get(
    "/workspaces/{workspace_id}/git/diff",
    response_model=WorkspaceGitDiffView,
)
def workspace_git_diff(
    workspace_id: str,
    staged: bool = False,
    path: str | None = Query(default=None, min_length=1, max_length=4096),
    context_lines: int = Query(default=3, ge=0, le=20),
    app: AppState = Depends(state),
) -> WorkspaceGitDiffView:
    workspace, root = _workspace_root(app, workspace_id)
    try:
        return read_diff(
            root,
            workspace_id=workspace.id,
            workspace_state=workspace.state,
            staged=staged,
            path=path,
            context_lines=context_lines,
        )
    except GitReadError as exc:
        raise _translate_git_error(exc) from exc


@router.post(
    "/workspaces/{workspace_id}/repositories",
    response_model=GitRepositoryView,
    status_code=status.HTTP_201_CREATED,
)
async def create_workspace_repository(
    workspace_id: str,
    body: GitRepositoryCreateRequest,
    app: AppState = Depends(state),
) -> GitRepositoryView:
    return await _run_git_command(
        app,
        "git.register_repository",
        workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).register_workspace(workspace_id, body, actor=_operator()),
        ),
    )


@router.get("/repositories/{repository_id}", response_model=GitRepositoryView)
def get_repository(
    repository_id: str,
    app: AppState = Depends(state),
) -> GitRepositoryView:
    return _service(app).get_repository(repository_id)


@router.get(
    "/workspaces/{workspace_id}/repository",
    response_model=GitRepositoryView,
)
def get_workspace_repository(
    workspace_id: str,
    app: AppState = Depends(state),
) -> GitRepositoryView:
    return _service(app).get_workspace_repository(workspace_id)


@router.get(
    "/repositories/{repository_id}/status",
    response_model=WorkspaceGitStatusView,
)
def repository_status(
    repository_id: str,
    app: AppState = Depends(state),
) -> WorkspaceGitStatusView:
    return _git_call(lambda: _service(app).status(repository_id))


@router.get(
    "/repositories/{repository_id}/remotes",
    response_model=list[GitRemoteView],
)
def list_repository_remotes(
    repository_id: str,
    app: AppState = Depends(state),
) -> list[GitRemoteView]:
    return _git_call(lambda: _service(app).list_remotes(repository_id))


@router.post(
    "/repositories/{repository_id}/remotes",
    response_model=GitRepositoryView,
)
async def configure_repository_remote(
    repository_id: str,
    body: GitRemoteConfigureRequest,
    app: AppState = Depends(state),
) -> GitRepositoryView:
    repository = _service(app).get_repository(repository_id)
    return await _run_git_command(
        app,
        "git.configure_remote",
        repository.workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).configure_remote(repository_id, body, actor=_operator()),
        ),
    )


@router.post(
    "/repositories/{repository_id}/hosted-remotes",
    response_model=GitRepositoryView,
)
async def create_hosted_repository_remote(
    repository_id: str,
    body: GitHostedRemoteCreateRequest,
    app: AppState = Depends(state),
) -> GitRepositoryView:
    repository = _service(app).get_repository(repository_id)
    return await _run_git_command(
        app,
        "git.create_remote",
        repository.workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).create_hosted_remote(repository_id, body, actor=_operator()),
        ),
    )


@router.post(
    "/workspaces/{workspace_id}/git/fetch",
    response_model=GitRemoteFetchResult,
)
async def fetch_workspace_remote(
    workspace_id: str,
    body: GitRemoteFetchRequest,
    app: AppState = Depends(state),
) -> GitRemoteFetchResult:
    _require_authenticated_remote_operator(app)
    repository = _service(app).get_workspace_repository(workspace_id)

    async def service_fetch() -> GitRemoteFetchResult:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).fetch_remote(repository.id, body, actor=_operator()),
        )

    return await _run_git_command(
        app,
        "git.fetch",
        workspace_id,
        body,
        service_fetch,
    )


@router.post(
    "/workspaces/{workspace_id}/git/push",
    response_model=GitRemotePushResult,
)
async def push_workspace_remote(
    workspace_id: str,
    body: GitRemotePushRequest,
    app: AppState = Depends(state),
) -> GitRemotePushResult:
    _require_authenticated_remote_operator(app)
    repository = _service(app).get_workspace_repository(workspace_id)
    payload: dict[str, object] = {
        "repository_id": repository.id,
        "remote_name": body.remote_name,
        "source_commit": body.source_commit.lower(),
        "target_ref": body.target_ref,
        "visibility": repository.remote_visibility.value,
    }

    async def service_push() -> GitRemotePushResult:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).push_remote(repository.id, body, actor=_operator()),
        )

    async def push_with_domain_hooks() -> GitRemotePushResult:
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_BEFORE_PUSH,
            workspace_id=workspace_id,
            payload=payload,
        )
        result = await service_push()
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_AFTER_PUSH,
            workspace_id=workspace_id,
            payload={
                **payload,
                "operation_id": result.operation_id,
                "pushed_commit": result.pushed_commit,
            },
        )
        return result

    return await _run_git_command(
        app,
        "git.push",
        workspace_id,
        body,
        push_with_domain_hooks,
        replay_operation=service_push,
    )


@router.post(
    "/repositories/{repository_id}/agent-worktrees",
    response_model=GitWorktreeView,
    status_code=status.HTTP_201_CREATED,
)
async def allocate_agent_worktree(
    repository_id: str,
    body: GitWorktreeAllocateRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    repository = _service(app).get_repository(repository_id)
    return await _run_git_command(
        app,
        "git.allocate_worktree",
        repository.workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).allocate_worktree(repository_id, body, actor=_operator()),
        ),
    )


@router.get(
    "/repositories/{repository_id}/worktrees",
    response_model=list[GitWorktreeView],
)
def list_repository_worktrees(
    repository_id: str,
    app: AppState = Depends(state),
) -> list[GitWorktreeView]:
    return _service(app).list_worktrees(repository_id)


@router.get("/worktrees/{worktree_id}", response_model=GitWorktreeView)
def get_worktree(
    worktree_id: str,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    return _service(app).get_worktree(worktree_id)


@router.post("/worktrees/{worktree_id}/lock", response_model=GitWorktreeView)
async def lock_worktree(
    worktree_id: str,
    body: GitWorktreeLockRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    worktree = _service(app).get_worktree(worktree_id)
    return await _run_git_command(
        app,
        "git.lock_worktree",
        worktree.workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).lock_worktree(worktree_id, body, actor=_operator()),
        ),
    )


@router.post("/worktrees/{worktree_id}/unlock", response_model=GitWorktreeView)
async def unlock_worktree(
    worktree_id: str,
    body: GitWorktreeUnlockRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    worktree = _service(app).get_worktree(worktree_id)

    async def service_unlock() -> GitWorktreeView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).unlock_worktree(worktree_id, body, actor=_operator()),
        )

    return await _run_git_command(
        app,
        "git.unlock_worktree",
        worktree.workspace_id,
        body,
        service_unlock,
        replay_operation=service_unlock,
    )


@router.post("/worktrees/{worktree_id}/release", response_model=GitWorktreeView)
async def release_worktree(
    worktree_id: str,
    body: GitWorktreeReleaseRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    worktree = _service(app).get_worktree(worktree_id)
    return await _run_git_command(
        app,
        "git.release_worktree",
        worktree.workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).release_worktree(worktree_id, body, actor=_operator()),
        ),
    )


@router.post("/worktrees/{worktree_id}/move", response_model=GitWorktreeView)
async def move_worktree(
    worktree_id: str,
    body: GitWorktreeMoveRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    worktree = _service(app).get_worktree(worktree_id)

    async def service_move() -> GitWorktreeView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).move_worktree(worktree_id, body, actor=_operator()),
        )

    return await _run_git_command(
        app,
        "git.move_worktree",
        worktree.workspace_id,
        body,
        service_move,
        replay_operation=service_move,
    )


@router.post("/worktrees/{worktree_id}/remove", response_model=GitWorktreeView)
async def remove_worktree(
    worktree_id: str,
    body: GitWorktreeRemoveRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    worktree = _service(app).get_worktree(worktree_id)

    async def service_remove() -> GitWorktreeView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).remove_worktree(worktree_id, body, actor=_operator()),
        )

    return await _run_git_command(
        app,
        "git.remove_worktree",
        worktree.workspace_id,
        body,
        service_remove,
        replay_operation=service_remove,
    )


@router.post("/worktrees/{worktree_id}/repair", response_model=GitWorktreeView)
async def repair_worktree(
    worktree_id: str,
    body: GitWorktreeRepairRequest,
    app: AppState = Depends(state),
) -> GitWorktreeView:
    worktree = _service(app).get_worktree(worktree_id)

    async def service_repair() -> GitWorktreeView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).repair_worktree(worktree_id, body, actor=_operator()),
        )

    return await _run_git_command(
        app,
        "git.repair_worktree",
        worktree.workspace_id,
        body,
        service_repair,
        replay_operation=service_repair,
    )


@router.post(
    "/worktrees/{worktree_id}/branch-cleanup",
    response_model=GitBranchCleanupResult,
)
async def cleanup_worktree_branch(
    worktree_id: str,
    body: GitBranchCleanupRequest,
    app: AppState = Depends(state),
) -> GitBranchCleanupResult:
    worktree = _service(app).get_worktree(worktree_id)

    async def service_cleanup() -> GitBranchCleanupResult:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).cleanup_worktree_branch(
                worktree_id,
                body,
                actor=_operator(),
            ),
        )

    return await _run_git_command(
        app,
        "git.cleanup_worktree_branch",
        worktree.workspace_id,
        body,
        service_cleanup,
        replay_operation=service_cleanup,
    )


@router.post(
    "/repositories/{repository_id}/worktrees/prune",
    response_model=GitWorktreePruneResult,
)
async def prune_repository_worktrees(
    repository_id: str,
    body: GitWorktreePruneRequest,
    app: AppState = Depends(state),
) -> GitWorktreePruneResult:
    repository = _service(app).get_repository(repository_id)

    async def service_prune() -> GitWorktreePruneResult:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).prune_worktrees(repository_id, body, actor=_operator()),
        )

    return await _run_git_command(
        app,
        "git.prune_worktrees",
        repository.workspace_id,
        body,
        service_prune,
        replay_operation=service_prune,
    )


@router.post("/worktrees/{worktree_id}/commit", response_model=GitCommitResult)
async def commit_worktree(
    worktree_id: str,
    body: GitCommitRequest,
    app: AppState = Depends(state),
) -> GitCommitResult:
    worktree = _service(app).get_worktree(worktree_id)

    async def service_commit() -> GitCommitResult:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).commit_worktree(worktree_id, body, actor=_operator()),
        )

    async def operation() -> GitCommitResult:
        payload: dict[str, object] = {
            "worktree_id": worktree.id,
            "subject_bytes": len(body.subject.encode("utf-8")),
            "path_count": len(body.paths),
            "evidence_ref_count": len(body.evidence_refs),
        }
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_BEFORE_COMMIT,
            workspace_id=worktree.workspace_id,
            run_id=worktree.run_id,
            payload=payload,
        )
        result = await service_commit()
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_AFTER_COMMIT,
            workspace_id=worktree.workspace_id,
            run_id=worktree.run_id,
            payload={**payload, "commit_recorded": bool(result.commit)},
        )
        return result

    return await _run_git_command(
        app,
        "git.commit_worktree",
        worktree.workspace_id,
        body,
        operation,
        replay_operation=service_commit,
    )


@router.post(
    "/repositories/{repository_id}/integrations",
    response_model=GitIntegrationView,
    status_code=status.HTTP_201_CREATED,
)
async def create_integration(
    repository_id: str,
    body: GitIntegrationCreateRequest,
    app: AppState = Depends(state),
) -> GitIntegrationView:
    repository = _service(app).get_repository(repository_id)

    async def service_create() -> GitIntegrationView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).create_integration(repository_id, body, actor=_operator()),
        )

    async def operation() -> GitIntegrationView:
        payload: dict[str, object] = {
            "repository_id": repository_id,
            "source_ref_count": len(body.source_refs),
            "evidence_ref_count": len(body.evidence_refs),
        }
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_BEFORE_INTEGRATE,
            workspace_id=repository.workspace_id,
            run_id=body.run_id,
            payload=payload,
        )
        result = await service_create()
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_AFTER_INTEGRATE,
            workspace_id=repository.workspace_id,
            run_id=result.run_id,
            payload={**payload, "integration_id": result.id, "state": result.state.value},
        )
        return result

    return await _run_git_command(
        app,
        "git.create_integration",
        repository.workspace_id,
        body,
        operation,
        replay_operation=service_create,
    )


@router.get(
    "/repositories/{repository_id}/integrations",
    response_model=list[GitIntegrationView],
)
def list_integrations(
    repository_id: str,
    app: AppState = Depends(state),
) -> list[GitIntegrationView]:
    return _service(app).list_integrations(repository_id)


@router.get("/integrations/{integration_id}", response_model=GitIntegrationView)
def get_integration(
    integration_id: str,
    app: AppState = Depends(state),
) -> GitIntegrationView:
    return _service(app).get_integration(integration_id)


@router.post("/integrations/{integration_id}/continue", response_model=GitIntegrationView)
async def continue_integration(
    integration_id: str,
    body: GitIntegrationContinueRequest,
    app: AppState = Depends(state),
) -> GitIntegrationView:
    before = _service(app).get_integration(integration_id)

    async def service_continue() -> GitIntegrationView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).continue_integration(integration_id, body, actor=_operator()),
        )

    async def operation() -> GitIntegrationView:
        payload: dict[str, object] = {
            "integration_id": integration_id,
            "state": before.state.value,
            "evidence_ref_count": len(body.evidence_refs),
        }
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_BEFORE_INTEGRATE,
            workspace_id=before.workspace_id,
            run_id=before.run_id,
            payload=payload,
        )
        result = await service_continue()
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_AFTER_INTEGRATE,
            workspace_id=result.workspace_id,
            run_id=result.run_id,
            payload={**payload, "state": result.state.value},
        )
        return result

    return await _run_git_command(
        app,
        "git.continue_integration",
        before.workspace_id,
        body,
        operation,
        replay_operation=service_continue,
    )


@router.post("/integrations/{integration_id}/abort", response_model=GitIntegrationView)
async def abort_integration(
    integration_id: str,
    body: GitIntegrationAbortRequest,
    app: AppState = Depends(state),
) -> GitIntegrationView:
    integration = _service(app).get_integration(integration_id)
    return await _run_git_command(
        app,
        "git.abort_integration",
        integration.workspace_id,
        body,
        lambda: asyncio.to_thread(
            _git_call,
            lambda: _service(app).abort_integration(integration_id, body, actor=_operator()),
        ),
    )


@router.post("/integrations/{integration_id}/verify", response_model=GitIntegrationView)
async def verify_integration(
    integration_id: str,
    body: GitIntegrationVerifyRequest,
    app: AppState = Depends(state),
) -> GitIntegrationView:
    before = _service(app).get_integration(integration_id)

    async def service_verify() -> GitIntegrationView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).verify_integration(integration_id, body, actor=_operator()),
        )

    async def operation() -> GitIntegrationView:
        payload: dict[str, object] = {
            "integration_id": integration_id,
            "expected_commit_recorded": bool(body.expected_commit),
            "operation": "verify",
            "evidence_ref_count": len(body.evidence_refs),
        }
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_BEFORE_INTEGRATE,
            workspace_id=before.workspace_id,
            run_id=before.run_id,
            payload=payload,
        )
        result = await service_verify()
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_AFTER_INTEGRATE,
            workspace_id=result.workspace_id,
            run_id=result.run_id,
            payload={**payload, "state": result.state.value},
        )
        return result

    return await _run_git_command(
        app,
        "git.verify_integration",
        before.workspace_id,
        body,
        operation,
        replay_operation=service_verify,
    )


@router.post("/integrations/{integration_id}/promote", response_model=GitIntegrationView)
async def promote_integration(
    integration_id: str,
    body: GitIntegrationPromoteRequest,
    app: AppState = Depends(state),
) -> GitIntegrationView:
    before = _service(app).get_integration(integration_id)

    async def service_promote() -> GitIntegrationView:
        return await asyncio.to_thread(
            _git_call,
            lambda: _service(app).promote_integration(integration_id, body, actor=_operator()),
        )

    async def operation() -> GitIntegrationView:
        payload: dict[str, object] = {
            "integration_id": integration_id,
            "expected_commit_recorded": bool(body.expected_commit),
            "operation": "promote",
            "target_branch_recorded": body.target_branch is not None,
        }
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_BEFORE_INTEGRATE,
            workspace_id=before.workspace_id,
            run_id=before.run_id,
            payload=payload,
        )
        result = await service_promote()
        await _dispatch_git_hook(
            app,
            LifecyclePoint.GIT_AFTER_INTEGRATE,
            workspace_id=result.workspace_id,
            run_id=result.run_id,
            payload={**payload, "state": result.state.value},
        )
        return result

    return await _run_git_command(
        app,
        "git.promote_integration",
        before.workspace_id,
        body,
        operation,
        replay_operation=service_promote,
    )


@router.post(
    "/repositories/{repository_id}/recover",
    response_model=GitRecoveryView,
)
def recover_repository(
    repository_id: str,
    app: AppState = Depends(state),
) -> GitRecoveryView:
    return _git_call(lambda: _service(app).recover(repository_id, actor=_operator()))


__all__ = ["router"]
