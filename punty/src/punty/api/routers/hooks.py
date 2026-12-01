from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from punty.api.dependencies import state
from punty.app_state import AppState
from punty.domain import CommandActor, CommandEnvelope
from punty.errors import Conflict, PolicyDenied
from punty.hooks.commands import (
    CommandAuthorityUnavailable,
    CommandHookLifecycle,
    SuspendedCommand,
    replay_command_validation_rejection,
    resume_suspended_command,
    validate_claimed_command,
)
from punty.hooks.models import (
    HookInvocationContext,
    HookManifest,
    HookScope,
    HookSimulationRequest,
    HookStateChangeRequest,
    HookStatus,
    LifecyclePoint,
)
from punty.hooks.service import HookService
from punty.time import iso_now
from punty.workspace.authority import (
    require_active_trusted_workspace,
    require_trusted_workspace,
)

router = APIRouter(prefix="/api/v1")
IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=8, max_length=256),
]


def _service(app: AppState) -> HookService:
    service = getattr(app, "hooks", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Hook service is unavailable")
    return cast(HookService, service)


def _fingerprint(request: Any) -> str:
    return hashlib.sha256(request.model_dump_json(exclude_none=False).encode("utf-8")).hexdigest()


def _cached(
    app: AppState,
    scope: str,
    key: str,
    request: Any,
    *,
    expected_version: int | None = None,
    envelope: CommandEnvelope | None = None,
) -> dict[str, Any] | SuspendedCommand | None:
    fingerprint = _fingerprint(request)
    envelope = envelope or _command_envelope(
        app,
        scope,
        key,
        request,
        expected_version=expected_version,
    )
    state, cached = app.store.claim_idempotent_command(
        scope,
        key,
        fingerprint,
        envelope.model_dump(mode="json"),
    )
    if state == "claimed":
        return None
    if state == "mismatch":
        raise Conflict("Idempotency-Key was already used with a different Hook command")
    if state == "rejected":
        replay_command_validation_rejection(cached)
    if state == "suspended":
        if cached is None:
            raise Conflict("stored idempotent Hook suspension is invalid")
        return SuspendedCommand(cached)
    if state == "pending":
        raise Conflict("Hook command is already in progress or indeterminate")
    if cached is None:
        raise Conflict("stored idempotent Hook response is invalid")
    return cached


def _command_envelope(
    app: AppState,
    scope: str,
    key: str,
    request: Any,
    *,
    expected_version: int | None = None,
) -> CommandEnvelope:
    fingerprint = _fingerprint(request)
    context = getattr(request, "context", request)
    workspace_id = getattr(context, "workspace_id", None)
    if workspace_id is None and scope.startswith("hook.create:"):
        candidate = scope.split(":", 1)[1]
        workspace_id = None if candidate == "global" else candidate
    if workspace_id is None:
        identifiers = [part for part in scope.split(":")[1:] if part.startswith("hook_")]
        if identifiers:
            _hook_scope, workspace_id = _service(app).repository.get_binding(identifiers[0])
    action = scope.split(":", 1)[0].removeprefix("hook.").replace(".", "_")
    command_type = f"hook.{action}"
    if workspace_id is None:
        raise CommandAuthorityUnavailable(command_type)
    digest = hashlib.sha256(f"{scope}\0{key}".encode()).hexdigest()[:32]
    return CommandEnvelope(
        command_id=f"cmd_{digest}",
        command_type=command_type,
        workspace_id=workspace_id,
        actor=CommandActor(type="operator", id="user_local"),
        idempotency_key=key,
        correlation_id=f"corr_cmd_{digest}",
        run_id=getattr(context, "run_id", None),
        task_id=getattr(context, "task_id", None),
        agent_instance_id=getattr(context, "agent_instance_id", None),
        expected_version=(
            expected_version
            if expected_version is not None
            else getattr(request, "expected_revision", None)
        ),
        payload={"request_sha256": fingerprint, "scope": scope},
        submitted_at=iso_now(),
    )


def _remember(
    app: AppState,
    scope: str,
    key: str,
    request: Any,
    response: Any,
) -> dict[str, Any]:
    payload = (
        response.model_dump(mode="json") if hasattr(response, "model_dump") else dict(response)
    )
    app.store.complete_idempotent_command(
        scope,
        key,
        _fingerprint(request),
        payload,
    )
    return payload


async def _execute_command(
    app: AppState,
    scope: str,
    key: str,
    request: Any,
    operation: Callable[[], Awaitable[Any]],
    *,
    expected_version: int | None = None,
) -> dict[str, Any]:
    envelope = _command_envelope(
        app,
        scope,
        key,
        request,
        expected_version=expected_version,
    )
    require_active_trusted_workspace(
        app.store,
        envelope.workspace_id,
        operation="Hook command",
    )
    cached = _cached(
        app,
        scope,
        key,
        request,
        expected_version=expected_version,
        envelope=envelope,
    )
    lifecycle = CommandHookLifecycle(_service(app))
    if isinstance(cached, SuspendedCommand):
        require_active_trusted_workspace(
            app.store,
            envelope.workspace_id,
            operation="Hook command resume",
        )
        await resume_suspended_command(
            app.store,
            lifecycle,
            envelope,
            cached,
            scope=scope,
            key=key,
            request_sha256=_fingerprint(request),
        )
    elif cached is not None:
        return cached
    else:
        await validate_claimed_command(
            app.store,
            lifecycle,
            envelope,
            scope=scope,
            key=key,
            request_sha256=_fingerprint(request),
        )
    require_active_trusted_workspace(
        app.store,
        envelope.workspace_id,
        operation="Hook command execution",
    )
    response = await operation()
    payload = _remember(app, scope, key, request, response)
    await lifecycle.after_accept(envelope)
    return payload


@router.get("/hooks")
def list_hooks(
    workspace_id: str | None = None,
    lifecycle_point: LifecyclePoint | None = None,
    include_disabled: bool = True,
    app: AppState = Depends(state),
) -> Any:
    if workspace_id is not None:
        require_trusted_workspace(
            app.store,
            workspace_id,
            operation="Hook catalog inspection",
        )
    return _service(app).repository.list(
        workspace_id=workspace_id,
        lifecycle_point=lifecycle_point,
        include_disabled=include_disabled,
    )


@router.post("/hooks", status_code=201)
async def create_hook(
    body: HookManifest,
    idempotency_key: IdempotencyKey,
    workspace_id: str | None = Query(default=None),
    app: AppState = Depends(state),
) -> Any:
    scope = f"hook.create:{workspace_id or 'global'}"
    return await _execute_command(
        app,
        scope,
        idempotency_key,
        body,
        lambda: _service(app).register(
            body.model_dump(mode="json"),
            workspace_id=workspace_id,
        ),
    )


@router.get("/hooks/{hook_id}")
def get_hook(hook_id: str, app: AppState = Depends(state)) -> Any:
    repository = _service(app).repository
    scope, workspace_id = repository.get_binding(hook_id)
    if scope is HookScope.WORKSPACE:
        if workspace_id is None:
            raise Conflict("Workspace Hook has no workspace authority binding")
        require_trusted_workspace(
            app.store,
            workspace_id,
            operation="Hook definition inspection",
        )
    return repository.get(hook_id)


@router.post("/hooks/{hook_id}/versions", status_code=201)
async def create_hook_version(
    hook_id: str,
    body: HookManifest,
    idempotency_key: IdempotencyKey,
    expected_revision: int = Query(ge=1),
    app: AppState = Depends(state),
) -> Any:
    scope = f"hook.version.create:{hook_id}:{expected_revision}"
    return await _execute_command(
        app,
        scope,
        idempotency_key,
        body,
        lambda: _service(app).add_version(
            hook_id,
            body.model_dump(mode="json"),
            expected_revision=expected_revision,
        ),
        expected_version=expected_revision,
    )


async def _set_status(
    hook_id: str,
    status: HookStatus,
    request: HookStateChangeRequest,
    idempotency_key: str,
    app: AppState,
) -> Any:
    scope = f"hook.{status.value}:{hook_id}"
    return await _execute_command(
        app,
        scope,
        idempotency_key,
        request,
        lambda: _service(app).set_status(
            hook_id,
            status,
            expected_revision=request.expected_revision,
        ),
    )


@router.post("/hooks/{hook_id}/enable")
async def enable_hook(
    hook_id: str,
    request: HookStateChangeRequest,
    idempotency_key: IdempotencyKey,
    app: AppState = Depends(state),
) -> Any:
    return await _set_status(
        hook_id,
        HookStatus.ENABLED,
        request,
        idempotency_key,
        app,
    )


@router.post("/hooks/{hook_id}/disable")
async def disable_hook(
    hook_id: str,
    request: HookStateChangeRequest,
    idempotency_key: IdempotencyKey,
    app: AppState = Depends(state),
) -> Any:
    return await _set_status(
        hook_id,
        HookStatus.DISABLED,
        request,
        idempotency_key,
        app,
    )


@router.delete("/hooks/{hook_id}")
async def deprecate_hook(
    hook_id: str,
    request: HookStateChangeRequest,
    idempotency_key: IdempotencyKey,
    app: AppState = Depends(state),
) -> Any:
    return await _set_status(
        hook_id,
        HookStatus.DEPRECATED,
        request,
        idempotency_key,
        app,
    )


@router.post("/hooks/{hook_id}/test")
async def test_hook(
    hook_id: str,
    context: HookInvocationContext,
    idempotency_key: IdempotencyKey,
    app: AppState = Depends(state),
) -> Any:
    scope = f"hook.test:{hook_id}:{context.workspace_id}"
    service = _service(app)
    hook_scope, bound_workspace_id = service.repository.get_binding(hook_id)
    if hook_scope is HookScope.WORKSPACE:
        if bound_workspace_id is None:
            raise Conflict("Workspace Hook has no workspace authority binding")
        require_active_trusted_workspace(
            app.store,
            bound_workspace_id,
            operation="stored Hook test",
        )
        if bound_workspace_id != context.workspace_id:
            raise PolicyDenied("stored Hook belongs to another workspace")
    return await _execute_command(
        app,
        scope,
        idempotency_key,
        context,
        lambda: service.simulate_record(service.repository.get(hook_id), context),
    )


@router.post("/hooks/simulate")
async def simulate_hook(
    body: HookSimulationRequest,
    idempotency_key: IdempotencyKey,
    app: AppState = Depends(state),
) -> Any:
    scope = f"hook.simulate:{body.context.workspace_id}"
    return await _execute_command(
        app,
        scope,
        idempotency_key,
        body,
        lambda: _service(app).simulate(
            body.manifest.model_dump(mode="json"),
            body.context,
        ),
    )


@router.get("/workspaces/{workspace_id}/hook-invocations")
def list_hook_invocations(
    workspace_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    app: AppState = Depends(state),
) -> Any:
    require_trusted_workspace(
        app.store,
        workspace_id,
        operation="Hook invocation inspection",
    )
    return _service(app).repository.list_invocations(workspace_id=workspace_id, limit=limit)


__all__ = ["router"]
