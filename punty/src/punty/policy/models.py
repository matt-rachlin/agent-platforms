from __future__ import annotations

from enum import IntEnum
from typing import Any

from pydantic import Field

from punty.domain import StrictModel


class SideEffectLevel(IntEnum):
    READ_ONLY = 0
    WORKSPACE_WRITE = 10
    EXTERNAL_READ = 20
    EXTERNAL_WRITE = 30
    HOST_CONTROL = 40
    CREDENTIALED_ACTION = 50
    DESTRUCTIVE = 60

    @classmethod
    def parse(cls, value: str) -> SideEffectLevel:
        """Map a declared side-effect name onto its ordered level.

        An unknown name is a typed request error, not a ``KeyError``: this runs on
        the definition-validation path, where a bare lookup failure surfaced as an
        untyped 500 while every other schema violation returned a typed 422.
        """
        levels = {
            "read_only": cls.READ_ONLY,
            "workspace_write": cls.WORKSPACE_WRITE,
            "external_read": cls.EXTERNAL_READ,
            "external_write": cls.EXTERNAL_WRITE,
            "host_control": cls.HOST_CONTROL,
            "credentialed_action": cls.CREDENTIALED_ACTION,
            "destructive": cls.DESTRUCTIVE,
        }
        try:
            return levels[value]
        except (KeyError, TypeError):
            raise ValueError(
                f"Unknown maximum_side_effect {value!r}; expected one of "
                + ", ".join(sorted(levels))
            ) from None


class GrantSet(StrictModel):
    tools: set[str] = Field(default_factory=set)
    mcp_servers: set[str] = Field(default_factory=set)
    api_scopes: set[str] = Field(default_factory=set)
    # Explicit account/connection grants. Knowing or guessing a connection ID is
    # never authorization to use its credentials.
    connection_ids: set[str] = Field(default_factory=set)
    max_side_effect: str = "read_only"
    allow_network: bool = False
    writable_paths: set[str] = Field(default_factory=set)
    readable_paths: set[str] = Field(default_factory=lambda: {"workspace:**"})
    may_spawn_agents: bool = False
    max_children: int = 0


class PolicyDecision(StrictModel):
    allowed: bool
    requires_approval: bool = False
    reason: str
    effective_grants: GrantSet | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
