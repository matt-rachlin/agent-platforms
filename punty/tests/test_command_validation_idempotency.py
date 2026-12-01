from __future__ import annotations

import asyncio
from typing import Any

import pytest

from punty.api.routers.hooks import _execute_command as execute_hook_command
from punty.api.routers.skills import _execute_command as execute_skill_command
from punty.api.routers.workspace_git import _run_git_command as execute_git_command
from punty.domain import ApprovalState, WorkspaceState, WorkspaceTrustState
from punty.errors import Conflict, PolicyDenied
from punty.hooks import (
    BuiltinHookExecutor,
    CommandApprovalSuspended,
    CommandHookLifecycle,
    CommandValidationRejected,
    HookCompiler,
    HookRepository,
    HookResult,
    HookService,
)
from punty.hooks.models import (
    HookDispatchResult,
    HookInvocationContext,
    HookManifest,
    HookStatus,
    LifecyclePoint,
)
from punty.skills.models import SkillResolveRequest
from punty.workspace.git_models import GitCommitRequest


class ValidationGate:
    def __init__(self, decision: str = "continue") -> None:
        self.decision = decision
        self.calls = 0

    async def dispatch(
        self,
        lifecycle_point: LifecyclePoint,
        _context: HookInvocationContext,
        *,
        recursion_depth: int = 0,
    ) -> HookDispatchResult:
        del recursion_depth
        if lifecycle_point is LifecyclePoint.COMMAND_BEFORE_VALIDATE:
            self.calls += 1
            return HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision=self.decision,
            )
        return HookDispatchResult(lifecycle_point=lifecycle_point)


@pytest.mark.asyncio
async def test_skill_approval_suspends_and_same_key_resumes_without_duplicate_work(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace(
        "command approval rejection",
        "/tmp/command-approval-rejection",
    )
    prior_hook_calls = 0
    validation_calls = 0
    later_hook_calls = 0

    def prior_validation(_context: HookInvocationContext) -> HookResult:
        nonlocal prior_hook_calls
        prior_hook_calls += 1
        return HookResult()

    def require_approval(_context: HookInvocationContext) -> HookResult:
        nonlocal validation_calls
        validation_calls += 1
        return HookResult(decision="approval_required")

    def later_validation(_context: HookInvocationContext) -> HookResult:
        nonlocal later_hook_calls
        later_hook_calls += 1
        return HookResult()

    builtin = BuiltinHookExecutor()
    builtin.register("command-prior", prior_validation)
    builtin.register("command-approval", require_approval)
    builtin.register("command-later", later_validation)
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=builtin,
    )
    await hooks.register(
        {
            "hook_id": "hook_command_prior_validation",
            "name": "command-prior-validation",
            "title": "Command prior validation",
            "version": "1.0.0",
            "lifecycle_point": "command.before_validate",
            "kind": "validator",
            "scope": "system",
            "status": "enabled",
            "priority": 5,
            "execution": {
                "mode": "builtin",
                "handler_ref": "command-prior",
                "synchronous": True,
            },
            "failure_policy": "fail_closed",
        }
    )
    await hooks.register(
        {
            "hook_id": "hook_command_approval_suspend",
            "name": "command-approval-suspend",
            "title": "Command approval suspend",
            "version": "1.0.0",
            "lifecycle_point": "command.before_validate",
            "kind": "validator",
            "scope": "system",
            "status": "enabled",
            "priority": 10,
            "execution": {
                "mode": "builtin",
                "handler_ref": "command-approval",
                "synchronous": True,
            },
            "failure_policy": "fail_closed",
        }
    )
    await hooks.register(
        {
            "hook_id": "hook_command_later_validation",
            "name": "command-later-validation",
            "title": "Command later validation",
            "version": "1.0.0",
            "lifecycle_point": "command.before_validate",
            "kind": "validator",
            "scope": "system",
            "status": "enabled",
            "priority": 20,
            "execution": {
                "mode": "builtin",
                "handler_ref": "command-later",
                "synchronous": True,
            },
            "failure_policy": "fail_closed",
        }
    )
    await state.hub.drain_observers()
    state.skill_platform.command_hooks = CommandHookLifecycle(hooks)
    approvals_before = len(state.store.list_approvals())
    request = SkillResolveRequest(
        workspace_id=workspace.id,
        command_text="COMMAND_VALIDATION_CONTENT_SENTINEL",
    )
    scope = f"skill.resolve:{workspace.id}"
    operation_calls = 0
    operation_entered = asyncio.Event()
    operation_release = asyncio.Event()

    async def operation(_request: SkillResolveRequest) -> dict[str, bool]:
        nonlocal operation_calls
        operation_calls += 1
        operation_entered.set()
        await operation_release.wait()
        return {"accepted": True}

    suspensions: list[CommandApprovalSuspended] = []
    for _ in range(2):
        with pytest.raises(CommandApprovalSuspended) as caught:
            await execute_skill_command(
                state.skill_platform,
                scope,
                "skill-validation-terminal",
                request,
                operation,
            )
        suspensions.append(caught.value)

    assert operation_calls == 0
    assert prior_hook_calls == 1
    assert validation_calls == 1
    assert later_hook_calls == 0
    assert suspensions[0].extra == suspensions[1].extra
    assert suspensions[0].extra is not None
    assert suspensions[0].extra["cause_code"] == "hook_approval_required"
    approval_id = str(suspensions[0].extra["approval_id"])
    approval = state.store.get_approval(approval_id)
    approval_invocation = hooks.repository.get_invocation(approval.continuation_id or "")
    approval_event = next(
        event
        for event in state.store.read_events_from()
        if event.event_kind == "approval.requested" and event.aggregate.id == approval_id
    )
    assert approval.title == "Approve one-time command: skill.resolve"
    assert approval.summary == (
        "Approve this exact command request after reviewing its Hook evidence."
    )
    assert approval.details["command_type"] == "skill.resolve"
    assert approval.details["command_id"] == approval_invocation.input["payload"]["command_id"]
    assert approval.details["workspace_id"] == workspace.id
    assert approval.details["actor_type"] == "operator"
    assert approval.details["actor_id"] == "user_local"
    assert approval.details["approval_scope"] == "once"
    assert approval.details["approval_duration"] == "single_command_execution"
    request_sha256 = str(approval.details["request_sha256"])
    assert len(request_sha256) == 64
    assert set(request_sha256) <= set("0123456789abcdef")
    assert approval_invocation.input["payload"]["request_sha256"] == request_sha256
    for field_name in (
        "title",
        "summary",
        "command_type",
        "command_id",
        "workspace_id",
        "actor_type",
        "actor_id",
        "approval_scope",
        "approval_duration",
        "request_sha256",
    ):
        assert approval_event.payload[field_name] == (
            getattr(approval, field_name)
            if field_name in {"title", "summary"}
            else approval.details[field_name]
        )
    approval_evidence = str(
        {
            "details": approval.details,
            "event": approval_event.payload,
            "invocation": approval_invocation.input,
        }
    )
    assert "COMMAND_VALIDATION_CONTENT_SENTINEL" not in approval_evidence
    assert "skill-validation-terminal" not in approval_evidence
    assert suspensions[0].extra["terminal"] is False
    assert suspensions[0].extra["resumable"] is True
    stored = state.store.get_idempotent_response(
        scope,
        "skill-validation-terminal",
    )
    assert stored is not None
    assert stored["_command_state"] == "suspended"
    assert "COMMAND_VALIDATION_CONTENT_SENTINEL" not in str(stored)
    assert len(state.store.list_approvals()) == approvals_before + 1
    changed_request = request.model_copy(update={"command_text": "/different"})
    with pytest.raises(Conflict, match="different Skills command"):
        await execute_skill_command(
            state.skill_platform,
            scope,
            "skill-validation-terminal",
            changed_request,
            operation,
        )

    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=builtin,
    )
    state.skill_platform.command_hooks = CommandHookLifecycle(hooks)
    state.store.decide_approval(approval_id, True, "approved", "once")
    retry_resolver_entered = asyncio.Event()
    eager_resolver_finished = asyncio.Event()
    original_resolve_approval = hooks.resolve_approval

    async def lose_to_eager_resolver(raced_approval_id: str) -> HookResult:
        retry_resolver_entered.set()
        await eager_resolver_finished.wait()
        return await original_resolve_approval(raced_approval_id)

    monkeypatch.setattr(hooks, "resolve_approval", lose_to_eager_resolver)
    resumed_task = asyncio.create_task(
        execute_skill_command(
            state.skill_platform,
            scope,
            "skill-validation-terminal",
            request,
            operation,
        )
    )
    await asyncio.wait_for(retry_resolver_entered.wait(), timeout=1.0)
    try:
        eager_resolution = await original_resolve_approval(approval_id)
    finally:
        eager_resolver_finished.set()
    assert eager_resolution.decision == "continue"
    await asyncio.wait_for(operation_entered.wait(), timeout=1.0)
    monkeypatch.setattr(hooks, "resolve_approval", original_resolve_approval)
    with pytest.raises(Conflict, match="in progress or indeterminate"):
        await execute_skill_command(
            state.skill_platform,
            scope,
            "skill-validation-terminal",
            request,
            operation,
        )
    operation_release.set()
    resumed = await resumed_task
    replayed = await execute_skill_command(
        state.skill_platform,
        scope,
        "skill-validation-terminal",
        request,
        operation,
    )

    assert resumed == replayed == {"accepted": True}
    assert operation_calls == 1
    assert prior_hook_calls == 1
    assert validation_calls == 1
    assert later_hook_calls == 1
    completed = state.store.get_idempotent_response(
        scope,
        "skill-validation-terminal",
    )
    assert completed is not None
    assert completed["_command_state"] == "completed"

    state.hooks = hooks
    hook_request = HookManifest.model_validate(
        {
            "hook_id": "hook_created_after_command_approval",
            "name": "created-after-command-approval",
            "title": "Created after command approval",
            "version": "1.0.0",
            "lifecycle_point": "workspace.after_open",
            "kind": "observer",
            "scope": "workspace",
            "status": "enabled",
            "execution": {"mode": "sandboxed", "handler_ref": "hooks/check.py"},
            "failure_policy": "fail_closed",
        }
    )
    hook_scope = f"hook.create:{workspace.id}"
    hook_operation_calls = 0

    async def hook_operation() -> dict[str, bool]:
        nonlocal hook_operation_calls
        hook_operation_calls += 1
        return {"created": True}

    with pytest.raises(CommandApprovalSuspended) as hook_suspended:
        await execute_hook_command(
            state,
            hook_scope,
            "hook-approval-suspended",
            hook_request,
            hook_operation,
        )
    with pytest.raises(CommandApprovalSuspended) as hook_pending_replay:
        await execute_hook_command(
            state,
            hook_scope,
            "hook-approval-suspended",
            hook_request,
            hook_operation,
        )
    assert hook_suspended.value.extra == hook_pending_replay.value.extra
    assert hook_suspended.value.extra is not None
    hook_approval_id = str(hook_suspended.value.extra["approval_id"])
    state.store.decide_approval(hook_approval_id, True, "approved", "once")
    await hooks.resolve_approval(hook_approval_id)
    hook_resumed = await execute_hook_command(
        state,
        hook_scope,
        "hook-approval-suspended",
        hook_request,
        hook_operation,
    )
    hook_replayed = await execute_hook_command(
        state,
        hook_scope,
        "hook-approval-suspended",
        hook_request,
        hook_operation,
    )

    assert hook_resumed == hook_replayed == {"created": True}
    assert hook_operation_calls == 1
    assert prior_hook_calls == 2
    assert validation_calls == 2
    assert later_hook_calls == 2

    denied_operation_calls = 0

    async def denied_operation(_request: SkillResolveRequest) -> dict[str, bool]:
        nonlocal denied_operation_calls
        denied_operation_calls += 1
        return {"accepted": True}

    with pytest.raises(CommandApprovalSuspended) as denied_suspension:
        await execute_skill_command(
            state.skill_platform,
            scope,
            "skill-validation-denied",
            request,
            denied_operation,
        )
    assert denied_suspension.value.extra is not None
    denied_approval_id = str(denied_suspension.value.extra["approval_id"])
    state.store.decide_approval(denied_approval_id, False, "denied", "once")
    await hooks.resolve_approval(denied_approval_id)
    denied_errors: list[CommandValidationRejected] = []
    for _ in range(2):
        with pytest.raises(CommandValidationRejected) as denied:
            await execute_skill_command(
                state.skill_platform,
                scope,
                "skill-validation-denied",
                request,
                denied_operation,
            )
        denied_errors.append(denied.value)

    assert denied_operation_calls == 0
    assert prior_hook_calls == 3
    assert validation_calls == 3
    assert later_hook_calls == 2
    assert denied_errors[0].extra == denied_errors[1].extra
    assert denied_errors[0].extra is not None
    assert denied_errors[0].extra["cause_code"] == "hook_denied"
    assert denied_errors[0].extra["approval_id"] == denied_approval_id
    denied_stored = state.store.get_idempotent_response(
        scope,
        "skill-validation-denied",
    )
    assert denied_stored is not None
    assert denied_stored["_command_state"] == "rejected"

    git_request = GitCommitRequest(
        subject="Command approval resume",
        expected_version=1,
        idempotency_key="git-command-approval",
    )
    git_operation_calls = 0
    git_replay_calls = 0
    git_operation_entered = asyncio.Event()
    git_operation_release = asyncio.Event()

    async def git_operation() -> dict[str, bool]:
        nonlocal git_operation_calls
        git_operation_calls += 1
        git_operation_entered.set()
        await git_operation_release.wait()
        return {"committed": True}

    async def git_replay() -> dict[str, bool]:
        nonlocal git_replay_calls
        git_replay_calls += 1
        return {"committed": True}

    git_suspensions: list[CommandApprovalSuspended] = []
    for _ in range(2):
        with pytest.raises(CommandApprovalSuspended) as git_suspended:
            await execute_git_command(
                state,
                "git.commit",
                workspace.id,
                git_request,
                git_operation,
                replay_operation=git_replay,
            )
        git_suspensions.append(git_suspended.value)
    assert git_suspensions[0].extra == git_suspensions[1].extra
    assert git_suspensions[0].extra is not None
    git_approval_id = str(git_suspensions[0].extra["approval_id"])
    assert git_operation_calls == 0
    assert prior_hook_calls == 4
    assert validation_calls == 4
    assert later_hook_calls == 2

    state.store.decide_approval(git_approval_id, True, "approved", "once")
    await hooks.resolve_approval(git_approval_id)
    git_resumed_task = asyncio.create_task(
        execute_git_command(
            state,
            "git.commit",
            workspace.id,
            git_request,
            git_operation,
            replay_operation=git_replay,
        )
    )
    await asyncio.wait_for(git_operation_entered.wait(), timeout=1.0)
    with pytest.raises(Conflict, match="in progress or indeterminate"):
        await execute_git_command(
            state,
            "git.commit",
            workspace.id,
            git_request,
            git_operation,
            replay_operation=git_replay,
        )
    git_operation_release.set()
    git_resumed = await git_resumed_task
    git_replayed = await execute_git_command(
        state,
        "git.commit",
        workspace.id,
        git_request,
        git_operation,
        replay_operation=git_replay,
    )
    assert git_resumed == git_replayed == {"committed": True}
    assert git_operation_calls == 1
    assert git_replay_calls == 1
    assert prior_hook_calls == 4
    assert validation_calls == 4
    assert later_hook_calls == 3

    denied_git_request = git_request.model_copy(update={"idempotency_key": "git-command-denied"})
    denied_git_operation_calls = 0

    async def denied_git_operation() -> dict[str, bool]:
        nonlocal denied_git_operation_calls
        denied_git_operation_calls += 1
        return {"committed": True}

    with pytest.raises(CommandApprovalSuspended) as denied_git_suspension:
        await execute_git_command(
            state,
            "git.commit",
            workspace.id,
            denied_git_request,
            denied_git_operation,
        )
    assert denied_git_suspension.value.extra is not None
    denied_git_approval_id = str(denied_git_suspension.value.extra["approval_id"])
    state.store.decide_approval(denied_git_approval_id, False, "denied", "once")
    await hooks.resolve_approval(denied_git_approval_id)
    denied_git_errors: list[CommandValidationRejected] = []
    for _ in range(2):
        with pytest.raises(CommandValidationRejected) as denied_git:
            await execute_git_command(
                state,
                "git.commit",
                workspace.id,
                denied_git_request,
                denied_git_operation,
            )
        denied_git_errors.append(denied_git.value)
    assert denied_git_errors[0].extra == denied_git_errors[1].extra
    assert denied_git_errors[0].extra is not None
    assert denied_git_errors[0].extra["approval_id"] == denied_git_approval_id
    assert denied_git_operation_calls == 0
    assert prior_hook_calls == 5
    assert validation_calls == 5
    assert later_hook_calls == 3

    disabled_git_request = git_request.model_copy(
        update={"idempotency_key": "git-command-disabled"}
    )
    disabled_git_operation_calls = 0

    async def disabled_git_operation() -> dict[str, bool]:
        nonlocal disabled_git_operation_calls
        disabled_git_operation_calls += 1
        return {"committed": True}

    with pytest.raises(CommandApprovalSuspended) as disabled_git_suspension:
        await execute_git_command(
            state,
            "git.commit",
            workspace.id,
            disabled_git_request,
            disabled_git_operation,
        )
    assert disabled_git_suspension.value.extra is not None
    disabled_git_approval_id = str(disabled_git_suspension.value.extra["approval_id"])
    state.store.decide_approval(disabled_git_approval_id, True, "approved", "once")
    await hooks.resolve_approval(disabled_git_approval_id)
    approval_hook = hooks.repository.get("hook_command_approval_suspend")
    await hooks.set_status(
        approval_hook.id,
        HookStatus.DISABLED,
        expected_revision=approval_hook.revision,
    )
    disabled_errors: list[CommandValidationRejected] = []
    for _ in range(2):
        with pytest.raises(CommandValidationRejected) as disabled_error:
            await execute_git_command(
                state,
                "git.commit",
                workspace.id,
                disabled_git_request,
                disabled_git_operation,
            )
        disabled_errors.append(disabled_error.value)
    assert disabled_errors[0].extra == disabled_errors[1].extra
    assert disabled_errors[0].extra is not None
    assert disabled_errors[0].extra["cause_code"] == "command_hook_plan_changed"
    assert disabled_errors[0].extra["approval_id"] == disabled_git_approval_id
    assert disabled_git_operation_calls == 0
    assert prior_hook_calls == 6
    assert validation_calls == 6
    assert later_hook_calls == 3

    approval_hook = hooks.repository.get(approval_hook.id)
    await hooks.set_status(
        approval_hook.id,
        HookStatus.ENABLED,
        expected_revision=approval_hook.revision,
    )
    versioned_git_request = git_request.model_copy(
        update={"idempotency_key": "git-command-versioned"}
    )
    versioned_git_operation_calls = 0

    async def versioned_git_operation() -> dict[str, bool]:
        nonlocal versioned_git_operation_calls
        versioned_git_operation_calls += 1
        return {"committed": True}

    with pytest.raises(CommandApprovalSuspended) as versioned_git_suspension:
        await execute_git_command(
            state,
            "git.commit",
            workspace.id,
            versioned_git_request,
            versioned_git_operation,
        )
    assert versioned_git_suspension.value.extra is not None
    versioned_git_approval_id = str(versioned_git_suspension.value.extra["approval_id"])
    state.store.decide_approval(versioned_git_approval_id, True, "approved", "once")
    await hooks.resolve_approval(versioned_git_approval_id)
    approval_hook = hooks.repository.get(approval_hook.id)
    replacement_manifest = approval_hook.manifest.model_copy(update={"version": "1.0.1"})
    await hooks.add_version(
        approval_hook.id,
        replacement_manifest.model_dump(mode="json"),
        expected_revision=approval_hook.revision,
    )
    versioned_errors: list[CommandValidationRejected] = []
    for _ in range(2):
        with pytest.raises(CommandValidationRejected) as versioned_error:
            await execute_git_command(
                state,
                "git.commit",
                workspace.id,
                versioned_git_request,
                versioned_git_operation,
            )
        versioned_errors.append(versioned_error.value)
    assert versioned_errors[0].extra == versioned_errors[1].extra
    assert versioned_errors[0].extra is not None
    assert versioned_errors[0].extra["cause_code"] == "command_hook_plan_changed"
    assert versioned_errors[0].extra["approval_id"] == versioned_git_approval_id
    assert versioned_git_operation_calls == 0
    assert prior_hook_calls == 7
    assert validation_calls == 7
    assert later_hook_calls == 3

    expired_git_request = git_request.model_copy(update={"idempotency_key": "git-command-expired"})
    expired_git_operation_calls = 0

    async def expired_git_operation() -> dict[str, bool]:
        nonlocal expired_git_operation_calls
        expired_git_operation_calls += 1
        return {"committed": True}

    with pytest.raises(CommandApprovalSuspended) as expired_git_suspension:
        await execute_git_command(
            state,
            "git.commit",
            workspace.id,
            expired_git_request,
            expired_git_operation,
        )
    assert expired_git_suspension.value.extra is not None
    expired_git_approval_id = str(expired_git_suspension.value.extra["approval_id"])
    with state.store.transaction() as connection:
        state.store.execute(
            connection,
            "UPDATE approvals SET state=? WHERE id=?",
            (ApprovalState.EXPIRED.value, expired_git_approval_id),
        )
    approval_hook = hooks.repository.get(approval_hook.id)
    await hooks.set_status(
        approval_hook.id,
        HookStatus.DISABLED,
        expected_revision=approval_hook.revision,
    )
    expired_errors: list[CommandValidationRejected] = []
    for _ in range(2):
        with pytest.raises(CommandValidationRejected) as expired_error:
            await execute_git_command(
                state,
                "git.commit",
                workspace.id,
                expired_git_request,
                expired_git_operation,
            )
        expired_errors.append(expired_error.value)
    assert expired_errors[0].extra == expired_errors[1].extra
    assert expired_errors[0].extra is not None
    assert expired_errors[0].extra["cause_code"] == "hook_denied"
    assert expired_errors[0].extra["approval_id"] == expired_git_approval_id
    assert expired_git_operation_calls == 0
    assert prior_hook_calls == 8
    assert validation_calls == 8
    assert later_hook_calls == 3


@pytest.mark.parametrize("decision", ["deny", "retry"])
@pytest.mark.asyncio
async def test_hook_validation_rejection_replays_without_mutation(
    state: Any,
    decision: str,
) -> None:
    workspace = state.store.create_workspace(
        f"Hook {decision} rejection",
        f"/tmp/hook-{decision}-rejection",
    )
    gate = ValidationGate(decision)
    state.hooks = gate
    request = HookManifest.model_validate(
        {
            "hook_id": f"hook_terminal_{decision}",
            "name": f"terminal-{decision}",
            "title": f"Terminal {decision}",
            "version": "1.0.0",
            "lifecycle_point": "workspace.after_open",
            "kind": "observer",
            "scope": "workspace",
            "status": "enabled",
            "execution": {"mode": "sandboxed", "handler_ref": "hooks/check.py"},
            "failure_policy": "fail_closed",
        }
    )
    scope = f"hook.create:{workspace.id}"
    operation_calls = 0

    async def operation() -> dict[str, bool]:
        nonlocal operation_calls
        operation_calls += 1
        return {"created": True}

    errors: list[CommandValidationRejected] = []
    for _ in range(2):
        with pytest.raises(CommandValidationRejected) as caught:
            await execute_hook_command(
                state,
                scope,
                f"hook-validation-{decision}",
                request,
                operation,
            )
        errors.append(caught.value)

    assert operation_calls == 0
    assert gate.calls == 1
    assert errors[0].extra == errors[1].extra
    assert errors[0].extra is not None
    expected_code = "hook_retry_required" if decision == "retry" else "hook_denied"
    assert errors[0].extra["cause_code"] == expected_code
    assert errors[0].extra["terminal"] is True


@pytest.mark.asyncio
async def test_started_domain_failure_stays_pending_and_is_not_replayed(
    state: Any,
) -> None:
    workspace = state.store.create_workspace(
        "command indeterminate",
        "/tmp/command-indeterminate",
    )
    gate = ValidationGate()
    state.skill_platform.command_hooks = CommandHookLifecycle(gate)
    request = SkillResolveRequest(workspace_id=workspace.id, command_text="/review")
    scope = f"skill.resolve:{workspace.id}"
    operation_calls = 0

    async def operation(_request: SkillResolveRequest) -> dict[str, bool]:
        nonlocal operation_calls
        operation_calls += 1
        raise RuntimeError("domain outcome is unknown")

    with pytest.raises(RuntimeError, match="outcome is unknown"):
        await execute_skill_command(
            state.skill_platform,
            scope,
            "skill-domain-indeterminate",
            request,
            operation,
        )
    with pytest.raises(Conflict, match="in progress or indeterminate"):
        await execute_skill_command(
            state.skill_platform,
            scope,
            "skill-domain-indeterminate",
            request,
            operation,
        )

    assert operation_calls == 1
    assert gate.calls == 1
    stored = state.store.get_idempotent_response(scope, "skill-domain-indeterminate")
    assert stored is not None
    assert stored["_command_state"] == "pending"


@pytest.mark.parametrize("authority_state", ["revoked", "archived"])
@pytest.mark.asyncio
async def test_hook_command_requires_live_workspace_authority_before_claim(
    state: Any,
    authority_state: str,
) -> None:
    workspace = state.store.create_workspace(
        f"Hook command {authority_state}",
        f"/tmp/hook-command-{authority_state}",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    if authority_state == "revoked":
        state.store.update_workspace_trust(
            workspace.id,
            WorkspaceTrustState.BLOCKED,
            {"reason": "test revocation"},
        )
    else:
        state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)
    request = HookManifest.model_validate(
        {
            "hook_id": f"hook_inert_{authority_state}",
            "name": f"inert-{authority_state}",
            "title": f"Inert {authority_state}",
            "version": "1.0.0",
            "lifecycle_point": "workspace.after_open",
            "kind": "observer",
            "scope": "workspace",
            "status": "enabled",
            "execution": {"mode": "sandboxed", "handler_ref": "hooks/inert.py"},
            "failure_policy": "fail_closed",
        }
    )
    scope = f"hook.create:{workspace.id}"
    key = f"hook-{authority_state}-unavailable"
    operation_calls = 0

    async def operation() -> dict[str, bool]:
        nonlocal operation_calls
        operation_calls += 1
        return {"created": True}

    with pytest.raises(PolicyDenied):
        await execute_hook_command(state, scope, key, request, operation)

    assert operation_calls == 0
    assert state.store.get_idempotent_response(scope, key) is None
