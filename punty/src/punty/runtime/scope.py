from __future__ import annotations

from typing import Any

from pydantic import ConfigDict, Field, model_validator

from punty.domain import StrictModel
from punty.policy.models import GrantSet


class RuntimeExecutionScope(StrictModel):
    """Immutable, invocation-local ceilings for a bounded runtime turn.

    Durable agent definitions remain the source of identity and their ordinary
    authority.  A scope can only attenuate that authority for one turn; it is
    never written back to the agent instance and cannot be used as a grant.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    authority_kind: str = Field(min_length=1, max_length=80)
    authority_id: str = Field(min_length=1, max_length=200)
    grant_ceiling: GrantSet
    instruction_overlay: str = Field(default="", max_length=2_000_000)
    model_allowlist: set[str] = Field(default_factory=set, max_length=128)
    max_tool_calls: int = Field(default=12, ge=0, le=10_000)
    max_cost_usd: float | None = Field(default=None, ge=0.0, le=100_000.0)
    response_schema: dict[str, Any] | None = None
    hook_bindings: tuple[str, ...] = Field(default=(), max_length=128)
    isolated_history: bool = True

    @model_validator(mode="after")
    def require_unique_hook_bindings(self) -> RuntimeExecutionScope:
        if len(self.hook_bindings) != len(set(self.hook_bindings)):
            raise ValueError("hook_bindings must be unique")
        return self


__all__ = ["RuntimeExecutionScope"]
