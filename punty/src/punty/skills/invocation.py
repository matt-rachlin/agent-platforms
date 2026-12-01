from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol, cast

from punty.domain import ApprovalIntent, approval_request_sha256
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.events.models import Actor
from punty.ids import new_id
from punty.policy.engine import attenuate_grants
from punty.policy.models import GrantSet
from punty.skills.authority import get_context_bound_definition
from punty.skills.capabilities import authorize_skill
from punty.skills.compiler import validate_local_skill_instance
from punty.skills.eventing import SkillEventEmitter
from punty.skills.models import (
    SkillCatalogEntry,
    SkillExecutionContext,
    SkillExecutionMode,
    SkillExecutionResult,
    SkillInvocationRecord,
    SkillInvocationState,
    SkillInvokeRequest,
    SkillResolveContext,
)
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver
from punty.skills.security import reject_sensitive_keys
from punty.workspace.authority import require_active_trusted_workspace

logger = logging.getLogger(__name__)

SkillHandler = Callable[
    [SkillExecutionContext], SkillExecutionResult | Awaitable[SkillExecutionResult]
]


class SkillExecutionAdapter(Protocol):
    mode: SkillExecutionMode

    async def execute(self, context: SkillExecutionContext) -> SkillExecutionResult: ...


class _CallableAdapter:
    mode: SkillExecutionMode

    def __init__(self, handler: SkillHandler) -> None:
        self.handler = handler

    async def execute(self, context: SkillExecutionContext) -> SkillExecutionResult:
        result = self.handler(context)
        if inspect.isawaitable(result):
            result = await result
        return SkillExecutionResult.model_validate(result)


class InlineSkillAdapter(_CallableAdapter):
    mode = SkillExecutionMode.INLINE


class DelegateSkillAdapter(_CallableAdapter):
    mode = SkillExecutionMode.DELEGATE


class WorkflowSkillAdapter(_CallableAdapter):
    mode = SkillExecutionMode.WORKFLOW


class ApprovalRequester(Protocol):
    async def request(
        self,
        invocation: SkillInvocationRecord,
        entry: SkillCatalogEntry,
        effective_grants: GrantSet,
        approval_class: str,
    ) -> str | None: ...


class SkillInvocationService:
    def __init__(
        self,
        repository: SkillRepository,
        resolver: SkillResolver,
        events: SkillEventEmitter,
        trust_provider: Callable[[str], bool],
        adapters: Mapping[SkillExecutionMode, SkillExecutionAdapter],
        approval_requester: ApprovalRequester | None = None,
    ) -> None:
        self.repository = repository
        self.resolver = resolver
        self.events = events
        self.trust_provider = trust_provider
        self.adapters = dict(adapters)
        self.approval_requester = approval_requester
        missing = set(SkillExecutionMode) - set(self.adapters)
        if missing:
            names = ", ".join(sorted(item.value for item in missing))
            raise ValueError(f"missing skill execution adapters: {names}")

    async def invoke(
        self,
        request: SkillInvokeRequest,
        *,
        actor: Actor,
        invoker_grants: GrantSet,
        workspace_grants: GrantSet,
    ) -> SkillInvocationRecord:
        require_active_trusted_workspace(
            self.repository.store,
            request.workspace_id,
            operation="Skill invocation",
        )
        trusted = self.trust_provider(request.workspace_id)
        correlation_id = request.correlation_id or new_id("corr")
        context = SkillResolveContext(
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            user_id=actor.id,
            workspace_trusted=trusted,
        )
        entry = await self._resolve(request, context, actor, correlation_id)
        # Secret-shaped values must be rejected before the invocation arguments
        # cross the durable storage/event boundary.
        reject_sensitive_keys(request.arguments, label="skill arguments")
        invocation = await self._create_invocation(request, entry, actor, correlation_id, trusted)
        invocation = await self._transition(
            invocation,
            {SkillInvocationState.REQUESTED},
            SkillInvocationState.RESOLVED,
            "skill.invocation_resolved",
            actor,
            entry,
            trusted,
        )
        try:
            self._validate_json(
                entry.version.compiled.arguments_schema,
                request.arguments,
                "skill arguments",
                entry.version.compiled.manifest.limits.max_argument_bytes,
            )
        except InvalidDefinition as exc:
            await self._transition(
                invocation,
                {SkillInvocationState.RESOLVED},
                SkillInvocationState.FAILED,
                "skill.invocation_failed",
                actor,
                entry,
                trusted,
                error=str(exc),
            )
            raise
        invocation = await self._transition(
            invocation,
            {SkillInvocationState.RESOLVED},
            SkillInvocationState.VALIDATED,
            "skill.invocation_validated",
            actor,
            entry,
            trusted,
        )
        decision = authorize_skill(
            entry.version.manifest,
            invoker_grants=invoker_grants,
            workspace_grants=workspace_grants,
        )
        if decision.requires_approval:
            atomic_request = (
                None
                if self.approval_requester is None
                else getattr(self.approval_requester, "request_and_bind", None)
            )
            if callable(atomic_request):
                typed_atomic_request = cast(
                    Callable[..., Awaitable[SkillInvocationRecord]], atomic_request
                )
                return await typed_atomic_request(
                    invocation,
                    entry,
                    decision.effective_grants,
                    entry.version.manifest.capability_policy.approval_class,
                    actor=actor,
                    trusted=trusted,
                    policy_reason=decision.reason,
                )
            approval_id = None
            if self.approval_requester is not None:
                approval_id = await self.approval_requester.request(
                    invocation,
                    entry,
                    decision.effective_grants,
                    entry.version.manifest.capability_policy.approval_class,
                )
            return await self._transition(
                invocation,
                {SkillInvocationState.VALIDATED},
                SkillInvocationState.APPROVAL_REQUIRED,
                "skill.invocation_approval_required",
                actor,
                entry,
                trusted,
                effective_grants=decision.effective_grants,
                approval_id=approval_id,
                extra={"policy_reason": decision.reason},
            )
        if not decision.allowed:
            denied = await self._transition(
                invocation,
                {SkillInvocationState.VALIDATED},
                SkillInvocationState.DENIED,
                "skill.invocation_denied",
                actor,
                entry,
                trusted,
                effective_grants=decision.effective_grants,
                error=decision.reason,
                extra={"missing_capabilities": decision.missing_capabilities},
            )
            raise PolicyDenied(
                decision.reason,
                {
                    "skill_invocation_id": denied.id,
                    "missing_capabilities": decision.missing_capabilities,
                },
            )
        return await self._execute(
            invocation,
            entry,
            actor,
            trusted,
            decision.effective_grants,
            {SkillInvocationState.VALIDATED},
        )

    async def resume_approved(
        self,
        invocation_id: str,
        *,
        actor: Actor,
        invoker_grants: GrantSet,
        workspace_grants: GrantSet,
        approval_grants: GrantSet,
        approval_id: str,
        approval_intent: ApprovalIntent,
    ) -> SkillInvocationRecord:
        invocation = self.repository.get_invocation(invocation_id)
        require_active_trusted_workspace(
            self.repository.store,
            invocation.workspace_id,
            operation="Skill approval resumption",
        )
        if invocation.state is not SkillInvocationState.APPROVAL_REQUIRED:
            raise Conflict("only an approval-required skill invocation can be resumed")
        trusted = self.trust_provider(invocation.workspace_id)
        definition = get_context_bound_definition(
            self.repository,
            invocation.skill_id,
            SkillResolveContext(
                workspace_id=invocation.workspace_id,
                run_id=invocation.run_id,
                user_id=actor.id,
                workspace_trusted=trusted,
            ),
            operation="Skill approval resumption",
            require_enabled=True,
        )
        version = self.repository.get_version_by_id(invocation.skill_version_id)
        if version.skill_id != definition.id:
            raise Conflict("Skill invocation version belongs to another definition")
        if (
            approval_intent.resource.id != version.id
            or approval_intent.resource.version != version.semantic_version
            or approval_intent.resource.name != f"/{version.command}"
            or approval_intent.resource.arguments_sha256
            != approval_request_sha256(invocation.arguments)
        ):
            raise Conflict("Skill approval does not bind the exact immutable invocation")
        entry = SkillCatalogEntry(definition=definition, version=version)
        decision = authorize_skill(
            entry.version.manifest,
            invoker_grants=attenuate_grants(
                invoker_grants,
                GrantSet.model_validate(invocation.effective_capabilities),
            ),
            workspace_grants=workspace_grants,
            approval_grants=approval_grants,
        )
        if not decision.allowed:
            return await self._transition(
                invocation,
                {SkillInvocationState.APPROVAL_REQUIRED},
                SkillInvocationState.DENIED,
                "skill.invocation_denied",
                actor,
                entry,
                trusted,
                effective_grants=decision.effective_grants,
                approval_id=approval_id,
                error=decision.reason,
                extra={"missing_capabilities": decision.missing_capabilities},
            )
        return await self._execute(
            invocation,
            entry,
            actor,
            trusted,
            decision.effective_grants,
            {SkillInvocationState.APPROVAL_REQUIRED},
            approval_id=approval_id,
        )

    async def cancel(self, invocation_id: str, *, actor: Actor) -> SkillInvocationRecord:
        invocation = self.repository.get_invocation(invocation_id)
        terminal = {
            SkillInvocationState.COMPLETED,
            SkillInvocationState.FAILED,
            SkillInvocationState.CANCELLED,
            SkillInvocationState.TIMED_OUT,
            SkillInvocationState.DENIED,
        }
        if invocation.state in terminal:
            raise Conflict("terminal skill invocation cannot be cancelled")
        return await self._structural_transition(
            invocation,
            {invocation.state},
            SkillInvocationState.CANCELLED,
            "skill.invocation_cancelled",
            actor,
            approval_id=invocation.approval_id,
        )

    async def deny_unusable_approval(
        self,
        invocation_id: str,
        *,
        actor: Actor,
        approval_id: str,
        reason_code: str,
    ) -> SkillInvocationRecord:
        """Terminalize an unusable continuation without loading Skill content."""

        invocation = self.repository.get_invocation(invocation_id)
        if invocation.state is not SkillInvocationState.APPROVAL_REQUIRED:
            raise Conflict("Skill invocation is not awaiting approval")
        return await self._structural_transition(
            invocation,
            {SkillInvocationState.APPROVAL_REQUIRED},
            SkillInvocationState.DENIED,
            "skill.invocation_denied",
            actor,
            approval_id=approval_id,
            error="Skill approval continuation is no longer authorized",
            extra={
                "authority_revalidated": False,
                "reason_code": reason_code,
            },
        )

    async def quarantine_interrupted_approval_execution(
        self,
        invocation_id: str,
        *,
        actor: Actor,
        approval_id: str,
    ) -> SkillInvocationRecord:
        """Fail closed after a crash crossed the Skill adapter boundary.

        A persisted ``authorized``, ``context_built``, or ``running`` state cannot
        prove whether the adapter already performed a side effect. Recovery records a
        terminal failure and never repeats the invocation automatically.
        """

        invocation = self.repository.get_invocation(invocation_id)
        interrupted = {
            SkillInvocationState.AUTHORIZED,
            SkillInvocationState.CONTEXT_BUILT,
            SkillInvocationState.RUNNING,
        }
        if invocation.state not in interrupted:
            raise Conflict("Skill invocation is not an interrupted approval execution")
        return await self._structural_transition(
            invocation,
            {invocation.state},
            SkillInvocationState.FAILED,
            "skill.invocation_failed",
            actor,
            approval_id=approval_id,
            error=(
                "indeterminate approved Skill execution after process restart; "
                "the adapter was not replayed"
            ),
            extra={
                "recovery": "quarantined_indeterminate_execution",
                "side_effect_replayed": False,
            },
        )

    async def _resolve(
        self,
        request: SkillInvokeRequest,
        context: SkillResolveContext,
        actor: Actor,
        correlation_id: str,
    ) -> SkillCatalogEntry:
        def _unit() -> tuple[tuple[SkillCatalogEntry | None, Exception | None], list[Any]]:
            with self.repository.store.unit_of_work():
                entry: SkillCatalogEntry | None = None
                caught: Exception | None = None
                requested = self.events.append(
                    "skill.resolution_requested",
                    workspace_id=request.workspace_id,
                    aggregate_type="skill_resolution",
                    aggregate_id=correlation_id,
                    actor=actor,
                    run_id=request.run_id,
                    agent_instance_id=request.agent_instance_id,
                    correlation_id=correlation_id,
                    causation_id=request.causation_id,
                    payload={
                        "skill_ref": request.skill_ref.model_dump(mode="json"),
                        "workspace_trusted": context.workspace_trusted,
                    },
                )
                try:
                    entry = self.resolver.resolve_reference(request.skill_ref, context)
                except Exception as exc:
                    failed = self.events.append(
                        "skill.resolution_failed",
                        workspace_id=request.workspace_id,
                        aggregate_type="skill_resolution",
                        aggregate_id=correlation_id,
                        actor=actor,
                        run_id=request.run_id,
                        agent_instance_id=request.agent_instance_id,
                        correlation_id=correlation_id,
                        causation_id=requested.event_id,
                        payload={
                            "skill_ref": request.skill_ref.model_dump(mode="json"),
                            "reason": str(exc),
                            "workspace_trusted": context.workspace_trusted,
                        },
                    )
                    events = [requested, failed]
                    caught = exc
                else:
                    if entry is None:  # pragma: no cover - resolver contract
                        raise RuntimeError("resolver returned no Skill entry")
                    resolved = self.events.append(
                        "skill.resolved",
                        workspace_id=request.workspace_id,
                        aggregate_type="skill_definition",
                        aggregate_id=entry.definition.id,
                        actor=actor,
                        run_id=request.run_id,
                        agent_instance_id=request.agent_instance_id,
                        correlation_id=correlation_id,
                        causation_id=requested.event_id,
                        payload={
                            "skill_id": entry.definition.id,
                            "skill_version_id": entry.version.id,
                            "semantic_version": entry.version.semantic_version,
                            "workspace_trusted": context.workspace_trusted,
                        },
                    )
                    events = [requested, resolved]
                return (entry, caught), events

        entry, caught = await self.events.commit_and_publish(self.repository.store, _unit)
        if caught is not None:
            raise caught
        if entry is None:  # pragma: no cover - guarded inside the unit above
            raise RuntimeError("resolver returned no Skill entry")
        return entry

    async def _create_invocation(
        self,
        request: SkillInvokeRequest,
        entry: SkillCatalogEntry,
        actor: Actor,
        correlation_id: str,
        trusted: bool,
    ) -> SkillInvocationRecord:
        def _unit() -> tuple[SkillInvocationRecord, Any]:
            with self.repository.store.unit_of_work():
                invocation = self.repository.create_invocation(
                    skill_id=entry.definition.id,
                    skill_version_id=entry.version.id,
                    workspace_id=request.workspace_id,
                    run_id=request.run_id,
                    agent_instance_id=request.agent_instance_id,
                    state=SkillInvocationState.REQUESTED,
                    arguments=request.arguments,
                    effective_capabilities={},
                    approval_id=None,
                    correlation_id=correlation_id,
                )
                event = self.events.append(
                    "skill.invocation_requested",
                    workspace_id=request.workspace_id,
                    aggregate_type="skill_invocation",
                    aggregate_id=invocation.id,
                    actor=actor,
                    run_id=request.run_id,
                    agent_instance_id=request.agent_instance_id,
                    correlation_id=correlation_id,
                    causation_id=request.causation_id,
                    payload=self._invocation_payload(invocation, entry, trusted),
                )
                return invocation, event

        return await self.events.commit_and_publish(self.repository.store, _unit)

    async def _execute(
        self,
        invocation: SkillInvocationRecord,
        entry: SkillCatalogEntry,
        actor: Actor,
        trusted: bool,
        effective_grants: GrantSet,
        source_states: set[SkillInvocationState],
        *,
        approval_id: str | None = None,
    ) -> SkillInvocationRecord:
        require_active_trusted_workspace(
            self.repository.store,
            invocation.workspace_id,
            operation="Skill execution",
        )
        invocation = await self._transition(
            invocation,
            source_states,
            SkillInvocationState.AUTHORIZED,
            "skill.invocation_authorized",
            actor,
            entry,
            trusted,
            effective_grants=effective_grants,
            approval_id=approval_id,
        )
        invocation = await self._transition(
            invocation,
            {SkillInvocationState.AUTHORIZED},
            SkillInvocationState.CONTEXT_BUILT,
            "skill.invocation_context_built",
            actor,
            entry,
            trusted,
        )
        context = SkillExecutionContext(
            invocation_id=invocation.id,
            workspace_id=invocation.workspace_id,
            run_id=invocation.run_id,
            agent_instance_id=invocation.agent_instance_id,
            compiled=entry.version.compiled,
            arguments=invocation.arguments,
            effective_grants=effective_grants,
            correlation_id=invocation.correlation_id,
        )
        invocation = await self._transition(
            invocation,
            {SkillInvocationState.CONTEXT_BUILT},
            SkillInvocationState.RUNNING,
            "skill.invocation_started",
            actor,
            entry,
            trusted,
        )
        adapter = self.adapters[entry.version.execution_mode]
        try:
            result = await asyncio.wait_for(
                adapter.execute(context),
                timeout=entry.version.manifest.limits.max_seconds,
            )
            reject_sensitive_keys(result.model_dump(mode="json"), label="skill result")
            self._validate_json(
                entry.version.compiled.result_schema,
                result.value,
                "skill result",
                entry.version.manifest.limits.max_result_bytes,
            )
        except TimeoutError:
            return await self._transition(
                invocation,
                {SkillInvocationState.RUNNING},
                SkillInvocationState.TIMED_OUT,
                "skill.invocation_timed_out",
                actor,
                entry,
                trusted,
                error="skill execution exceeded its time limit",
            )
        except InvalidDefinition:
            return await self._transition(
                invocation,
                {SkillInvocationState.RUNNING},
                SkillInvocationState.FAILED,
                "skill.invocation_failed",
                actor,
                entry,
                trusted,
                error="InvalidDefinition: skill result failed schema validation",
            )
        except Exception as exc:
            return await self._transition(
                invocation,
                {SkillInvocationState.RUNNING},
                SkillInvocationState.FAILED,
                "skill.invocation_failed",
                actor,
                entry,
                trusted,
                error=f"{type(exc).__name__}: skill execution failed",
            )
        except BaseException:
            # ``asyncio.CancelledError`` is a BaseException, so every arm above lets
            # it through untouched: a server restart, an ASGI lifespan shutdown, or a
            # cancelled request task left the invocation persisted as ``running``
            # forever, with ``skill.invocation_started`` as its last event. Nothing
            # sweeps skill invocations at startup and no HTTP route can cancel one, so
            # that row had no path out and an operator could not even see it.
            await self._quarantine_interrupted_execution(invocation, entry, actor, trusted)
            raise
        return await self._transition(
            invocation,
            {SkillInvocationState.RUNNING},
            SkillInvocationState.COMPLETED,
            "skill.invocation_completed",
            actor,
            entry,
            trusted,
            result=result.model_dump(mode="json"),
            extra={
                "artifact_refs": result.artifact_refs,
                "evidence_refs": result.evidence_refs,
                "usage": result.usage,
            },
        )

    async def _quarantine_interrupted_execution(
        self,
        invocation: SkillInvocationRecord,
        entry: SkillCatalogEntry,
        actor: Actor,
        trusted: bool,
    ) -> None:
        """Record a terminal outcome for an invocation torn down mid-adapter.

        Same fail-closed reasoning as
        :meth:`quarantine_interrupted_approval_execution`: a ``running`` row cannot
        prove whether the adapter already performed its side effect, so recovery
        records a failure and never replays.

        Two deliberate choices. The transition is shielded, because the coroutine is
        already being cancelled and an unshielded ``await`` would be cancelled again
        before the write landed -- leaving exactly the ``running`` row this exists to
        prevent. And any failure of the transition itself is swallowed: it is
        cleanup, and cleanup must not replace the cancellation the caller is
        propagating (the store executor may already have been shut down, which raises
        rather than blocks).
        """

        try:
            await asyncio.shield(
                self._transition(
                    invocation,
                    {SkillInvocationState.RUNNING},
                    SkillInvocationState.FAILED,
                    "skill.invocation_failed",
                    actor,
                    entry,
                    trusted,
                    error=(
                        "indeterminate Skill execution: the invoking task was "
                        "cancelled inside the adapter; the side effect was not replayed"
                    ),
                    extra={
                        "recovery": "quarantined_indeterminate_execution",
                        "side_effect_replayed": False,
                    },
                )
            )
        except Exception:
            logger.exception(
                "failed to quarantine the cancelled skill invocation %s", invocation.id
            )

    async def _transition(
        self,
        invocation: SkillInvocationRecord,
        from_states: set[SkillInvocationState],
        to_state: SkillInvocationState,
        event_kind: str,
        actor: Actor,
        entry: SkillCatalogEntry,
        trusted: bool,
        *,
        result: dict[str, Any] | None = None,
        effective_grants: GrantSet | None = None,
        approval_id: str | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> SkillInvocationRecord:
        def _unit() -> tuple[SkillInvocationRecord, Any]:
            with self.repository.store.unit_of_work():
                updated = self.repository.transition_invocation(
                    invocation.id,
                    from_states=from_states,
                    to_state=to_state,
                    result=result,
                    effective_capabilities=(
                        effective_grants.model_dump(mode="json")
                        if effective_grants is not None
                        else None
                    ),
                    approval_id=approval_id,
                    error=error,
                )
                payload = self._invocation_payload(updated, entry, trusted)
                payload.update(extra or {})
                event = self.events.append(
                    event_kind,
                    workspace_id=updated.workspace_id,
                    aggregate_type="skill_invocation",
                    aggregate_id=updated.id,
                    actor=actor,
                    run_id=updated.run_id,
                    agent_instance_id=updated.agent_instance_id,
                    correlation_id=updated.correlation_id,
                    payload=payload,
                )
                return updated, event

        return await self.events.commit_and_publish(self.repository.store, _unit)

    async def _structural_transition(
        self,
        invocation: SkillInvocationRecord,
        from_states: set[SkillInvocationState],
        to_state: SkillInvocationState,
        event_kind: str,
        actor: Actor,
        *,
        approval_id: str | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> SkillInvocationRecord:
        """Persist a terminal outcome without deserializing immutable Skill content."""

        def _unit() -> tuple[SkillInvocationRecord, Any]:
            with self.repository.store.unit_of_work():
                updated = self.repository.transition_invocation(
                    invocation.id,
                    from_states=from_states,
                    to_state=to_state,
                    approval_id=approval_id,
                    error=error,
                )
                payload: dict[str, Any] = {
                    "skill_id": updated.skill_id,
                    "skill_version_id": updated.skill_version_id,
                    "skill_invocation_id": updated.id,
                    "state": updated.state.value,
                    "approval_id": updated.approval_id,
                    "error": updated.error,
                    "workspace_trusted": self.trust_provider(updated.workspace_id),
                }
                payload.update(extra or {})
                event = self.events.append(
                    event_kind,
                    workspace_id=updated.workspace_id,
                    aggregate_type="skill_invocation",
                    aggregate_id=updated.id,
                    actor=actor,
                    run_id=updated.run_id,
                    agent_instance_id=updated.agent_instance_id,
                    correlation_id=updated.correlation_id,
                    payload=payload,
                )
                return updated, event

        return await self.events.commit_and_publish(self.repository.store, _unit)

    @staticmethod
    def _validate_json(
        schema: dict[str, Any], value: dict[str, Any], label: str, max_bytes: int
    ) -> None:
        size = len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        if size > max_bytes:
            raise InvalidDefinition(f"{label} exceeds its byte limit")
        errors = sorted(
            validate_local_skill_instance(value, schema, label=label),
            key=lambda item: list(item.path),
        )
        if errors:
            path = ".".join(str(part) for part in errors[0].path) or "$"
            constraint = str(errors[0].validator or "schema")
            raise InvalidDefinition(f"{label} failed schema validation at {path} ({constraint})")

    @staticmethod
    def _invocation_payload(
        invocation: SkillInvocationRecord, entry: SkillCatalogEntry, trusted: bool
    ) -> dict[str, Any]:
        return {
            "skill_id": invocation.skill_id,
            "skill_version_id": invocation.skill_version_id,
            "skill_invocation_id": invocation.id,
            "semantic_version": entry.version.semantic_version,
            "definition_version": entry.definition.version,
            "state": invocation.state.value,
            "approval_id": invocation.approval_id,
            "error": invocation.error,
            "effective_capabilities": invocation.effective_capabilities,
            "workspace_trusted": trusted,
        }


__all__ = [
    "ApprovalRequester",
    "DelegateSkillAdapter",
    "InlineSkillAdapter",
    "SkillExecutionAdapter",
    "SkillInvocationService",
    "WorkflowSkillAdapter",
]
