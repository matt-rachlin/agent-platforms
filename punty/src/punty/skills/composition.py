from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Literal, cast

from punty.agents.factory import AgentFactory
from punty.agents.registry import AgentRegistry
from punty.domain import (
    ApprovalAuthoritySummary,
    ApprovalIntent,
    ApprovalResource,
    ApprovalTarget,
    WorkspaceState,
    WorkspaceTrustState,
    approval_request_sha256,
    approval_requested_event_payload,
)
from punty.errors import Conflict, InvalidDefinition, NotFound, PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.hooks.commands import CommandHookLifecycle
from punty.hooks.service import HookService
from punty.models.gateway import ModelGateway
from punty.models.redaction import redact_text
from punty.policy.engine import PolicyEngine, attenuate_grants
from punty.policy.models import GrantSet
from punty.runtime import RuntimeAdapter
from punty.skills.builtins import install_builtin_skills
from punty.skills.compiler import SkillCompiler
from punty.skills.evaluation import (
    BrokeredSkillEvaluator,
    SkillEvaluationService,
    SkillEvaluationSuite,
    SkillEvaluationSuiteRegistry,
)
from punty.skills.eventing import SkillEventEmitter
from punty.skills.execution import RuntimeSkillExecutor, WorkflowHandler
from punty.skills.invocation import (
    ApprovalRequester,
    DelegateSkillAdapter,
    InlineSkillAdapter,
    SkillInvocationService,
    WorkflowSkillAdapter,
)
from punty.skills.models import (
    SkillCatalogEntry,
    SkillConsentProjection,
    SkillExecutionMode,
    SkillInvocationRecord,
    SkillInvocationState,
    SkillManifest,
)
from punty.skills.platform import SkillPlatform
from punty.skills.registry import SkillRegistry
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver
from punty.skills.workflows import (
    BrokeredFocusedTestWorkflow,
    SkillWorkflowRegistry,
)
from punty.store.base import SqlStore
from punty.store.executor import offload_in_transaction
from punty.tools.broker import ToolBroker
from punty.workspace.authority import require_active_trusted_workspace

_logger = logging.getLogger(__name__)

_MISSING_SELECTOR = object()
ApprovalSideEffect = Literal[
    "read_only",
    "workspace_write",
    "external_read",
    "external_write",
    "host_control",
    "credentialed_action",
    "destructive",
]


def _approval_side_effect(value: str) -> ApprovalSideEffect:
    if value not in {
        "read_only",
        "workspace_write",
        "external_read",
        "external_write",
        "host_control",
        "credentialed_action",
        "destructive",
    }:
        raise PolicyDenied("Skill effective authority has an unknown side-effect level")
    return cast(ApprovalSideEffect, value)


def _skill_selector(arguments: dict[str, object], path: str) -> object:
    value: object = arguments
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part, _MISSING_SELECTOR)
        elif isinstance(value, list) and part.isdigit():
            index = int(part)
            value = value[index] if index < len(value) else _MISSING_SELECTOR
        else:
            return _MISSING_SELECTOR
        if value is _MISSING_SELECTOR:
            return value
    return value


def _skill_selector_text(value: object, path: str) -> str:
    if not isinstance(value, str | int | float | bool):
        raise PolicyDenied(f"Skill consent selector {path!r} is not a bounded scalar")
    text = str(value).strip()
    if (
        not text
        or len(text) > 300
        or any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in text)
    ):
        raise PolicyDenied(f"Skill consent selector {path!r} is unsafe")
    if redact_text(text) != text:
        raise PolicyDenied(f"Skill consent selector {path!r} resembles credential material")
    return text


def _compile_skill_target(
    projection: SkillConsentProjection,
    invocation: SkillInvocationRecord,
) -> ApprovalTarget:
    if redact_text(projection.target_label) != projection.target_label:
        raise PolicyDenied("Skill consent target label resembles credential material")
    selected: dict[str, object] = {}
    if projection.context is not None:
        contexts = {
            "workspace": invocation.workspace_id,
            "run": invocation.run_id,
            "agent": invocation.agent_instance_id,
        }
        value = contexts[projection.context]
        if value is None:
            raise PolicyDenied("Skill consent context target is unavailable")
        selected[f"context.{projection.context}"] = value
    else:
        for path in projection.selector_paths:
            selected_value = _skill_selector(invocation.arguments, path)
            if selected_value is _MISSING_SELECTOR:
                raise PolicyDenied(f"Skill consent selector {path!r} is missing")
            selected[path] = selected_value
    target_id = " · ".join(_skill_selector_text(value, path) for path, value in selected.items())
    if len(target_id) > 500:
        raise PolicyDenied("Skill consent target exceeds its display bound")
    operation: str | None = None
    if projection.operation_path is not None:
        operation_value = _skill_selector(invocation.arguments, projection.operation_path)
        if operation_value is _MISSING_SELECTOR:
            raise PolicyDenied("Skill consent operation selector is missing")
        operation = _skill_selector_text(operation_value, projection.operation_path)
    fingerprinted = dict(selected)
    for path in projection.fingerprint_paths:
        fingerprint_value = _skill_selector(invocation.arguments, path)
        if fingerprint_value is not _MISSING_SELECTOR:
            fingerprinted[path] = fingerprint_value
    return ApprovalTarget(
        type=projection.target_type,
        id=target_id,
        label=projection.target_label,
        operation=operation,
        selector_sha256=approval_request_sha256(fingerprinted),
    )


class SharedSkillApprovalRequester(ApprovalRequester):
    """Atomically bind a bounded approval to its exact Skill invocation."""

    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        repository: SkillRepository,
        events: SkillEventEmitter,
    ) -> None:
        self.store = store
        self.journal = journal
        self.repository = repository
        self.events = events

    async def request(
        self,
        invocation: SkillInvocationRecord,
        entry: SkillCatalogEntry,
        effective_grants: GrantSet,
        approval_class: str,
    ) -> str:
        raise RuntimeError("shared Skill approvals require atomic request_and_bind")

    async def request_and_bind(
        self,
        invocation: SkillInvocationRecord,
        entry: SkillCatalogEntry,
        effective_grants: GrantSet,
        approval_class: str,
        *,
        actor: Actor,
        trusted: bool,
        policy_reason: str,
    ) -> SkillInvocationRecord:
        require_active_trusted_workspace(
            self.store,
            invocation.workspace_id,
            operation="Skill approval request",
        )
        approval_id = f"approval_{invocation.id}"
        arguments_sha256 = approval_request_sha256(invocation.arguments)
        manifest = entry.version.manifest
        if redact_text(manifest.title) != manifest.title:
            raise PolicyDenied("Skill approval title resembles credential material")
        side_effect = manifest.capability_policy.maximum_side_effect
        projection = manifest.consent_projection
        if (
            projection is not None
            and redact_text(projection.review_summary) != projection.review_summary
        ):
            raise PolicyDenied("Skill consent review summary resembles credential material")
        affected_target = (
            None if projection is None else _compile_skill_target(projection, invocation)
        )
        if side_effect != "read_only" and affected_target is None:
            raise PolicyDenied(
                "Side-effecting Skill approval has no complete safe target projection"
            )
        authority = ApprovalAuthoritySummary(
            tools=tuple(sorted(effective_grants.tools)),
            max_side_effect=_approval_side_effect(effective_grants.max_side_effect),
            allow_network=effective_grants.allow_network,
            readable_scopes=tuple(sorted(effective_grants.readable_paths)),
            writable_scopes=tuple(sorted(effective_grants.writable_paths)),
            connection_refs=tuple(sorted(effective_grants.connection_ids)),
            network_scope="allowed" if effective_grants.allow_network else "deny",
        )
        review_summary = (
            "Review the immutable Skill version and bounded effective authority."
            if projection is None
            else projection.review_summary
        )
        intent = ApprovalIntent(
            producer="skill_platform",
            kind="skill_invocation",
            continuation_kind="skill",
            continuation_id=invocation.id,
            actor_type=actor.type,
            actor_id=actor.id,
            workspace_id=invocation.workspace_id,
            run_id=invocation.run_id,
            agent_instance_id=invocation.agent_instance_id,
            action="skill.invoke",
            resource=ApprovalResource(
                type="skill_version",
                id=entry.version.id,
                name=f"/{entry.version.command}",
                version=entry.version.semantic_version,
                operation="skill.invoke",
                authority_class=approval_class,
                side_effect=side_effect,
                invocation_id=invocation.id,
                arguments_sha256=arguments_sha256,
                affected_target=affected_target,
                authority=authority,
            ),
            request_sha256=approval_request_sha256(
                {
                    "skill_id": entry.definition.id,
                    "skill_version_id": entry.version.id,
                    "skill_invocation_id": invocation.id,
                    "arguments": invocation.arguments,
                    "approval_class": approval_class,
                    "effective_capabilities": effective_grants.model_dump(mode="json"),
                }
            ),
        )
        approval_event = None
        invocation_event = None

        # Offloaded whole: the approval, the invocation's binding to it, and both
        # canonical events must commit together. Split apart, a crash could bind an
        # invocation to an approval that does not exist, or record an approval no
        # invocation is waiting on.
        def _unit() -> tuple[SkillInvocationRecord, EventEnvelope, EventEnvelope]:
            with self.store.unit_of_work():
                approval = self.store.create_approval(
                    invocation.workspace_id,
                    invocation.run_id,
                    "skill_invocation",
                    f"Approve /{entry.version.command}",
                    f"{review_summary} Authorize one exact invocation of "
                    f"/{entry.version.command} with {approval_class} authority.",
                    intent.model_dump(mode="json"),
                    approval_id=approval_id,
                    continuation_kind="skill",
                    continuation_id=invocation.id,
                )
                updated = self.repository.transition_invocation(
                    invocation.id,
                    from_states={SkillInvocationState.VALIDATED},
                    to_state=SkillInvocationState.APPROVAL_REQUIRED,
                    effective_capabilities=effective_grants.model_dump(mode="json"),
                    approval_id=approval.id,
                )
                approval_event = self.journal.append_sync(
                    EventAppend(
                        event_kind="approval.requested",
                        workspace_id=invocation.workspace_id,
                        run_id=invocation.run_id,
                        agent_instance_id=invocation.agent_instance_id,
                        aggregate=AggregateRef(type="approval", id=approval.id),
                        actor=Actor(type="system", id="skill_platform"),
                        payload=approval_requested_event_payload(approval, intent),
                        correlation_id=invocation.correlation_id,
                    )
                )
                invocation_event = self.events.append(
                    "skill.invocation_approval_required",
                    workspace_id=updated.workspace_id,
                    aggregate_type="skill_invocation",
                    aggregate_id=updated.id,
                    actor=actor,
                    run_id=updated.run_id,
                    agent_instance_id=updated.agent_instance_id,
                    correlation_id=updated.correlation_id,
                    payload={
                        "skill_id": updated.skill_id,
                        "skill_version_id": updated.skill_version_id,
                        "skill_invocation_id": updated.id,
                        "semantic_version": entry.version.semantic_version,
                        "definition_version": entry.definition.version,
                        "state": updated.state.value,
                        "approval_id": updated.approval_id,
                        "error": updated.error,
                        "effective_capabilities": updated.effective_capabilities,
                        "workspace_trusted": trusted,
                        "policy_reason": policy_reason,
                    },
                )
                return updated, approval_event, invocation_event

        updated, approval_event, invocation_event = await offload_in_transaction(self.store, _unit)
        # Published only after the transaction has landed, and returned as a triple
        # rather than narrowed by an assert that python -O would strip.
        await self.journal.hub.publish(approval_event)
        await self.events.publish(invocation_event)
        return updated


def _reference_validator(
    *,
    policy: PolicyEngine,
    hooks: HookService,
    agents: AgentRegistry,
    models: ModelGateway,
    workflow_refs: set[str],
    known_tool_refs: set[str],
) -> Callable[[SkillManifest], None]:
    model_refs = {
        reference
        for entry in models.list_catalog()
        for reference in (entry.model, f"{entry.provider}/{entry.model}")
    }

    def validate(manifest: SkillManifest) -> None:
        missing_tools = sorted(set(manifest.capability_policy.required) - known_tool_refs)
        if missing_tools:
            raise InvalidDefinition("Skill references unknown tools: " + ", ".join(missing_tools))
        try:
            # A registered but deployment-disabled tool is a valid immutable
            # reference and remains visibly unavailable at invocation time. Other
            # authority references must still exist in the live global ceiling.
            policy.validate_global_references(
                manifest.capability_policy.as_grants().model_copy(update={"tools": set()})
            )
        except ValueError as exc:
            raise InvalidDefinition(str(exc)) from exc
        for hook_id in manifest.hook_bindings:
            try:
                hooks.repository.get(hook_id)
            except NotFound as exc:
                raise InvalidDefinition(f"Skill references unknown Hook {hook_id!r}") from exc
        missing_models = sorted(set(manifest.allowed_models) - model_refs)
        if missing_models:
            raise InvalidDefinition(
                "Skill references unavailable models: " + ", ".join(missing_models)
            )
        if manifest.execution.agent_profile_ref is not None:
            reference = manifest.execution.agent_profile_ref
            try:
                if reference.startswith("agent://"):
                    agents.by_name(reference.removeprefix("agent://"))
                else:
                    agents.get(reference)
            except NotFound as exc:
                raise InvalidDefinition(
                    f"Skill references unknown agent profile {reference!r}"
                ) from exc
        if (
            manifest.execution.workflow_ref is not None
            and manifest.execution.workflow_ref not in workflow_refs
        ):
            raise InvalidDefinition(
                f"Skill references unavailable workflow {manifest.execution.workflow_ref!r}"
            )
        for label, policy_reference in (
            ("tool policy", manifest.tool_policy_ref),
            ("context policy", manifest.context_policy_ref),
            ("memory policy", manifest.memory_policy_ref),
        ):
            if policy_reference is not None:
                raise InvalidDefinition(
                    f"Skill {label} reference {policy_reference!r} has no configured registry"
                )

    return validate


def build_skill_platform(
    *,
    store: SqlStore,
    journal: EventJournal,
    policy: PolicyEngine,
    hooks: HookService,
    agents: AgentRegistry,
    factory: AgentFactory,
    models: ModelGateway,
    runtime: RuntimeAdapter,
    tool_broker: ToolBroker,
    global_ceiling: GrantSet,
    workflows: Mapping[str, WorkflowHandler] | None = None,
) -> SkillPlatform:
    """Compose Skills from live authority services and bounded runtime ports."""

    workflow_registry = SkillWorkflowRegistry()
    focused_test = BrokeredFocusedTestWorkflow(tool_broker)
    workflow_registry.register(
        focused_test.reference,
        focused_test,
        availability=focused_test.availability,
    )
    workflow_registry.register_many(workflows or {})

    execution_host = RuntimeSkillExecutor(
        store=store,
        journal=journal,
        runtime=runtime,
        factory=factory,
        agents=agents,
        hooks=hooks,
        workflows=workflow_registry,
    )

    def trusted(workspace_id: str) -> bool:
        workspace = store.get_workspace(workspace_id)
        return (
            workspace.trust_state is WorkspaceTrustState.TRUSTED
            and workspace.state is WorkspaceState.ACTIVE
        )

    def invoker_grants(agent_instance_id: str | None) -> GrantSet:
        if agent_instance_id is None:
            return global_ceiling
        chain = []
        current = store.get_agent_instance(agent_instance_id)
        while True:
            chain.append(current)
            if current.parent_agent_instance_id is None:
                break
            current = store.get_agent_instance(current.parent_agent_instance_id)
        effective = global_ceiling
        for instance in reversed(chain):
            definition = store.get_agent_definition(instance.definition_id)
            effective = attenuate_grants(
                effective,
                AgentFactory.grants_from_definition(definition),
                global_ceiling,
            )
        return effective.model_copy(
            update={"tools": effective.tools & store.get_effective_grants(agent_instance_id)}
        )

    emitter = SkillEventEmitter(journal)
    known_tool_refs = {item.name for item in tool_broker.registry.list()}
    compiler = SkillCompiler(
        reference_validator=_reference_validator(
            policy=policy,
            hooks=hooks,
            agents=agents,
            models=models,
            workflow_refs=execution_host.workflow_refs,
            known_tool_refs=known_tool_refs,
        )
    )
    repository = SkillRepository(store)
    # Hydrating a built-in is deployment configuration, not a correctness invariant.
    # It used to raise Conflict straight out of build_state when an existing row
    # occupied a built-in's id with a different identity — or carried the same
    # version with different content — which made the whole control plane
    # unbootable over one shadowed Skill, with no remedy short of database surgery.
    # A collision means the built-in is unavailable, not that authority is unsound:
    # degrade loudly and keep serving.
    builtin_skill_degradations = _install_builtins_degrading(repository, compiler)
    resolver = SkillResolver(repository)
    registry = SkillRegistry(repository, compiler, resolver, emitter, trusted)
    invocations = SkillInvocationService(
        repository,
        resolver,
        emitter,
        trusted,
        {
            SkillExecutionMode.INLINE: InlineSkillAdapter(execution_host.execute_inline),
            SkillExecutionMode.DELEGATE: DelegateSkillAdapter(execution_host.execute_delegate),
            SkillExecutionMode.WORKFLOW: WorkflowSkillAdapter(execution_host.execute_workflow),
        },
        SharedSkillApprovalRequester(store, journal, repository, emitter),
    )
    evaluation_suites = SkillEvaluationSuiteRegistry(
        [
            SkillEvaluationSuite(
                reference="eval://test-skill-v2",
                tool_name="test.run",
                arguments={"max_failures": 1, "timeout_seconds": 300},
            )
        ]
    )
    evaluator = BrokeredSkillEvaluator(tool_broker, evaluation_suites)
    evaluations = SkillEvaluationService(
        repository,
        emitter,
        trusted,
        evaluator,
    )

    def availability(entry: SkillCatalogEntry) -> str | None:
        reasons: list[str] = []
        missing = sorted(
            set(entry.version.manifest.capability_policy.required) - global_ceiling.tools
        )
        if missing:
            reasons.append("deployment capabilities are unavailable: " + ", ".join(missing))
        workflow_ref = entry.version.manifest.execution.workflow_ref
        if workflow_ref is not None:
            readiness = execution_host.workflow_availability(workflow_ref)
            if not readiness.available:
                reasons.extend(readiness.reasons)
        return "; ".join(dict.fromkeys(reasons)) or None

    return SkillPlatform(
        registry,
        invocations,
        evaluations,
        invoker_grants,
        lambda _workspace_id: global_ceiling,
        command_hooks=CommandHookLifecycle(hooks),
        availability_provider=availability,
        degraded_builtins=builtin_skill_degradations,
    )


def _install_builtins_degrading(
    repository: SkillRepository,
    compiler: SkillCompiler,
) -> tuple[str, ...]:
    """Hydrate built-in Skills, reporting collisions instead of refusing to start.

    A collision means an existing definition occupies a built-in's stable id with a
    different identity, or the same version with different immutable content. Both
    are deployment-data conditions an operator can resolve at leisure; neither makes
    the control plane's authority unsound, so neither justifies refusing to boot.
    """

    try:
        install_builtin_skills(repository, compiler)
    except Conflict as error:
        _logger.error(
            "built-in Skill hydration degraded; the control plane is starting without it",
            extra={"reason": str(error)},
        )
        return (str(error),)
    return ()


__all__ = ["SharedSkillApprovalRequester", "build_skill_platform"]
