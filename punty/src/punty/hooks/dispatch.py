from __future__ import annotations

from typing import Literal, Protocol

from punty.domain import StrictModel
from punty.hooks.enforcement import HookLifecycleBlocked, require_hook_continuation
from punty.hooks.models import (
    HookDispatchResult,
    HookInvocationContext,
    LifecyclePoint,
)


class HookDispatch(Protocol):
    """Dependency-inversion port implemented by the Hook authority service."""

    async def dispatch(
        self,
        lifecycle_point: LifecyclePoint,
        context: HookInvocationContext,
        *,
        recursion_depth: int = 0,
    ) -> HookDispatchResult: ...


class HookProducerHealth(StrictModel):
    lifecycle_point: LifecyclePoint
    owner: str
    status: Literal["available", "degraded", "unavailable"]
    reason: str | None = None


async def dispatch_before(
    dispatcher: HookDispatch | None,
    lifecycle_point: LifecyclePoint,
    context: HookInvocationContext,
) -> HookDispatchResult | None:
    """Run a synchronous gate and enforce every non-continuation outcome.

    The owner must supply a real patch applier before transformer patches can be
    accepted. Until then a returned patch is an explicit conflict, never a silently
    ignored mutation or a false ``patch_applied`` claim.
    """

    if dispatcher is None:
        return None
    result = await dispatcher.dispatch(lifecycle_point, context)
    require_hook_continuation(result, operation=lifecycle_point.value)
    return result


async def dispatch_observer(
    dispatcher: HookDispatch | None,
    lifecycle_point: LifecyclePoint,
    context: HookInvocationContext,
) -> bool:
    """Run an after-point without letting it corrupt a completed operation.

    Returns whether dispatch itself completed. Decisions and patches are durable Hook
    evidence, but are intentionally not control flow after the authority boundary.
    """

    if dispatcher is None:
        return False
    try:
        await dispatcher.dispatch(lifecycle_point, context)
    except Exception:  # noqa: BLE001 - after-points are isolated observers
        return False
    return True


def producer_health(
    lifecycle_point: LifecyclePoint,
    owner: str,
    dispatcher: HookDispatch | None,
    *,
    unavailable_reason: str,
    degraded_reason: str | None = None,
) -> HookProducerHealth:
    if dispatcher is None:
        return HookProducerHealth(
            lifecycle_point=lifecycle_point,
            owner=owner,
            status="unavailable",
            reason=unavailable_reason,
        )
    if degraded_reason is not None:
        return HookProducerHealth(
            lifecycle_point=lifecycle_point,
            owner=owner,
            status="degraded",
            reason=degraded_reason,
        )
    return HookProducerHealth(
        lifecycle_point=lifecycle_point,
        owner=owner,
        status="available",
    )


__all__ = [
    "HookDispatch",
    "HookLifecycleBlocked",
    "HookProducerHealth",
    "dispatch_before",
    "dispatch_observer",
    "producer_health",
]
