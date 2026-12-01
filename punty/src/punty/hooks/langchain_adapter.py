from __future__ import annotations

from typing import Any

from punty.hooks.models import HookDispatchResult, HookInvocationContext, LifecyclePoint
from punty.hooks.service import HookService


class LangChainHookAdapter:
    """Translates framework callbacks into authoritative Harness lifecycle points."""

    def __init__(self, service: HookService) -> None:
        self.service = service

    async def before_agent_turn(self, context: HookInvocationContext) -> HookDispatchResult:
        return await self.service.dispatch(LifecyclePoint.AGENT_BEFORE_TURN, context)

    async def after_agent_turn(self, context: HookInvocationContext) -> HookDispatchResult:
        return await self.service.dispatch(LifecyclePoint.AGENT_AFTER_TURN, context)

    async def before_model(self, context: HookInvocationContext) -> HookDispatchResult:
        return await self.service.dispatch(LifecyclePoint.MODEL_BEFORE_CALL, context)

    async def after_model(self, context: HookInvocationContext) -> HookDispatchResult:
        return await self.service.dispatch(LifecyclePoint.MODEL_AFTER_CALL, context)

    async def on_model_error(
        self, context: HookInvocationContext, error: BaseException
    ) -> HookDispatchResult:
        return await self.service.dispatch(
            LifecyclePoint.MODEL_ON_ERROR,
            context.model_copy(
                update={"payload": {**context.payload, "error": self._safe_error(error)}}
            ),
        )

    async def before_tool(self, context: HookInvocationContext) -> HookDispatchResult:
        return await self.service.dispatch(LifecyclePoint.TOOL_BEFORE_EXECUTE, context)

    async def after_tool(self, context: HookInvocationContext) -> HookDispatchResult:
        return await self.service.dispatch(LifecyclePoint.TOOL_AFTER_EXECUTE, context)

    async def on_tool_error(
        self, context: HookInvocationContext, error: BaseException
    ) -> HookDispatchResult:
        return await self.service.dispatch(
            LifecyclePoint.TOOL_ON_ERROR,
            context.model_copy(
                update={"payload": {**context.payload, "error": self._safe_error(error)}}
            ),
        )

    @staticmethod
    def _safe_error(error: BaseException) -> dict[str, Any]:
        return {
            "type": type(error).__name__,
            "code": "framework_callback_exception",
        }


__all__ = ["LangChainHookAdapter"]
