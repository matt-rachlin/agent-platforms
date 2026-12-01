from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

from punty.agents.factory import AgentFactory, CompiledAgent
from punty.agents.registry import AgentRegistry
from punty.domain import AgentState
from punty.errors import PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.ids import new_id
from punty.policy.models import GrantSet, SideEffectLevel
from punty.store.base import SqlStore

AttachmentMode = Literal["tool_subagent", "static_subgraph", "dynamic_subgraph"]


@dataclass(frozen=True, slots=True)
class ChildAgentRequest:
    """A parent agent's proposal, per specification 03 section 4.

    A proposal is data. It carries no authority of its own: everything it asks for is
    checked against the parent's effective grants before the Agent Factory is reached.
    """

    name: str
    purpose: str
    base_template: str | None = None
    base_profile: str | None = None
    title: str | None = None
    requested_tools: frozenset[str] = frozenset()
    requested_side_effect: str = "read_only"
    requested_network: bool = False
    requested_may_spawn: bool = False
    requested_max_children: int = 0
    model_profile: str | None = None
    attachment_mode: AttachmentMode = "tool_subagent"
    instructions: str | None = None
    reason_existing_insufficient: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Escalation:
    dimension: str
    requested: Any
    parent_ceiling: Any

    def describe(self) -> str:
        return f"{self.dimension}: requested {self.requested!r}, parent ceiling {self.parent_ceiling!r}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "requested": self.requested,
            "parent_ceiling": self.parent_ceiling,
        }


class CapabilityEscalation(PolicyDenied):
    """A child proposal asked for authority the parent does not hold."""

    def __init__(self, child_name: str, escalations: list[Escalation]) -> None:
        detail = (
            f"Child agent {child_name!r} requested authority beyond the parent's effective "
            f"capability: {'; '.join(item.describe() for item in escalations)}. "
            "Automatic factory escalation is disabled; an operator grant is required."
        )
        super().__init__(detail, {"escalations": [item.as_dict() for item in escalations]})
        self.child_name = child_name
        self.escalations = escalations


def _paths_subset(requested: set[str], ceiling: set[str]) -> bool:
    """A path scope is only allowed when every requested pattern is already granted.

    Pattern subsumption is not inferred: ``workspace:**`` does not silently authorize a
    sibling scope. Equality of patterns is the only accepted proof.
    """
    return requested.issubset(ceiling)


class DynamicAgentSpawner:
    """Creates run-scoped child agents through the Agent Factory.

    This is the only path by which the LangGraph runtime may create an agent. It refuses
    a proposal outright when it exceeds the parent's ceiling rather than quietly reducing
    it, so that an over-broad proposal is visible as ``agent.rejected`` instead of
    disappearing into a silent intersection.
    """

    def __init__(
        self,
        store: SqlStore,
        registry: AgentRegistry,
        factory: AgentFactory,
        journal: EventJournal,
    ) -> None:
        self.store = store
        self.registry = registry
        self.factory = factory
        self.journal = journal

    # -- proposal -> candidate definition -----------------------------------------
    def build_candidate(self, request: ChildAgentRequest, parent: CompiledAgent) -> dict[str, Any]:
        if request.base_template:
            base = deepcopy(self.registry.by_name(request.base_template))
        else:
            base = deepcopy(parent.definition)
        candidate = deepcopy(base)
        candidate["id"] = None
        candidate["version"] = "1.0.0"
        candidate["name"] = request.name
        candidate["title"] = request.title or request.name.replace("-", " ").title()
        candidate["description"] = request.purpose
        candidate["source"] = "ad_hoc"
        candidate["status"] = "draft"
        candidate["base_profile"] = request.base_profile
        candidate["tags"] = sorted({*base.get("tags", []), "ad_hoc"})
        instructions = dict(candidate.get("instructions", {}))
        instructions["system"] = request.instructions or request.purpose
        candidate["instructions"] = instructions
        capabilities = dict(candidate.get("capabilities", {}))
        capabilities["tools"] = sorted(request.requested_tools)
        capabilities["maximum_side_effect"] = request.requested_side_effect
        capabilities["mcp_servers"] = []
        capabilities["api_scopes"] = []
        capabilities["connection_ids"] = []
        candidate["capabilities"] = capabilities
        workspace = dict(candidate.get("workspace", {}))
        workspace["network_profile"] = "egress_allowlist" if request.requested_network else "deny"
        candidate["workspace"] = workspace
        delegation = dict(candidate.get("delegation", {}))
        delegation["may_spawn"] = request.requested_may_spawn
        delegation["max_children"] = request.requested_max_children
        delegation["max_parallel_children"] = min(request.requested_max_children, 4)
        delegation["attachment_modes"] = [request.attachment_mode]
        candidate["delegation"] = delegation
        if request.model_profile:
            model_policy = dict(candidate.get("model_policy", {}))
            model_policy["profile"] = request.model_profile
            candidate["model_policy"] = model_policy
        return candidate

    # -- attenuation check ---------------------------------------------------------
    @staticmethod
    def find_escalations(proposed: GrantSet, parent: GrantSet) -> list[Escalation]:
        escalations: list[Escalation] = []
        extra_tools = proposed.tools - parent.tools
        if extra_tools:
            escalations.append(Escalation("tools", sorted(extra_tools), sorted(parent.tools)))
        extra_mcp = proposed.mcp_servers - parent.mcp_servers
        if extra_mcp:
            escalations.append(
                Escalation("mcp_servers", sorted(extra_mcp), sorted(parent.mcp_servers))
            )
        extra_scopes = proposed.api_scopes - parent.api_scopes
        if extra_scopes:
            escalations.append(
                Escalation("api_scopes", sorted(extra_scopes), sorted(parent.api_scopes))
            )
        extra_connections = proposed.connection_ids - parent.connection_ids
        if extra_connections:
            escalations.append(
                Escalation(
                    "connection_ids", sorted(extra_connections), sorted(parent.connection_ids)
                )
            )
        if SideEffectLevel.parse(proposed.max_side_effect) > SideEffectLevel.parse(
            parent.max_side_effect
        ):
            escalations.append(
                Escalation("max_side_effect", proposed.max_side_effect, parent.max_side_effect)
            )
        if proposed.allow_network and not parent.allow_network:
            escalations.append(Escalation("allow_network", True, False))
        if not _paths_subset(proposed.readable_paths, parent.readable_paths):
            escalations.append(
                Escalation(
                    "readable_paths",
                    sorted(proposed.readable_paths - parent.readable_paths),
                    sorted(parent.readable_paths),
                )
            )
        if not _paths_subset(proposed.writable_paths, parent.writable_paths):
            escalations.append(
                Escalation(
                    "writable_paths",
                    sorted(proposed.writable_paths - parent.writable_paths),
                    sorted(parent.writable_paths),
                )
            )
        if proposed.may_spawn_agents and not parent.may_spawn_agents:
            escalations.append(Escalation("may_spawn_agents", True, False))
        if proposed.max_children > parent.max_children:
            escalations.append(
                Escalation("max_children", proposed.max_children, parent.max_children)
            )
        return escalations

    def existing_child_count(self, parent: CompiledAgent, run_id: str) -> int:
        """Children this parent already owns, counted from durable state only."""
        return sum(
            1
            for instance in self.store.list_agent_instances(run_id)
            if instance.parent_agent_instance_id == parent.instance.id
        )

    def preflight_escalations(
        self, parent: CompiledAgent, run_id: str, *, additional_children: int = 1
    ) -> list[Escalation]:
        """Request-independent delegation ceilings for ``additional_children`` more children.

        A caller that intends to create a batch must check the whole batch here *before*
        materializing anything. Discovering the ceiling part-way through a fan-out leaves
        orphaned instances, allocated worktrees, and stranded tasks behind, which is a
        worse outcome than the refusal it is reporting.
        """
        escalations: list[Escalation] = []
        if not parent.grants.may_spawn_agents:
            escalations.append(Escalation("parent_may_spawn_agents", True, False))
        if "agent.spawn" not in parent.grants.tools:
            escalations.append(
                Escalation("parent_tool_agent_spawn", "agent.spawn", sorted(parent.grants.tools))
            )
        existing = self.existing_child_count(parent, run_id)
        if existing + additional_children > parent.grants.max_children:
            escalations.append(
                Escalation(
                    "child_count", existing + additional_children, parent.grants.max_children
                )
            )
        max_depth = int(parent.definition.get("delegation", {}).get("max_depth", 0))
        depth = self._depth_of(parent.instance.id) + 1
        if depth > max_depth:
            escalations.append(Escalation("max_depth", depth, max_depth))
        return escalations

    def _delegation_escalations(
        self, request: ChildAgentRequest, parent: CompiledAgent, run_id: str
    ) -> list[Escalation]:
        escalations = self.preflight_escalations(parent, run_id, additional_children=1)
        allowed_templates = parent.definition.get("delegation", {}).get("allowed_templates", [])
        template = request.base_template
        if (
            template
            and allowed_templates
            and "*" not in allowed_templates
            and template not in allowed_templates
        ):
            escalations.append(Escalation("allowed_templates", template, sorted(allowed_templates)))
        return escalations

    def _depth_of(self, instance_id: str) -> int:
        depth = 0
        current = self.store.get_agent_instance(instance_id)
        while current.parent_agent_instance_id is not None:
            depth += 1
            current = self.store.get_agent_instance(current.parent_agent_instance_id)
        return depth

    # -- spawn ---------------------------------------------------------------------
    async def spawn(
        self,
        *,
        run_id: str,
        parent: CompiledAgent,
        request: ChildAgentRequest,
        workspace_grants: GrantSet,
        operator_grants: GrantSet,
        correlation_id: str,
        task_id: str | None = None,
    ) -> CompiledAgent:
        workspace_id = self.store.get_run(run_id).workspace_id
        proposal_id = new_id("agentdef")
        await self.journal.append(
            EventAppend(
                event_kind="agent.proposed",
                workspace_id=workspace_id,
                run_id=run_id,
                agent_instance_id=parent.instance.id,
                aggregate=AggregateRef(type="agent_definition", id=proposal_id),
                actor=Actor(type="agent", id=parent.instance.id),
                payload={
                    "name": request.name,
                    "purpose": request.purpose,
                    "base_template": request.base_template,
                    "requested_tools": sorted(request.requested_tools),
                    "requested_side_effect": request.requested_side_effect,
                    "requested_network": request.requested_network,
                    "attachment_mode": request.attachment_mode,
                    "reason_existing_insufficient": request.reason_existing_insufficient,
                },
                correlation_id=correlation_id,
            )
        )
        candidate = self.build_candidate(request, parent)
        proposed = AgentFactory.grants_from_definition(candidate)
        escalations = self.find_escalations(proposed, parent.grants)
        escalations.extend(self._delegation_escalations(request, parent, run_id))
        if escalations:
            error = CapabilityEscalation(request.name, escalations)
            await self.journal.append(
                EventAppend(
                    event_kind="agent.rejected",
                    workspace_id=workspace_id,
                    run_id=run_id,
                    agent_instance_id=parent.instance.id,
                    aggregate=AggregateRef(type="agent_definition", id=proposal_id),
                    actor=Actor(type="system", id="agent_factory"),
                    payload={
                        "name": request.name,
                        "reason": error.detail,
                        "escalations": [item.as_dict() for item in escalations],
                        "parent_agent_instance_id": parent.instance.id,
                    },
                    correlation_id=correlation_id,
                )
            )
            raise error
        compiled = await self.factory.instantiate(
            run_id=run_id,
            definition=candidate,
            parent_agent_instance_id=parent.instance.id,
            workspace_grants=workspace_grants,
            parent_grants=parent.grants,
            operator_grants=operator_grants,
            correlation_id=correlation_id,
            task_id=task_id,
        )
        await self.journal.append(
            EventAppend(
                event_kind="capability.grant_computed",
                workspace_id=workspace_id,
                run_id=run_id,
                agent_instance_id=compiled.instance.id,
                aggregate=AggregateRef(type="agent_instance", id=compiled.instance.id),
                actor=Actor(type="system", id="policy_engine"),
                payload={
                    "parent_agent_instance_id": parent.instance.id,
                    "requested": proposed.model_dump(mode="json"),
                    "effective": compiled.grants.model_dump(mode="json"),
                    "attenuated": sorted(proposed.tools - compiled.grants.tools),
                },
                correlation_id=correlation_id,
            )
        )
        # ``instantiate`` has just created this instance, so ``created`` is the only state
        # it can legitimately be in. Naming it turns a lost race -- the control plane
        # sweeping the run terminal between instantiation and start -- into a refusal the
        # spawning tool call reports, instead of a silent resurrection that hands the
        # caller a "running" child belonging to a run that has already ended.
        self.store.update_agent_state(
            compiled.instance.id, AgentState.RUNNING, expected={AgentState.CREATED}
        )
        await self.journal.append(
            EventAppend(
                event_kind="agent.instance_started",
                workspace_id=workspace_id,
                run_id=run_id,
                agent_instance_id=compiled.instance.id,
                aggregate=AggregateRef(type="agent_instance", id=compiled.instance.id),
                actor=Actor(type="system", id="runtime"),
                payload={
                    "name": compiled.instance.name,
                    "parent": parent.instance.id,
                    "attachment_mode": request.attachment_mode,
                },
                correlation_id=correlation_id,
            )
        )
        return CompiledAgent(
            compiled.definition,
            self.store.get_agent_instance(compiled.instance.id),
            compiled.grants,
        )
