from __future__ import annotations

from collections.abc import Callable

from punty.domain import (
    AgentState,
    ApprovalIntent,
    ApprovalState,
    ApprovalView,
    RunState,
    WorkspaceState,
    approval_request_sha256,
)
from punty.errors import Conflict, PolicyDenied
from punty.events.models import Actor
from punty.hooks.commands import CommandHookLifecycle
from punty.policy.models import GrantSet
from punty.skills.evaluation import SkillEvaluationService
from punty.skills.invocation import SkillInvocationService
from punty.skills.models import (
    SkillApiInvokeRequest,
    SkillCatalogEntry,
    SkillCatalogSummary,
    SkillCreateRequest,
    SkillDefinitionRecord,
    SkillDeleteResult,
    SkillEvaluationRecord,
    SkillInvocationRecord,
    SkillInvocationState,
    SkillInvokeRequest,
    SkillResolution,
    SkillResolveContext,
    SkillResolveRequest,
    SkillScope,
    SkillStateChangeRequest,
    SkillStatus,
    SkillTestRequest,
    SkillVersionCreateRequest,
)
from punty.skills.registry import SkillRegistry
from punty.store.base import SqlStore
from punty.workspace.authority import require_active_trusted_workspace

GrantProvider = Callable[[str | None], GrantSet]
WorkspaceGrantProvider = Callable[[str], GrantSet]
ActorProvider = Callable[[], Actor]
SkillAvailabilityProvider = Callable[[SkillCatalogEntry], str | None]


def _require_skill_approval_intent(
    approval: ApprovalView,
    invocation: SkillInvocationRecord,
) -> ApprovalIntent:
    """Validate the structural consent binding before immutable Skill content."""

    try:
        intent = ApprovalIntent.model_validate(approval.details)
    except ValueError as error:
        raise Conflict("Skill approval is missing its bounded consent intent") from error
    if (
        intent.producer != "skill_platform"
        or intent.kind != "skill_invocation"
        or intent.continuation_kind != "skill"
        or intent.continuation_id != invocation.id
        or intent.workspace_id != invocation.workspace_id
        or intent.run_id != invocation.run_id
        or intent.agent_instance_id != invocation.agent_instance_id
        or intent.action != "skill.invoke"
        or intent.resource.type != "skill_version"
        or intent.resource.id != invocation.skill_version_id
        or intent.resource.operation != "skill.invoke"
        or intent.resource.invocation_id != invocation.id
        or intent.resource.arguments_sha256 != approval_request_sha256(invocation.arguments)
        or approval.continuation_id != intent.continuation_id
        or approval.kind != "skill_invocation"
    ):
        raise Conflict("Skill approval does not own this exact invocation")
    return intent


class SkillPlatform:
    """Composition root consumed by transports; providers derive authority server-side."""

    def __init__(
        self,
        registry: SkillRegistry,
        invocations: SkillInvocationService,
        evaluations: SkillEvaluationService,
        grant_provider: GrantProvider,
        workspace_grant_provider: WorkspaceGrantProvider,
        actor_provider: ActorProvider | None = None,
        command_hooks: CommandHookLifecycle | None = None,
        availability_provider: SkillAvailabilityProvider | None = None,
        degraded_builtins: tuple[str, ...] = (),
    ) -> None:
        self.registry = registry
        self.invocations = invocations
        self.evaluations = evaluations
        self.grant_provider = grant_provider
        self.workspace_grant_provider = workspace_grant_provider
        self.actor_provider = actor_provider or (lambda: Actor(type="operator", id="user_local"))
        self.command_hooks = command_hooks or CommandHookLifecycle(None)
        self.availability_provider = availability_provider or (lambda _entry: None)
        #: Built-ins that could not be hydrated because existing rows occupy their
        #: identity. Surfaced in health so the degradation is visible rather than
        #: silently absent from the catalogue.
        self.degraded_builtins = degraded_builtins

    @property
    def store(self) -> SqlStore:
        return self.registry.repository.store

    def _validate_context(
        self,
        workspace_id: str | None,
        run_id: str | None,
        agent_instance_id: str | None = None,
    ) -> None:
        if workspace_id is not None:
            self.store.get_workspace(workspace_id)
        if run_id is not None:
            if workspace_id is None:
                raise Conflict("a run-scoped Skill command requires workspace_id")
            run = self.store.get_run(run_id)
            if run.workspace_id != workspace_id:
                raise PolicyDenied("Skill run belongs to another workspace")
            if run.state in {
                RunState.COMPLETED,
                RunState.FAILED,
                RunState.CANCEL_REQUESTED,
                RunState.CANCELLED,
            }:
                raise PolicyDenied("Skill execution run is terminal or cancelling")
        if agent_instance_id is not None:
            if run_id is None:
                raise Conflict("an agent Skill invocation requires run_id")
            agent = self.store.get_agent_instance(agent_instance_id)
            if agent.run_id != run_id:
                raise PolicyDenied("Skill invoker does not belong to the command run")
            if agent.state in {
                AgentState.COMPLETED,
                AgentState.FAILED,
                AgentState.CANCELLED,
                AgentState.EXPIRED,
            }:
                raise PolicyDenied("Skill execution agent is terminal")

    def list_skills(
        self,
        workspace_id: str | None,
        run_id: str | None,
        statuses: set[SkillStatus] | None,
    ) -> list[SkillCatalogSummary]:
        self._validate_context(workspace_id, run_id)
        actor_id = self.actor_provider().id
        if workspace_id is None:
            return [
                item.model_copy(
                    update={
                        "available": False,
                        "unavailable_reason": (
                            "workspace context is required to determine runtime availability"
                        ),
                    }
                )
                for item in self.registry.list_summaries(
                    user_id=actor_id,
                    run_id=run_id,
                    statuses=statuses,
                )
            ]
        workspace = self.store.get_workspace(workspace_id)
        trusted = self.registry.trust_provider(workspace_id)
        if not trusted or workspace.state is not WorkspaceState.ACTIVE:
            reason = (
                "workspace is archived"
                if workspace.state is not WorkspaceState.ACTIVE
                else "current workspace trust is required"
            )
            return [
                item.model_copy(update={"available": False, "unavailable_reason": reason})
                for item in self.registry.list_summaries(
                    workspace_id=workspace_id,
                    user_id=actor_id,
                    run_id=run_id,
                    statuses=statuses,
                )
            ]
        entries = self.registry.list(
            workspace_id=workspace_id,
            user_id=actor_id,
            run_id=run_id,
            statuses=statuses,
        )
        return [
            SkillCatalogSummary.from_entry(
                entry,
                available=(not bool(self._unavailable_reason(entry, workspace_id, trusted))),
                unavailable_reason=self._unavailable_reason(
                    entry,
                    workspace_id,
                    trusted,
                ),
            )
            for entry in entries
        ]

    def _unavailable_reason(
        self,
        entry: SkillCatalogEntry,
        workspace_id: str | None,
        trusted: bool,
    ) -> str | None:
        if workspace_id is not None:
            workspace = self.store.get_workspace(workspace_id)
            if workspace.state is not WorkspaceState.ACTIVE:
                return "workspace is archived"
            if not trusted:
                return "current workspace trust is required"
        elif entry.definition.scope in {SkillScope.WORKSPACE, SkillScope.RUN}:
            return "workspace context is required"
        return self.availability_provider(entry)

    def get_skill(
        self, skill_id: str, workspace_id: str | None, run_id: str | None
    ) -> SkillCatalogEntry:
        self._validate_context(workspace_id, run_id)
        if workspace_id is None:
            raise Conflict("loading Skill content requires workspace_id")
        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="Skill content access",
        )
        entry = self.registry.get_for_context(
            skill_id,
            workspace_id=workspace_id,
            run_id=run_id,
            actor=self.actor_provider(),
        )
        if entry.definition.scope in {SkillScope.WORKSPACE, SkillScope.RUN} and (
            workspace_id is None or not self.registry.trust_provider(workspace_id)
        ):
            raise PolicyDenied("workspace trust is required before loading project skill content")
        return entry

    async def create_skill(self, request: SkillCreateRequest) -> SkillCatalogEntry:
        self._validate_context(request.workspace_id, request.run_id)
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill creation",
        )
        return await self.registry.create(request, self.actor_provider())

    async def create_version(
        self, skill_id: str, request: SkillVersionCreateRequest
    ) -> SkillCatalogEntry:
        self._validate_context(request.workspace_id, request.run_id)
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill version creation",
        )
        return await self.registry.add_version(
            skill_id,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            package=request.package,
            expected_version=request.expected_version,
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
            actor=self.actor_provider(),
        )

    async def set_status(
        self, skill_id: str, status: SkillStatus, request: SkillStateChangeRequest
    ) -> SkillDefinitionRecord:
        self._validate_context(request.workspace_id, request.run_id)
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill status mutation",
        )
        return await self.registry.set_status(
            skill_id,
            status,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            expected_version=request.expected_version,
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
            actor=self.actor_provider(),
        )

    async def delete_skill(
        self, skill_id: str, request: SkillStateChangeRequest
    ) -> SkillDeleteResult:
        self._validate_context(request.workspace_id, request.run_id)
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill deletion",
        )
        return await self.registry.delete(
            skill_id,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            expected_version=request.expected_version,
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
            actor=self.actor_provider(),
        )

    async def resolve(self, request: SkillResolveRequest) -> SkillResolution:
        self._validate_context(request.workspace_id, request.run_id)
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill resolution",
        )
        trusted = self.registry.trust_provider(request.workspace_id)
        resolution = await self.registry.resolve(
            request.command_text,
            SkillResolveContext(
                workspace_id=request.workspace_id,
                run_id=request.run_id,
                user_id=self.actor_provider().id,
                workspace_trusted=trusted,
            ),
            self.actor_provider(),
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
        )
        if resolution.selected is None:
            return resolution
        reason = self.availability_provider(resolution.selected.entry)
        if reason is None:
            return resolution
        return resolution.model_copy(
            update={
                "unavailable_reasons": [
                    *resolution.unavailable_reasons,
                    reason,
                ]
            }
        )

    async def invoke(self, request: SkillApiInvokeRequest) -> SkillInvocationRecord:
        self._validate_context(
            request.workspace_id,
            request.run_id,
            request.agent_instance_id,
        )
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill invocation",
        )
        return await self.invocations.invoke(
            SkillInvokeRequest(
                workspace_id=request.workspace_id,
                run_id=request.run_id,
                agent_instance_id=request.agent_instance_id,
                skill_ref=request.skill_ref,
                arguments=request.arguments,
                correlation_id=request.correlation_id,
                causation_id=request.causation_id,
            ),
            actor=self.actor_provider(),
            invoker_grants=self.grant_provider(request.agent_instance_id),
            workspace_grants=self.workspace_grant_provider(request.workspace_id),
        )

    async def resolve_approval(self, approval_id: str) -> SkillInvocationRecord:
        """Resume or cancel the exact invocation owned by a shared approval.

        The HTTP approval boundary calls this only after the store has recorded an
        operator decision.  Authority is reconstructed server-side and intersected
        with the immutable pre-approval snapshot; an approval is never itself a new
        capability grant.
        """

        approval = self.store.get_approval(approval_id)
        if approval.continuation_kind != "skill" or approval.continuation_id is None:
            raise ValueError("Approval is not a Skill continuation")
        invocation = self.invocations.repository.get_invocation(approval.continuation_id)
        if invocation.approval_id != approval.id:
            raise Conflict("Skill invocation is bound to a different approval")
        if invocation.workspace_id != approval.workspace_id or invocation.run_id != approval.run_id:
            raise Conflict("Skill approval authority does not match its invocation")
        actor = self.actor_provider()
        if approval.state is ApprovalState.PENDING:
            raise Conflict("Skill approval has not been decided")
        if invocation.state in {
            SkillInvocationState.COMPLETED,
            SkillInvocationState.FAILED,
            SkillInvocationState.CANCELLED,
            SkillInvocationState.TIMED_OUT,
            SkillInvocationState.DENIED,
        }:
            return invocation
        if invocation.state in {
            SkillInvocationState.AUTHORIZED,
            SkillInvocationState.CONTEXT_BUILT,
            SkillInvocationState.RUNNING,
        }:
            return await self.invocations.quarantine_interrupted_approval_execution(
                invocation.id,
                actor=actor,
                approval_id=approval.id,
            )
        if approval.state is not ApprovalState.APPROVED:
            return await self.invocations.cancel(invocation.id, actor=actor)
        try:
            require_active_trusted_workspace(
                self.store,
                invocation.workspace_id,
                operation="Skill approval resumption",
            )
            self._validate_context(
                invocation.workspace_id,
                invocation.run_id,
                invocation.agent_instance_id,
            )
        except (Conflict, PolicyDenied):
            return await self._deny_or_report_current(
                invocation.id,
                actor=actor,
                approval_id=approval.id,
                reason_code="execution_authority_unavailable",
            )
        try:
            intent = _require_skill_approval_intent(approval, invocation)
            approval_ceiling = GrantSet.model_validate(invocation.effective_capabilities)
            return await self.invocations.resume_approved(
                invocation.id,
                actor=actor,
                invoker_grants=self.grant_provider(invocation.agent_instance_id),
                workspace_grants=self.workspace_grant_provider(invocation.workspace_id),
                approval_grants=approval_ceiling,
                approval_id=approval.id,
                approval_intent=intent,
            )
        except (Conflict, PolicyDenied, ValueError):
            return await self._deny_or_report_current(
                invocation.id,
                actor=actor,
                approval_id=approval.id,
                reason_code="skill_approval_binding_invalid",
            )

    async def _deny_or_report_current(
        self,
        invocation_id: str,
        *,
        actor: Actor,
        approval_id: str,
        reason_code: str,
    ) -> SkillInvocationRecord:
        """Terminalize an unusable continuation, or report who won if one already did.

        ``resolve_approval`` decides what to do from a record it read before several
        ``await``s, so by the time a recovery arm runs the invocation may have moved.
        ``deny_unusable_approval`` compare-and-sets on ``approval_required`` and
        raises ``Conflict`` when it has -- and that ``Conflict`` used to escape
        ``resolve_approval`` uncaught, from inside the handler whose entire job is to
        absorb one. The caller saw an unhandled 409 for a continuation that another
        resolver had already carried to a real outcome.

        Losing that race is not an error: it means somebody else decided this
        invocation. Re-read and return what they decided, so the caller sees the
        outcome rather than a stack trace, and so this method never overwrites it.
        """

        try:
            return await self.invocations.deny_unusable_approval(
                invocation_id,
                actor=actor,
                approval_id=approval_id,
                reason_code=reason_code,
            )
        except Conflict:
            return self.invocations.repository.get_invocation(invocation_id)

    async def test_skill(self, skill_id: str, request: SkillTestRequest) -> SkillEvaluationRecord:
        self._validate_context(
            request.workspace_id,
            request.run_id,
            request.agent_instance_id,
        )
        require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="Skill evaluation",
        )
        return await self.evaluations.evaluate(
            skill_id,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            agent_instance_id=request.agent_instance_id,
            suite_ref=request.suite_ref,
            invoker_grants=self.grant_provider(request.agent_instance_id),
            workspace_grants=self.workspace_grant_provider(request.workspace_id),
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
            actor=self.actor_provider(),
        )


__all__ = [
    "ActorProvider",
    "GrantProvider",
    "SkillAvailabilityProvider",
    "SkillPlatform",
    "WorkspaceGrantProvider",
]
