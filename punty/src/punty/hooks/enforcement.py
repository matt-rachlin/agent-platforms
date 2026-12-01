from __future__ import annotations

from punty.errors import PolicyDenied
from punty.hooks.models import HookDispatchResult, LifecyclePoint

# These points observe an authority boundary that has already happened (or an
# error/cancellation that must continue propagating).  A Hook can record a denial,
# approval request, retry, or patch proposal there, but it cannot undo the operation
# or replace its authoritative result.
OBSERVER_LIFECYCLE_POINTS = frozenset(
    {
        LifecyclePoint.WORKSPACE_AFTER_TRUST,
        LifecyclePoint.WORKSPACE_AFTER_OPEN,
        LifecyclePoint.COMMAND_AFTER_ACCEPT,
        LifecyclePoint.RUN_AFTER_FINISH,
        LifecyclePoint.RUN_ON_ERROR,
        LifecyclePoint.RUN_ON_CANCEL,
        LifecyclePoint.AGENT_AFTER_INSTANTIATE,
        LifecyclePoint.AGENT_AFTER_TURN,
        LifecyclePoint.AGENT_AFTER_FINISH,
        LifecyclePoint.TEAM_AFTER_COMPOSE,
        LifecyclePoint.CONTEXT_AFTER_BUILD,
        LifecyclePoint.MEMORY_AFTER_WRITE,
        LifecyclePoint.MEMORY_AFTER_RETRIEVE,
        LifecyclePoint.MODEL_AFTER_CALL,
        LifecyclePoint.MODEL_ON_ERROR,
        LifecyclePoint.TOOL_AFTER_EXECUTE,
        LifecyclePoint.TOOL_ON_ERROR,
        LifecyclePoint.PROCESS_AFTER_SPAWN,
        LifecyclePoint.PROCESS_ON_EXIT,
        LifecyclePoint.ARTIFACT_AFTER_PROMOTE,
        LifecyclePoint.APPROVAL_REQUESTED,
        LifecyclePoint.APPROVAL_DECIDED,
        LifecyclePoint.GIT_AFTER_COMMIT,
        LifecyclePoint.GIT_AFTER_INTEGRATE,
        LifecyclePoint.GIT_AFTER_PUSH,
        LifecyclePoint.EVENT_AFTER_APPEND,
    }
)


def is_observer_lifecycle(lifecycle_point: LifecyclePoint) -> bool:
    return lifecycle_point in OBSERVER_LIFECYCLE_POINTS


class HookLifecycleBlocked(PolicyDenied):
    """A synchronous before-point stopped its owning operation."""

    def __init__(
        self,
        lifecycle_point: LifecyclePoint,
        decision: str,
        *,
        approval_id: str | None = None,
    ) -> None:
        if decision == "deny":
            code, title = "hook_denied", "Hook denied the operation"
            status = 403
        elif decision == "approval_required":
            code, title = "hook_approval_required", "Hook approval is required"
            status = 409
        elif decision == "retry":
            code, title = "hook_retry_required", "Hook requested a retry"
            status = 409
        elif decision == "patch_unapplied":
            code, title = "hook_patch_unapplied", "Hook patch cannot be applied"
            status = 409
        else:
            code, title, status = "hook_blocked", "Hook blocked the operation", 409
        super().__init__(
            f"{lifecycle_point.value} stopped the operation ({decision}).",
            {
                "lifecycle_point": lifecycle_point.value,
                "decision": decision,
                "approval_id": approval_id,
            },
        )
        self.code = code
        self.title = title
        self.status_code = status


def require_hook_continuation(
    outcome: HookDispatchResult,
    *,
    operation: str,
    patches_applied: bool = False,
) -> None:
    """Enforce a lifecycle result at an authoritative producer boundary.

    Producers must never silently discard a transformer patch: doing so would make
    ``continue`` look like a mutation was committed when only a proposal exists.
    Callers that deliberately apply and validate patches may opt in explicitly.
    """

    if is_observer_lifecycle(outcome.lifecycle_point):
        return

    if outcome.patch and not patches_applied:
        raise HookLifecycleBlocked(outcome.lifecycle_point, "patch_unapplied")
    if outcome.decision == "continue":
        return

    del operation
    raise HookLifecycleBlocked(
        outcome.lifecycle_point,
        outcome.decision,
        approval_id=outcome.approval_id,
    )


__all__ = [
    "OBSERVER_LIFECYCLE_POINTS",
    "HookLifecycleBlocked",
    "is_observer_lifecycle",
    "require_hook_continuation",
]
