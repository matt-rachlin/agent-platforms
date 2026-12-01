from __future__ import annotations

from punty.policy.models import GrantSet, PolicyDecision, SideEffectLevel


def attenuate_grants(*grant_sets: GrantSet) -> GrantSet:
    """Return the least-privilege intersection of every supplied grant ceiling."""
    if not grant_sets:
        return GrantSet()
    tools = set(grant_sets[0].tools)
    mcp = set(grant_sets[0].mcp_servers)
    api_scopes = set(grant_sets[0].api_scopes)
    connection_ids = set(grant_sets[0].connection_ids)
    readable = set(grant_sets[0].readable_paths)
    writable = set(grant_sets[0].writable_paths)
    for grant in grant_sets[1:]:
        tools.intersection_update(grant.tools)
        mcp.intersection_update(grant.mcp_servers)
        api_scopes.intersection_update(grant.api_scopes)
        connection_ids.intersection_update(grant.connection_ids)
        readable.intersection_update(grant.readable_paths)
        writable.intersection_update(grant.writable_paths)
    min_level = min(SideEffectLevel.parse(grant.max_side_effect) for grant in grant_sets)
    level_name = {
        SideEffectLevel.READ_ONLY: "read_only",
        SideEffectLevel.WORKSPACE_WRITE: "workspace_write",
        SideEffectLevel.EXTERNAL_READ: "external_read",
        SideEffectLevel.EXTERNAL_WRITE: "external_write",
        SideEffectLevel.HOST_CONTROL: "host_control",
        SideEffectLevel.CREDENTIALED_ACTION: "credentialed_action",
        SideEffectLevel.DESTRUCTIVE: "destructive",
    }[min_level]
    return GrantSet(
        tools=tools,
        mcp_servers=mcp,
        api_scopes=api_scopes,
        connection_ids=connection_ids,
        max_side_effect=level_name,
        allow_network=all(grant.allow_network for grant in grant_sets),
        readable_paths=readable,
        writable_paths=writable,
        may_spawn_agents=all(grant.may_spawn_agents for grant in grant_sets),
        max_children=min(grant.max_children for grant in grant_sets),
    )


class PolicyEngine:
    def __init__(self, global_ceiling: GrantSet) -> None:
        self.global_ceiling = global_ceiling

    def compile_child_grants(
        self,
        proposed: GrantSet,
        workspace: GrantSet,
        parent: GrantSet,
        operator: GrantSet,
    ) -> PolicyDecision:
        effective = attenuate_grants(self.global_ceiling, workspace, parent, operator, proposed)
        if proposed.may_spawn_agents and not effective.may_spawn_agents:
            return PolicyDecision(
                allowed=False,
                reason="The proposed child requested delegation authority above the effective parent/workspace ceiling.",
                effective_grants=effective,
            )
        return PolicyDecision(
            allowed=True,
            requires_approval=False,
            reason="Effective grants are the intersection of global, workspace, parent, operator, and proposed grants.",
            effective_grants=effective,
        )

    def validate_global_references(self, proposed: GrantSet) -> None:
        """Reject stale or guessed capability identifiers instead of silently dropping them."""

        missing = {
            "tools": sorted(proposed.tools - self.global_ceiling.tools),
            "connections": sorted(proposed.connection_ids - self.global_ceiling.connection_ids),
            "mcp_servers": sorted(proposed.mcp_servers - self.global_ceiling.mcp_servers),
            "api_scopes": sorted(proposed.api_scopes - self.global_ceiling.api_scopes),
        }
        violations = [
            f"{category}: {', '.join(values)}" for category, values in missing.items() if values
        ]
        if violations:
            raise ValueError(
                "Agent definition references unavailable or disabled capabilities ("
                + "; ".join(violations)
                + ")"
            )

    def evaluate_tool(
        self,
        effective: GrantSet,
        tool_name: str,
        side_effect: str,
        needs_network: bool,
    ) -> PolicyDecision:
        if tool_name not in effective.tools:
            return PolicyDecision(
                allowed=False, reason=f"Tool {tool_name!r} is outside the effective capability set."
            )
        requested_level = SideEffectLevel.parse(side_effect)
        ceiling = SideEffectLevel.parse(effective.max_side_effect)
        if requested_level > ceiling:
            return PolicyDecision(
                allowed=False,
                reason=f"Tool side effect {side_effect} exceeds {effective.max_side_effect}.",
            )
        if needs_network and not effective.allow_network:
            return PolicyDecision(
                allowed=False,
                requires_approval=True,
                reason="Network egress is not included in the current grant and requires an operator decision.",
                effective_grants=effective,
            )
        requires_approval = requested_level >= SideEffectLevel.EXTERNAL_WRITE
        return PolicyDecision(
            allowed=True,
            requires_approval=requires_approval,
            reason="Tool is allowed by effective grants."
            if not requires_approval
            else "Tool is allowed but its side effect class requires approval.",
            effective_grants=effective,
        )
