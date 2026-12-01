from __future__ import annotations

from time import monotonic

from punty.execution.backends.base import ExecutionBackend
from punty.execution.models import ExecutionEnvelope, ExecutionResult, ExecutionState
from punty.time import iso_now
from punty.tools.platform import ToolPlatformService
from punty.tools.registry import ToolRegistry


class ConnectorExecutor(ExecutionBackend):
    name = "connector"

    def __init__(self, registry: ToolRegistry, platform: ToolPlatformService) -> None:
        self.registry = registry
        self.platform = platform

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        started_at = iso_now()
        started = monotonic()
        manifest = self.registry.get(envelope.tool_name)
        try:
            value = await self.platform.invoke(manifest, envelope)
            status = ExecutionState.SUCCEEDED
            error = None
        except Exception as exception:  # noqa: BLE001 - connector failure is structured
            value = None
            status = ExecutionState.FAILED
            error = {
                "code": type(exception).__name__,
                "message": self.platform._safe_error(exception),
            }
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=status,
            structured_value=value,
            trust="untrusted",
            started_at=started_at,
            completed_at=iso_now(),
            duration_ms=max(0, int((monotonic() - started) * 1000)),
            error=error,
        )

    async def health(self) -> dict[str, object]:
        return {
            "backend": self.name,
            "available": True,
            "registered_handlers": sorted(self.platform.handlers),
        }


__all__ = ["ConnectorExecutor"]
