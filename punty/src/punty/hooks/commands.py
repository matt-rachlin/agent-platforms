from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Never, Protocol

from punty.domain import ApprovalState, CommandEnvelope
from punty.errors import PuntyError
from punty.hooks.dispatch import (
    HookDispatch,
    HookProducerHealth,
    dispatch_before,
    dispatch_observer,
    producer_health,
)
from punty.hooks.models import HookInvocationContext, HookResult, LifecyclePoint

_COMMAND_REJECTION_CODE = "command_validation_rejected"
_COMMAND_APPROVAL_UNAVAILABLE_CODE = "command_hook_approval_unavailable"
_DECISIONS = frozenset({"deny", "approval_required", "retry", "patch_unapplied"})
_LIFECYCLE_VALUES = frozenset(point.value for point in LifecyclePoint)


class CommandStore(Protocol):
    def suspend_idempotent_command(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        suspension: dict[str, Any],
    ) -> None: ...

    def begin_idempotent_command_resume(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        approval_id: str,
    ) -> None: ...

    def finish_idempotent_command_resume(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        approval_id: str,
    ) -> None: ...

    def reject_idempotent_command(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        rejection: dict[str, Any],
    ) -> None: ...

    def get_approval(self, approval_id: str) -> Any: ...


def _bounded_token(value: object, *, fallback: str, limit: int = 100) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        return fallback
    if any(not (character.isalnum() or character in "._:-_") for character in value):
        return fallback
    return value


class CommandValidationRejected(PuntyError):
    """Terminal pre-domain rejection of a durably claimed command.

    Deny, retry, and unapplied mutation results are immutable for this claimed request.
    Approval uses :class:`CommandApprovalSuspended` when the bound Hook authority offers
    stable invocation replay; otherwise it fails closed as unavailable.
    """

    def __init__(
        self,
        command_type: str,
        *,
        cause_code: str,
        cause_type: str,
        lifecycle_point: str | None = None,
        decision: str | None = None,
        approval_id: str | None = None,
    ) -> None:
        command_type = _bounded_token(
            command_type,
            fallback="unknown_command",
            limit=128,
        )
        cause_code = _bounded_token(
            cause_code,
            fallback="command_hook_validation_failed",
            limit=100,
        )
        cause_type = _bounded_token(cause_type, fallback="Exception", limit=100)
        lifecycle_point = lifecycle_point if lifecycle_point in _LIFECYCLE_VALUES else None
        decision = decision if decision in _DECISIONS else None
        approval_id = (
            _bounded_token(approval_id, fallback="", limit=256) if approval_id is not None else None
        )
        if approval_id == "":
            approval_id = None
        approval_unavailable = decision == "approval_required"
        if approval_unavailable:
            approval_id = None
        super().__init__(
            code=(
                _COMMAND_APPROVAL_UNAVAILABLE_CODE
                if approval_unavailable
                else _COMMAND_REJECTION_CODE
            ),
            title=(
                "Command Hook approval is unavailable"
                if approval_unavailable
                else "Command validation rejected the operation"
            ),
            detail=(
                "The bound Hook authority cannot durably resume command validation. "
                "No approval can authorize this command, and the idempotency key is "
                "terminal."
                if approval_unavailable
                else (
                    "The command was rejected before domain execution. This idempotency "
                    "key is terminal and cannot resume the command."
                )
            ),
            status_code=403 if cause_code in {"hook_denied", "policy_denied"} else 409,
            extra={
                "command_type": command_type,
                "terminal": True,
                "resumable": False,
                "cause_code": cause_code,
                "cause_type": cause_type,
                "lifecycle_point": lifecycle_point,
                "decision": decision,
                "approval_id": approval_id,
            },
        )

    @classmethod
    def from_error(
        cls,
        envelope: CommandEnvelope,
        error: Exception,
    ) -> CommandValidationRejected:
        extra = error.extra if isinstance(error, PuntyError) and error.extra else {}
        lifecycle_point = extra.get("lifecycle_point")
        decision = extra.get("decision")
        approval_id = extra.get("approval_id")
        return cls(
            envelope.command_type,
            cause_code=(
                error.code if isinstance(error, PuntyError) else "command_hook_validation_failed"
            ),
            cause_type=type(error).__name__,
            lifecycle_point=(lifecycle_point if isinstance(lifecycle_point, str) else None),
            decision=decision if isinstance(decision, str) else None,
            approval_id=approval_id if isinstance(approval_id, str) else None,
        )

    @classmethod
    def from_record(cls, value: dict[str, Any]) -> CommandValidationRejected:
        return cls(
            str(value.get("command_type", "unknown_command")),
            cause_code=str(value.get("cause_code", "command_hook_validation_failed")),
            cause_type=str(value.get("cause_type", "Exception")),
            lifecycle_point=(
                value["lifecycle_point"] if isinstance(value.get("lifecycle_point"), str) else None
            ),
            decision=value["decision"] if isinstance(value.get("decision"), str) else None,
            approval_id=(
                value["approval_id"] if isinstance(value.get("approval_id"), str) else None
            ),
        )

    def to_record(self) -> dict[str, Any]:
        assert self.extra is not None
        return dict(self.extra)


@dataclass(frozen=True, slots=True)
class SuspendedCommand:
    record: dict[str, Any]


class CommandApprovalSuspended(PuntyError):
    """A claimed command is durably suspended on one exact Hook approval."""

    def __init__(
        self,
        command_type: str,
        approval_id: str,
        *,
        lifecycle_point: str = LifecyclePoint.COMMAND_BEFORE_VALIDATE.value,
        validation_plan_sha256: str,
    ) -> None:
        command_type = _bounded_token(
            command_type,
            fallback="unknown_command",
            limit=128,
        )
        approval_id = _bounded_token(approval_id, fallback="", limit=256)
        if not approval_id:
            raise ValueError("A suspended command requires a stable approval ID")
        if len(validation_plan_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in validation_plan_sha256
        ):
            raise ValueError("A suspended command requires a stable validation plan")
        lifecycle_point = (
            lifecycle_point
            if lifecycle_point in _LIFECYCLE_VALUES
            else LifecyclePoint.COMMAND_BEFORE_VALIDATE.value
        )
        super().__init__(
            code="hook_approval_required",
            title="Hook approval is required",
            detail=(
                "Command validation is suspended pending an operator decision. Retry "
                "the exact request with the same Idempotency-Key after that decision."
            ),
            status_code=409,
            extra={
                "command_type": command_type,
                "terminal": False,
                "resumable": True,
                "cause_code": "hook_approval_required",
                "cause_type": "HookLifecycleBlocked",
                "lifecycle_point": lifecycle_point,
                "decision": "approval_required",
                "approval_id": approval_id,
                "validation_plan_sha256": validation_plan_sha256,
            },
        )

    @classmethod
    def from_error(
        cls,
        envelope: CommandEnvelope,
        error: Exception,
        *,
        validation_plan_sha256: str,
    ) -> CommandApprovalSuspended | None:
        if not isinstance(error, PuntyError) or not error.extra:
            return None
        if error.extra.get("decision") != "approval_required":
            return None
        approval_id = error.extra.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id:
            return None
        lifecycle_point = error.extra.get("lifecycle_point")
        return cls(
            envelope.command_type,
            approval_id,
            lifecycle_point=(
                lifecycle_point
                if isinstance(lifecycle_point, str)
                else LifecyclePoint.COMMAND_BEFORE_VALIDATE.value
            ),
            validation_plan_sha256=validation_plan_sha256,
        )

    @classmethod
    def from_record(cls, value: dict[str, Any]) -> CommandApprovalSuspended:
        command_type = value.get("command_type")
        approval_id = value.get("approval_id")
        lifecycle_point = value.get("lifecycle_point")
        validation_plan_sha256 = value.get("validation_plan_sha256")
        return cls(
            command_type if isinstance(command_type, str) else "unknown_command",
            approval_id if isinstance(approval_id, str) else "",
            lifecycle_point=(
                lifecycle_point
                if isinstance(lifecycle_point, str)
                else LifecyclePoint.COMMAND_BEFORE_VALIDATE.value
            ),
            validation_plan_sha256=(
                validation_plan_sha256 if isinstance(validation_plan_sha256, str) else ""
            ),
        )

    def to_record(self) -> dict[str, Any]:
        assert self.extra is not None
        return dict(self.extra)


async def validate_claimed_command(
    store: CommandStore,
    lifecycle: CommandHookLifecycle,
    envelope: CommandEnvelope,
    *,
    scope: str,
    key: str,
    request_sha256: str,
    expected_validation_plan_sha256: str | None = None,
) -> None:
    """Validate once and terminalize failures before domain execution begins."""

    validation_plan_sha256 = lifecycle.validation_plan(envelope)
    if (
        expected_validation_plan_sha256 is not None
        and validation_plan_sha256 != expected_validation_plan_sha256
    ):
        rejection = CommandValidationRejected(
            envelope.command_type,
            cause_code="command_hook_plan_changed",
            cause_type="CommandHookPlanChanged",
            lifecycle_point=LifecyclePoint.COMMAND_BEFORE_VALIDATE.value,
            decision="deny",
        )
        store.reject_idempotent_command(
            scope,
            key,
            request_sha256,
            rejection.to_record(),
        )
        raise rejection
    try:
        await lifecycle.before_validate(
            envelope,
            expected_plan_sha256=validation_plan_sha256,
        )
    except Exception as error:
        suspension = (
            CommandApprovalSuspended.from_error(
                envelope,
                error,
                validation_plan_sha256=validation_plan_sha256,
            )
            if validation_plan_sha256 is not None
            else None
        )
        if suspension is not None and lifecycle.supports_resumption:
            store.suspend_idempotent_command(
                scope,
                key,
                request_sha256,
                suspension.to_record(),
            )
            raise suspension from error
        rejection = CommandValidationRejected.from_error(envelope, error)
        store.reject_idempotent_command(
            scope,
            key,
            request_sha256,
            rejection.to_record(),
        )
        raise rejection from error


async def resume_suspended_command(
    store: CommandStore,
    lifecycle: CommandHookLifecycle,
    envelope: CommandEnvelope,
    suspended: SuspendedCommand,
    *,
    scope: str,
    key: str,
    request_sha256: str,
) -> None:
    """Exclusively resume one decided approval and finish the ordered Hook chain."""

    suspension = CommandApprovalSuspended.from_record(suspended.record)
    assert suspension.extra is not None
    approval_id = str(suspension.extra["approval_id"])
    approval = store.get_approval(approval_id)
    if approval.state is ApprovalState.PENDING:
        raise suspension
    store.begin_idempotent_command_resume(
        scope,
        key,
        request_sha256,
        approval_id,
    )
    expected_plan = str(suspension.extra["validation_plan_sha256"])
    if (
        approval.state is ApprovalState.APPROVED
        and lifecycle.validation_plan(envelope) != expected_plan
    ):
        rejection = CommandValidationRejected(
            envelope.command_type,
            cause_code="command_hook_plan_changed",
            cause_type="CommandHookPlanChanged",
            lifecycle_point=LifecyclePoint.COMMAND_BEFORE_VALIDATE.value,
            decision="deny",
            approval_id=approval_id,
        )
        store.reject_idempotent_command(
            scope,
            key,
            request_sha256,
            rejection.to_record(),
        )
        raise rejection
    resolution = await lifecycle.resolve_approval(approval_id)
    if resolution.decision != "continue":
        rejection = CommandValidationRejected(
            envelope.command_type,
            cause_code="hook_denied",
            cause_type="HookApprovalDenied",
            lifecycle_point=LifecyclePoint.COMMAND_BEFORE_VALIDATE.value,
            decision="deny",
            approval_id=approval_id,
        )
        store.reject_idempotent_command(
            scope,
            key,
            request_sha256,
            rejection.to_record(),
        )
        raise rejection
    await validate_claimed_command(
        store,
        lifecycle,
        envelope,
        scope=scope,
        key=key,
        request_sha256=request_sha256,
        expected_validation_plan_sha256=expected_plan,
    )
    store.finish_idempotent_command_resume(
        scope,
        key,
        request_sha256,
        approval_id,
    )


def replay_command_validation_rejection(value: dict[str, Any] | None) -> Never:
    if value is None:
        raise CommandValidationRejected(
            "unknown_command",
            cause_code="invalid_rejection_record",
            cause_type="InvalidRecord",
        )
    raise CommandValidationRejected.from_record(value)


class CommandHookLifecycle:
    """Reusable command-envelope lifecycle shared by mutation transports."""

    def __init__(self, hooks: HookDispatch | None) -> None:
        self.hooks = hooks

    @property
    def supports_resumption(self) -> bool:
        return (
            callable(getattr(self.hooks, "command_validation_scope", None))
            and callable(getattr(self.hooks, "command_validation_plan", None))
            and callable(getattr(self.hooks, "resume_command_approval", None))
        )

    def validation_plan(self, envelope: CommandEnvelope) -> str | None:
        planner = getattr(self.hooks, "command_validation_plan", None)
        if not callable(planner):
            return None
        plan_sha256 = planner(self._context(envelope, phase="before_validate"))
        if (
            not isinstance(plan_sha256, str)
            or len(plan_sha256) != 64
            or any(character not in "0123456789abcdef" for character in plan_sha256)
        ):
            raise TypeError("Command Hook authority returned an invalid validation plan")
        return plan_sha256

    async def resolve_approval(self, approval_id: str) -> HookResult:
        resolver = getattr(self.hooks, "resume_command_approval", None)
        if not callable(resolver):
            raise RuntimeError("Command Hook authority cannot resume approvals")
        result = await resolver(approval_id)
        if not isinstance(result, HookResult):
            raise TypeError("Command Hook approval resolver returned an invalid result")
        return result

    @staticmethod
    def _context(
        envelope: CommandEnvelope,
        *,
        phase: str,
        accepted: bool | None = None,
    ) -> HookInvocationContext:
        request_sha256 = envelope.payload.get("request_sha256")
        if request_sha256 is not None and (
            not isinstance(request_sha256, str)
            or len(request_sha256) != 64
            or any(character not in "0123456789abcdef" for character in request_sha256)
        ):
            raise ValueError("Command request_sha256 must be a lowercase SHA-256 digest")
        payload: dict[str, object] = {
            "command_id": envelope.command_id,
            "command_type": envelope.command_type,
            "phase": phase,
            "approval_scope": "once",
            "approval_duration": "single_command_execution",
            "has_session_authority": envelope.session_id is not None,
            "has_run_authority": envelope.run_id is not None,
            "has_task_authority": envelope.task_id is not None,
            "has_agent_authority": envelope.agent_instance_id is not None,
            "has_expected_version": envelope.expected_version is not None,
            "request_fingerprint_recorded": "request_sha256" in envelope.payload,
        }
        if isinstance(request_sha256, str):
            payload["request_sha256"] = request_sha256
        if accepted is not None:
            payload["accepted"] = accepted
        return HookInvocationContext(
            workspace_id=envelope.workspace_id,
            run_id=envelope.run_id,
            task_id=envelope.task_id,
            agent_instance_id=envelope.agent_instance_id,
            actor_type=envelope.actor.type,
            actor_id=envelope.actor.id,
            correlation_id=envelope.correlation_id,
            causation_id=envelope.causation_id or envelope.command_id,
            payload=payload,
        )

    async def before_validate(
        self,
        envelope: CommandEnvelope,
        *,
        expected_plan_sha256: str | None = None,
    ) -> None:
        scope = getattr(self.hooks, "command_validation_scope", None)
        if callable(scope):
            validation_scope = (
                scope(envelope.command_id, expected_plan_sha256)
                if expected_plan_sha256 is not None
                else scope(envelope.command_id)
            )
            with validation_scope:
                await dispatch_before(
                    self.hooks,
                    LifecyclePoint.COMMAND_BEFORE_VALIDATE,
                    self._context(envelope, phase="before_validate"),
                )
            return
        await dispatch_before(
            self.hooks,
            LifecyclePoint.COMMAND_BEFORE_VALIDATE,
            self._context(envelope, phase="before_validate"),
        )

    async def after_accept(self, envelope: CommandEnvelope) -> None:
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.COMMAND_AFTER_ACCEPT,
            self._context(envelope, phase="after_accept", accepted=True),
        )

    def health(self) -> list[HookProducerHealth]:
        reason = "Command lifecycle has not been bound to the application Hook authority"
        return [
            producer_health(
                point,
                "CommandHookLifecycle",
                self.hooks,
                unavailable_reason=reason,
            )
            for point in (
                LifecyclePoint.COMMAND_BEFORE_VALIDATE,
                LifecyclePoint.COMMAND_AFTER_ACCEPT,
            )
        ]


class CommandAuthorityUnavailable(PuntyError):
    """A command has no durable authority scope suitable for Hook invocation."""

    def __init__(self, command_type: str) -> None:
        super().__init__(
            code="command_hook_authority_unavailable",
            title="Command Hook authority is unavailable",
            detail=(
                f"{command_type} has no workspace command/event authority; "
                "no Hook lifecycle was dispatched."
            ),
            status_code=503,
            extra={"command_type": command_type},
        )


__all__ = [
    "CommandAuthorityUnavailable",
    "CommandApprovalSuspended",
    "CommandHookLifecycle",
    "CommandValidationRejected",
    "SuspendedCommand",
    "replay_command_validation_rejection",
    "resume_suspended_command",
    "validate_claimed_command",
]
