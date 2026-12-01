from __future__ import annotations

from typing import Protocol, runtime_checkable

from punty.domain import ReasoningEffort
from punty.runtime.scope import RuntimeExecutionScope


@runtime_checkable
class RuntimeAdapter(Protocol):
    """The contract the control plane depends on.

    Both the deterministic demo runtime and the LangGraph runtime satisfy it, so the
    control plane never learns which one is mounted. Selecting a runtime is a deployment
    decision, not an API change.
    """

    def submit_message(
        self,
        run_id: str,
        content: str,
        mode: str = "execute",
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> None: ...

    async def process_message(
        self,
        run_id: str,
        content: str,
        mode: str,
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None: ...

    def validate_reasoning_effort(
        self,
        run_id: str,
        effort: ReasoningEffort | None,
        addressed_agent_id: str | None = None,
    ) -> None: ...

    def submit_approval_result(self, approval_id: str) -> None: ...

    async def resume_after_approval(self, approval_id: str) -> None: ...


__all__ = ["RuntimeAdapter", "RuntimeExecutionScope"]
