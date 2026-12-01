from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from punty.errors import InvalidDefinition, PolicyDenied
from punty.hooks.errors import SandboxedHookExecutionFailed, sandbox_diagnostics
from punty.hooks.models import HookInvocationContext, HookManifest, HookResult
from punty.ids import new_id
from punty.tools.models import ToolRequest, WorkspacePlatformToolRequest

HookHandler = Callable[
    [HookInvocationContext],
    HookResult | dict[str, Any] | Awaitable[HookResult | dict[str, Any]],
]


class HookExecutor(Protocol):
    async def execute(
        self, manifest: HookManifest, context: HookInvocationContext
    ) -> HookResult: ...


class StructuredHookRunner(Protocol):
    async def invoke(self, request: dict[str, Any]) -> dict[str, Any]: ...


class GovernedHookBroker(Protocol):
    async def invoke_platform_tool(
        self,
        request: ToolRequest,
    ) -> dict[str, Any]: ...

    async def invoke_workspace_platform_tool(
        self,
        request: WorkspacePlatformToolRequest,
    ) -> dict[str, Any]: ...


class BrokeredHookRunner:
    """Execute project Hook code only through the governed sandbox Tool contract."""

    def __init__(self, broker: GovernedHookBroker) -> None:
        self.broker = broker

    async def invoke(self, request: dict[str, Any]) -> dict[str, Any]:
        context = HookInvocationContext.model_validate(request.get("context"))
        if (context.run_id is None) != (context.agent_instance_id is None):
            raise PolicyDenied(
                "Sandboxed Hook authority must be either an agent/run pair or workspace scope"
            )
        if context.run_id is None:
            outcome = await self.broker.invoke_workspace_platform_tool(
                WorkspacePlatformToolRequest(
                    tool_call_id=new_id("toolcall"),
                    workspace_id=context.workspace_id,
                    tool_name="hook.execute",
                    arguments=request,
                    correlation_id=context.correlation_id,
                    causation_id=context.causation_id,
                )
            )
        else:
            assert context.agent_instance_id is not None
            outcome = await self.broker.invoke_platform_tool(
                ToolRequest(
                    tool_call_id=new_id("toolcall"),
                    workspace_id=context.workspace_id,
                    run_id=context.run_id,
                    agent_instance_id=context.agent_instance_id,
                    tool_name="hook.execute",
                    arguments=request,
                    correlation_id=context.correlation_id,
                    causation_id=context.causation_id,
                ),
            )
        decision = outcome.get("decision")
        if not isinstance(decision, dict) or not decision.get("allowed"):
            raise PolicyDenied("Sandboxed Hook execution was not authorized")
        result = outcome.get("result")
        if not isinstance(result, dict) or result.get("status") != "succeeded":
            # A bare RuntimeError here became an untyped HTTP 500 on the operator test
            # and simulate routes and left no recoverable cause anywhere. The typed
            # error carries bounded, redacted sandbox diagnostics instead.
            raise SandboxedHookExecutionFailed(sandbox_diagnostics(result))
        structured = result.get("structured_value")
        if not isinstance(structured, dict):
            raise InvalidDefinition("Sandboxed Hook returned no structured result")
        return structured


class BuiltinHookExecutor:
    """Runs only explicitly registered, audited in-process handlers."""

    def __init__(self) -> None:
        self._handlers: dict[str, HookHandler] = {}

    def register(self, handler_ref: str, handler: HookHandler) -> None:
        if handler_ref in self._handlers:
            raise ValueError(f"Builtin Hook handler {handler_ref!r} is already registered")
        self._handlers[handler_ref] = handler

    async def execute(self, manifest: HookManifest, context: HookInvocationContext) -> HookResult:
        handler = self._handlers.get(manifest.execution.handler_ref)
        if handler is None:
            raise InvalidDefinition(
                f"Unknown builtin Hook handler {manifest.execution.handler_ref!r}"
            )
        value = handler(context)
        if inspect.isawaitable(value):
            value = await value
        return value if isinstance(value, HookResult) else HookResult.model_validate(value)


class IsolatedHookExecutor:
    """Structured boundary for service and sandbox runners.

    The control-plane process never launches a shell or imports project code. The
    configured runner must be the Tool Broker/sandbox service (or another governed
    service adapter) and receives JSON-only input.
    """

    def __init__(self, runner: StructuredHookRunner) -> None:
        self.runner = runner

    async def execute(self, manifest: HookManifest, context: HookInvocationContext) -> HookResult:
        response = await self.runner.invoke(
            {
                "handler_ref": manifest.execution.handler_ref,
                "hook": {
                    "hook_id": manifest.hook_id,
                    "version": manifest.version,
                    "lifecycle_point": manifest.lifecycle_point.value,
                    "kind": manifest.kind.value,
                    "handler_sha256": manifest.execution.handler_sha256,
                    "handler_git_blob": manifest.execution.handler_git_blob,
                    "handler_git_commit": manifest.execution.handler_git_commit,
                },
                "context": context.model_dump(mode="json"),
                "policy": {
                    "required_capabilities": manifest.required_capabilities,
                    "declared_secret_ref_count": len(manifest.secret_refs),
                    "timeout_ms": manifest.execution.timeout_ms,
                },
            }
        )
        return HookResult.model_validate(response)


__all__ = [
    "BrokeredHookRunner",
    "BuiltinHookExecutor",
    "GovernedHookBroker",
    "HookExecutor",
    "HookHandler",
    "IsolatedHookExecutor",
    "StructuredHookRunner",
]
