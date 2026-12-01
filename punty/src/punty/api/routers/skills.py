from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from punty.domain import CommandActor, CommandEnvelope
from punty.errors import Conflict
from punty.hooks.commands import (
    SuspendedCommand,
    replay_command_validation_rejection,
    resume_suspended_command,
    validate_claimed_command,
)
from punty.skills.models import (
    SkillApiInvokeRequest,
    SkillCatalogEntry,
    SkillCatalogSummary,
    SkillCreateRequest,
    SkillDefinitionRecord,
    SkillDeleteResult,
    SkillEvaluationRecord,
    SkillInvocationRecord,
    SkillResolution,
    SkillResolveRequest,
    SkillStateChangeRequest,
    SkillStatus,
    SkillTestRequest,
    SkillVersionCreateRequest,
)
from punty.skills.platform import SkillPlatform
from punty.time import iso_now

router = APIRouter(prefix="/api/v1")


def skill_platform(request: Request) -> SkillPlatform:
    harness = getattr(request.app.state, "harness", None)
    platform = getattr(harness, "skill_platform", None)
    if platform is None:
        raise RuntimeError("Skills platform has not been composed into application state")
    if not isinstance(platform, SkillPlatform):
        raise RuntimeError("application skill_platform has an invalid type")
    return platform


Platform = Annotated[SkillPlatform, Depends(skill_platform)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=256)]


def _fingerprint(request: Any) -> str:
    return hashlib.sha256(request.model_dump_json(exclude_none=False).encode("utf-8")).hexdigest()


def _bind_command_identity(request: Any, scope: str, key: str) -> Any:
    """Derive stable command/correlation identity from the retry boundary."""

    if getattr(request, "correlation_id", None) is not None:
        return request
    digest = hashlib.sha256(f"{scope}\0{key}".encode()).hexdigest()[:32]
    return request.model_copy(update={"correlation_id": f"corr_cmd_{digest}"})


def _cached(
    platform: SkillPlatform,
    scope: str,
    key: str,
    request: Any,
) -> dict[str, Any] | SuspendedCommand | None:
    fingerprint = _fingerprint(request)
    envelope = _command_envelope(scope, key, request)
    state, cached = platform.store.claim_idempotent_command(
        scope,
        key,
        fingerprint,
        envelope.model_dump(mode="json"),
    )
    if state == "claimed":
        return None
    if state == "mismatch":
        raise Conflict("Idempotency-Key was already used with a different Skills command")
    if state == "rejected":
        replay_command_validation_rejection(cached)
    if state == "suspended":
        if cached is None:
            raise Conflict("stored idempotent Skills suspension is invalid")
        return SuspendedCommand(cached)
    if state == "pending":
        raise Conflict("Skills command is already in progress or indeterminate")
    if cached is None:
        raise Conflict("stored idempotent Skills response is invalid")
    return cached


def _command_envelope(scope: str, key: str, request: Any) -> CommandEnvelope:
    fingerprint = _fingerprint(request)
    action = scope.split(":", 1)[0].removeprefix("skill.").replace(".", "_")
    command_digest = hashlib.sha256(f"{scope}\0{key}".encode()).hexdigest()[:32]
    return CommandEnvelope(
        command_id=f"cmd_{command_digest}",
        command_type=f"skill.{action}",
        workspace_id=str(getattr(request, "workspace_id", None) or "_global"),
        actor=CommandActor(type="operator", id="user_local"),
        idempotency_key=key,
        correlation_id=str(
            getattr(request, "correlation_id", None) or f"corr_cmd_{command_digest}"
        ),
        run_id=getattr(request, "run_id", None),
        agent_instance_id=getattr(request, "agent_instance_id", None),
        expected_version=getattr(request, "expected_version", None),
        causation_id=getattr(request, "causation_id", None),
        payload={"request_sha256": fingerprint, "scope": scope},
        submitted_at=iso_now(),
    )


def _remember(
    platform: SkillPlatform,
    scope: str,
    key: str,
    request: Any,
    response: Any,
) -> dict[str, Any]:
    payload = (
        response.model_dump(mode="json") if hasattr(response, "model_dump") else dict(response)
    )
    platform.store.complete_idempotent_command(
        scope,
        key,
        _fingerprint(request),
        payload,
    )
    return payload


async def _execute_command[T](
    platform: SkillPlatform,
    scope: str,
    key: str,
    request: Any,
    operation: Callable[[Any], Awaitable[T]],
) -> dict[str, Any]:
    request = _bind_command_identity(request, scope, key)
    cached = _cached(platform, scope, key, request)
    envelope = _command_envelope(scope, key, request)
    if isinstance(cached, SuspendedCommand):
        await resume_suspended_command(
            platform.store,
            platform.command_hooks,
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
            platform.store,
            platform.command_hooks,
            envelope,
            scope=scope,
            key=key,
            request_sha256=_fingerprint(request),
        )
    response = await operation(request)
    payload = _remember(platform, scope, key, request, response)
    await platform.command_hooks.after_accept(envelope)
    return payload


@router.get("/skills", response_model=list[SkillCatalogSummary])
def list_skills(
    platform: Platform,
    workspace_id: str | None = None,
    run_id: str | None = None,
    status: list[SkillStatus] | None = Query(default=None),
) -> Any:
    return platform.list_skills(workspace_id, run_id, set(status) if status else None)


@router.post("/skills/resolve", response_model=SkillResolution)
async def resolve_skill(
    request: SkillResolveRequest, platform: Platform, idempotency_key: IdempotencyKey
) -> Any:
    scope = f"skill.resolve:{request.workspace_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        platform.resolve,
    )


@router.post("/skills/invoke", status_code=202, response_model=SkillInvocationRecord)
async def invoke_skill(
    request: SkillApiInvokeRequest, platform: Platform, idempotency_key: IdempotencyKey
) -> Any:
    scope = f"skill.invoke:{request.workspace_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        platform.invoke,
    )


@router.post("/skills", status_code=201, response_model=SkillCatalogEntry)
async def create_skill(
    request: SkillCreateRequest, platform: Platform, idempotency_key: IdempotencyKey
) -> Any:
    scope = f"skill.create:{request.workspace_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        platform.create_skill,
    )


@router.get("/skills/{skill_id}", response_model=SkillCatalogEntry)
def get_skill(
    skill_id: str,
    platform: Platform,
    workspace_id: str | None = None,
    run_id: str | None = None,
) -> Any:
    return platform.get_skill(skill_id, workspace_id, run_id)


@router.post("/skills/{skill_id}/versions", status_code=201, response_model=SkillCatalogEntry)
async def create_skill_version(
    skill_id: str,
    request: SkillVersionCreateRequest,
    platform: Platform,
    idempotency_key: IdempotencyKey,
) -> Any:
    scope = f"skill.version.create:{skill_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        lambda current: platform.create_version(skill_id, current),
    )


async def _change_status(
    skill_id: str,
    status: SkillStatus,
    request: SkillStateChangeRequest,
    platform: SkillPlatform,
    idempotency_key: str,
) -> dict[str, Any]:
    scope = f"skill.{status.value}:{skill_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        lambda current: platform.set_status(skill_id, status, current),
    )


@router.post("/skills/{skill_id}/enable", response_model=SkillDefinitionRecord)
async def enable_skill(
    skill_id: str,
    request: SkillStateChangeRequest,
    platform: Platform,
    idempotency_key: IdempotencyKey,
) -> Any:
    return await _change_status(skill_id, SkillStatus.ENABLED, request, platform, idempotency_key)


@router.post("/skills/{skill_id}/disable", response_model=SkillDefinitionRecord)
async def disable_skill(
    skill_id: str,
    request: SkillStateChangeRequest,
    platform: Platform,
    idempotency_key: IdempotencyKey,
) -> Any:
    return await _change_status(skill_id, SkillStatus.DISABLED, request, platform, idempotency_key)


@router.post("/skills/{skill_id}/deprecate", response_model=SkillDefinitionRecord)
async def deprecate_skill(
    skill_id: str,
    request: SkillStateChangeRequest,
    platform: Platform,
    idempotency_key: IdempotencyKey,
) -> Any:
    return await _change_status(
        skill_id, SkillStatus.DEPRECATED, request, platform, idempotency_key
    )


@router.post("/skills/{skill_id}/test", status_code=201, response_model=SkillEvaluationRecord)
async def test_skill(
    skill_id: str,
    request: SkillTestRequest,
    platform: Platform,
    idempotency_key: IdempotencyKey,
) -> Any:
    scope = f"skill.evaluate:{skill_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        lambda current: platform.test_skill(skill_id, current),
    )


@router.delete("/skills/{skill_id}", response_model=SkillDeleteResult)
async def delete_skill(
    skill_id: str,
    request: SkillStateChangeRequest,
    platform: Platform,
    idempotency_key: IdempotencyKey,
) -> Any:
    scope = f"skill.delete:{skill_id}"
    return await _execute_command(
        platform,
        scope,
        idempotency_key,
        request,
        lambda current: platform.delete_skill(skill_id, current),
    )


__all__ = ["router", "skill_platform"]
