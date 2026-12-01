from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, cast

from punty.domain import (
    ApprovalState,
    CommandActor,
    CommandEnvelope,
)
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.hooks.compiler import (
    HookCompiler,
    HookCycleError,
    validate_local_hook_instance,
)
from punty.hooks.dispatch import HookProducerHealth
from punty.hooks.enforcement import is_observer_lifecycle
from punty.hooks.errors import (
    HookExecutionTimedOut,
    durable_failure_detail,
    structural_failure_payload,
)
from punty.hooks.executors import HookExecutor
from punty.hooks.models import (
    ExecutionMode,
    FailurePolicy,
    HookDispatchResult,
    HookInvocationContext,
    HookInvocationRecord,
    HookKind,
    HookManifest,
    HookRecord,
    HookResult,
    HookScope,
    HookStatus,
    LifecyclePoint,
)
from punty.hooks.repository import HookRepository
from punty.ids import event_causation_id, new_id
from punty.models.redaction import redact
from punty.store.base import SqlStore
from punty.store.executor import offload
from punty.time import iso_now
from punty.workspace.authority import require_active_trusted_workspace

HOOK_CONTEXT_CONTENT_CAPABILITY = "hook.context.content"
_OBSERVER_DISPATCH_TIMEOUT_SECONDS = 300.0

_STRUCTURAL_TEXT_KEYS = frozenset(
    {
        "action",
        "actor_type",
        "aggregate_type",
        "approval_class",
        "approval_duration",
        "approval_scope",
        "backend",
        "command_type",
        "continuation_kind",
        "decision",
        "error_code",
        "error_type",
        "event_kind",
        "event_version",
        "execution_backend",
        "executable",
        "finish_reason",
        "kind",
        "lifecycle_point",
        "mode",
        "model",
        "model_profile",
        "namespace",
        "network_profile",
        "operation",
        "owner",
        "phase",
        "producer_type",
        "profile",
        "provider",
        "role",
        "runtime",
        "sandbox_profile",
        "scope",
        "side_effect",
        "state",
        "status",
        "tool",
        "tool_name",
        "tool_version",
        "topology",
        "trust",
        "version",
        "workspace_access",
    }
)
_STRUCTURAL_BOOL_KEYS = frozenset(
    {
        "accepted",
        "completed",
        "skill_binding_selected",
        "spawned",
    }
)
_STRUCTURAL_NUMBER_KEYS = frozenset(
    {
        "duration_ms",
        "global_sequence",
        "latency_ms",
        "return_code",
        "sequence",
    }
)


@dataclass(slots=True)
class _ActiveHookBindings:
    workspace_id: str
    hook_ids: frozenset[str]


class HookService:
    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        repository: HookRepository,
        compiler: HookCompiler,
        *,
        builtin_executor: HookExecutor,
        service_executor: HookExecutor | None = None,
        sandbox_executor: HookExecutor | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.repository = repository
        self.compiler = compiler
        self.executors = {
            ExecutionMode.BUILTIN: builtin_executor,
            ExecutionMode.SERVICE: service_executor,
            ExecutionMode.SANDBOXED: sandbox_executor,
        }
        self._capability_provider: Callable[[HookInvocationContext], Iterable[str]] | None = None
        self._handler_pinner: Callable[[HookManifest, str], HookManifest] | None = None
        self._background: set[asyncio.Task[Any]] = set()
        self._active_hook_bindings: ContextVar[_ActiveHookBindings | None] = ContextVar(
            f"active_hook_bindings_{id(self)}",
            default=None,
        )
        self._event_observation_id: ContextVar[str | None] = ContextVar(
            f"hook_event_observation_{id(self)}",
            default=None,
        )
        self._command_validation_id: ContextVar[str | None] = ContextVar(
            f"hook_command_validation_{id(self)}",
            default=None,
        )
        self._command_validation_plan_sha256: ContextVar[str | None] = ContextVar(
            f"hook_command_validation_plan_{id(self)}",
            default=None,
        )
        self._event_recovery_count = 0
        self._event_indeterminate_count = 0
        self.journal.bind_after_append_observer(self.observe_event_after_append)

    async def recover_event_observers(self, *, limit: int = 1_000) -> int:
        """Replay pending post-commit observations from their canonical events.

        Per-event/per-Hook stable invocation identities prevent a started action from
        being executed twice. A crash after ``started`` but before terminal evidence is
        intentionally left indeterminate rather than replayed unsafely.
        """

        pending = await offload(
            self.store.list_pending_idempotent_commands,
            "hook.event_after_append:",
            limit=limit,
        )
        recovered = 0
        for item in pending:
            event = await offload(self.store.get_event, str(item["key"]))
            await self.journal.hub.publish(event)
            await self.journal.hub.drain_observers()
            recovered += 1
        self._event_recovery_count += recovered
        return recovered

    async def observe_event_after_append(self, event: EventEnvelope) -> None:
        """Dispatch the observer-only event point from post-commit hub publication.

        Event payloads and metadata may contain workspace content. The Hook receives
        only envelope identity and relationship fields; invocation events produced by
        this dispatch inherit the hub's recursion guard and are not redispatched.
        """

        if not self._claim_event_observation(event):
            return
        token = self._event_observation_id.set(event.event_id)
        try:
            await self._observe_claimed_event(event)
        finally:
            self._event_observation_id.reset(token)

    async def _observe_claimed_event(self, event: EventEnvelope) -> None:
        base = HookInvocationContext(
            workspace_id=event.workspace_id,
            run_id=event.run_id,
            turn_id=event.turn_id,
            task_id=event.task_id,
            agent_instance_id=event.agent_instance_id,
            actor_type="system",
            actor_id="event_journal",
            correlation_id=event.correlation_id,
            causation_id=event.event_id,
        )
        event_outcome = await self._dispatch_observer_isolated(
            LifecyclePoint.EVENT_AFTER_APPEND,
            base.model_copy(
                update={
                    "payload": {
                        "event_id": event.event_id,
                        "event_kind": event.event_kind,
                        "event_version": event.event_version,
                        "sequence": event.sequence,
                        "global_sequence": event.global_sequence,
                        "aggregate_type": self._bounded_identity(event.aggregate.type),
                        "aggregate_id": self._bounded_identity(event.aggregate.id),
                        "actor_type": event.actor.type,
                    }
                }
            ),
            recursion_depth=0,
        )
        self._require_observer_dispatch(event_outcome)
        if event.event_kind == "approval.requested":
            # The canonical committed event is the one global approval boundary.
            # Never forward its details/arguments; some producers legitimately keep
            # review-only content there. The hub's event-ID dedupe and recursion depth
            # make this exact-once in-process and prevent Hook-created approvals from
            # recursively requesting more approval Hooks.
            approval_outcome = await self._dispatch_observer_isolated(
                LifecyclePoint.APPROVAL_REQUESTED,
                base.model_copy(
                    update={
                        "payload": {
                            "approval_id": self._bounded_identity(event.aggregate.id),
                            "event_id": event.event_id,
                            "producer_type": event.actor.type,
                            "producer_id": self._bounded_identity(event.actor.id),
                            "continuation_kind": self._bounded_identity(
                                event.payload.get("continuation_kind", "unknown"),
                                limit=100,
                            ),
                            "has_run_authority": event.run_id is not None,
                            "has_agent_authority": event.agent_instance_id is not None,
                        }
                    }
                ),
                recursion_depth=0,
            )
            self._require_observer_dispatch(approval_outcome)
        if event.event_kind == "team.instance_created":
            team = await offload(self.store.get_team_instance, event.aggregate.id)
            if team.run_id != event.run_id:
                raise Conflict("team event authority does not match the team instance")
            team_outcome = await self._dispatch_observer_isolated(
                LifecyclePoint.TEAM_AFTER_COMPOSE,
                base.model_copy(
                    update={
                        "payload": {
                            "team_instance_id": self._bounded_identity(team.id),
                            "topology": self._bounded_identity(team.topology, limit=100),
                            "member_count": len(team.member_ids),
                            "has_definition": bool(team.definition),
                            "event_id": event.event_id,
                        }
                    }
                ),
                recursion_depth=0,
            )
            self._require_observer_dispatch(team_outcome)
        self.store.complete_idempotent_command(
            f"hook.event_after_append:{event.workspace_id}",
            event.event_id,
            event.event_hash,
            {
                "observed": True,
                "event_kind": event.event_kind,
                "approval_requested_dispatched": event.event_kind == "approval.requested",
                "team_after_compose_dispatched": event.event_kind == "team.instance_created",
            },
        )

    @staticmethod
    def _require_observer_dispatch(outcome: HookDispatchResult) -> None:
        if outcome.annotations.get("observer_failure") is True:
            error_type = str(outcome.annotations.get("observer_error_type", "unknown"))
            raise RuntimeError(f"Hook observer infrastructure failed ({error_type[:100]})")

    def _claim_event_observation(self, event: EventEnvelope) -> bool:
        scope = f"hook.event_after_append:{event.workspace_id}"
        command = CommandEnvelope(
            command_id=f"cmd_hook_{event.event_id}",
            command_type="hook.observe_event",
            workspace_id=event.workspace_id,
            actor=CommandActor(type="system", id="event_journal"),
            idempotency_key=event.event_id,
            correlation_id=event.correlation_id,
            run_id=event.run_id,
            task_id=event.task_id,
            agent_instance_id=event.agent_instance_id,
            causation_id=event.event_id,
            payload={
                "request_sha256": event.event_hash,
                "event_kind": event.event_kind,
            },
            submitted_at=iso_now(),
        )
        state, _cached = self.store.claim_idempotent_command(
            scope,
            event.event_id,
            event.event_hash,
            command.model_dump(mode="json"),
        )
        if state == "mismatch":
            raise Conflict("event observer idempotency fingerprint changed")
        return state in {"claimed", "pending"}

    @staticmethod
    def _bounded_identity(value: object, *, limit: int = 256) -> str:
        return str(value)[:limit]

    def bind_executor(self, mode: ExecutionMode, executor: HookExecutor) -> None:
        """Bind a governed execution adapter during application composition."""

        if mode is ExecutionMode.BUILTIN:
            raise ValueError("the builtin Hook executor is immutable after composition")
        self.executors[mode] = executor

    def hook_producer_health(self) -> list[HookProducerHealth]:
        configured = bool(self.journal.hub.observer_health()["configured"])
        mapped_status: Literal["available", "degraded", "unavailable"]
        if not configured:
            mapped_status = "unavailable"
            mapped_reason = "post-commit EventHub observer is not bound"
        elif self._event_indeterminate_count:
            mapped_status = "degraded"
            mapped_reason = (
                f"{self._event_indeterminate_count} recovered Hook invocation(s) crossed "
                "the started boundary without terminal evidence and were not repeated"
            )
        else:
            mapped_status = "available"
            mapped_reason = None
        event_status: Literal["available", "degraded", "unavailable"] = (
            "unavailable" if not configured else "degraded"
        )
        event_reason = (
            mapped_reason
            if not configured
            else (
                "EventHub publication is observed, but GitWorkspaceService appends "
                "transactional events synchronously without republishing them to the "
                "in-process hub; a general post-commit outbox-to-Hook relay is required"
                + (f"; {mapped_reason}" if mapped_reason else "")
            )
        )
        result = [
            HookProducerHealth(
                lifecycle_point=LifecyclePoint.EVENT_AFTER_APPEND,
                owner="EventJournal post-commit publication",
                status=event_status,
                reason=event_reason,
            )
        ]
        result.extend(
            HookProducerHealth(
                lifecycle_point=point,
                owner="EventJournal post-commit publication",
                status=mapped_status,
                reason=mapped_reason,
            )
            for point in (
                LifecyclePoint.APPROVAL_REQUESTED,
                LifecyclePoint.TEAM_AFTER_COMPOSE,
            )
        )
        result.append(
            HookProducerHealth(
                lifecycle_point=LifecyclePoint.AGENT_AFTER_FINISH,
                owner="agent terminal state transition",
                status="unavailable",
                reason=(
                    "terminal AgentState writes do not share one async owner: most are "
                    "paired with canonical agent.instance_* events, but AgentFactory "
                    "materialization failure and the demo worker shortcut update state "
                    "without a terminal event; dispatch belongs in an atomic store/outbox "
                    "transition rather than a partial event mapping"
                ),
            )
        )
        result.append(
            HookProducerHealth(
                lifecycle_point=LifecyclePoint.APPROVAL_DECIDED,
                owner="Hook approval continuation authority",
                status="degraded",
                reason=(
                    "every operator approval decision does dispatch this point from "
                    "ControlService.decide_approval; the degradation is confined to "
                    "Hook-originated approvals, whose durable suspension/resumption "
                    "exists only at command.before_validate. Non-command approval "
                    "policies are rejected at compile time and legacy or "
                    "handler-requested approvals fail closed"
                ),
            )
        )
        return result

    def bind_capability_provider(
        self,
        provider: Callable[[HookInvocationContext], Iterable[str]],
    ) -> None:
        """Bind the server authority used to replace caller-asserted capabilities."""

        self._capability_provider = provider

    def bind_handler_pinner(
        self,
        pinner: Callable[[HookManifest, str], HookManifest],
    ) -> None:
        """Bind the Git/source authority that creates immutable project pins."""

        self._handler_pinner = pinner

    @contextmanager
    def command_validation_scope(
        self,
        command_id: str,
        expected_plan_sha256: str | None = None,
    ) -> Iterator[None]:
        """Give command validation Hooks stable, replayable invocation identities."""

        active = self._command_validation_id.get()
        if active is not None and active != command_id:
            raise Conflict("Command Hook validation scope changed during dispatch")
        active_plan = self._command_validation_plan_sha256.get()
        if (
            active_plan is not None
            and expected_plan_sha256 is not None
            and active_plan != expected_plan_sha256
        ):
            raise Conflict("Command Hook validation plan changed during dispatch")
        token = self._command_validation_id.set(command_id)
        plan_token = self._command_validation_plan_sha256.set(expected_plan_sha256)
        try:
            yield
        finally:
            self._command_validation_plan_sha256.reset(plan_token)
            self._command_validation_id.reset(token)

    def command_validation_plan(self, context: HookInvocationContext) -> str:
        """Return the exact ordered, applicable command-Hook plan identity."""

        context = self._govern_context(context)
        include_workspace = self._workspace_hooks_are_executable(context.workspace_id)
        records = self.repository.list(
            workspace_id=context.workspace_id if include_workspace else None,
            lifecycle_point=LifecyclePoint.COMMAND_BEFORE_VALIDATE,
            include_disabled=False,
        )
        execution_contexts = {
            record.id: self._execution_context(record, context) for record in records
        }
        manifests = self.compiler.order(
            [
                record.manifest
                for record in records
                if self._conditions_match(record, execution_contexts[record.id])
            ]
        )
        by_id = {record.id: record for record in records}
        return self._validation_plan_sha256([by_id[manifest.hook_id] for manifest in manifests])

    @contextmanager
    def skill_hook_bindings(
        self,
        workspace_id: str,
        hook_ids: Sequence[str],
    ) -> Iterator[None]:
        """Activate immutable Skill bindings for one runtime execution scope.

        Bound Hooks still run at their declared platform lifecycle on every matching
        operation. No second "bound" dispatch is manufactured, so generic Tool/Model
        Hooks execute exactly once per operation. Unbound platform Hooks remain active,
        so a Skill cannot use its binding list to bypass mandatory policy.
        """

        selected = self.validate_skill_hook_bindings(workspace_id, hook_ids)
        token = self._active_hook_bindings.set(
            _ActiveHookBindings(workspace_id=workspace_id, hook_ids=selected)
        )
        try:
            yield
        finally:
            self._active_hook_bindings.reset(token)

    def validate_skill_hook_bindings(
        self,
        workspace_id: str,
        hook_ids: Sequence[str],
    ) -> frozenset[str]:
        """Validate immutable bindings before delegation, inference, or Tool work."""

        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="Skill Hook binding validation",
        )
        ordered = tuple(hook_ids)
        selected = frozenset(ordered)
        if len(ordered) != len(selected):
            raise InvalidDefinition("Skill Hook bindings must be unique")
        for hook_id in sorted(selected):
            scope, bound_workspace_id = self.repository.get_binding(hook_id)
            if scope is HookScope.WORKSPACE:
                if bound_workspace_id is None:
                    raise Conflict("Workspace Hook has no workspace authority binding")
                require_active_trusted_workspace(
                    self.store,
                    bound_workspace_id,
                    operation="Skill Hook binding validation",
                )
                if bound_workspace_id != workspace_id:
                    raise PolicyDenied(f"Bound Hook {hook_id!r} belongs to another workspace")
            record = self.repository.get(hook_id)
            if record.status is not HookStatus.ENABLED:
                raise PolicyDenied(f"Bound Hook {hook_id!r} is not enabled")
        return selected

    async def drain(self) -> None:
        """Wait until all Hook work reachable from the current observer batch completes."""

        while self._background:
            batch = tuple(self._background)
            await asyncio.gather(*batch, return_exceptions=True)
            # Do not depend on add_done_callback scheduling to shrink the set. A
            # batch may already be complete when gather starts, in which case a
            # tight loop can otherwise starve those callbacks indefinitely.
            self._background.difference_update(batch)

    async def close(self, *, timeout_seconds: float = 5.0) -> None:
        """Drain asynchronous Hook observers, then cancel only overdue work."""

        if not self._background:
            return
        drain = asyncio.create_task(self.drain(), name="hook-observer-drain")
        _done, pending = await asyncio.wait(
            (drain,),
            timeout=max(0.0, timeout_seconds),
        )
        if not pending:
            return
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        pending_hooks = tuple(self._background)
        for task in pending_hooks:
            task.cancel()
        if pending_hooks:
            await asyncio.gather(*pending_hooks, return_exceptions=True)

    async def register(
        self,
        value: dict[str, Any],
        *,
        workspace_id: str | None = None,
        actor_id: str = "user_local",
    ) -> HookRecord:
        self._assert_project_definition_may_be_parsed(value, workspace_id)
        manifest, content_hash = self._compile(value, workspace_id)
        existing = self.repository.list(
            workspace_id=workspace_id,
            lifecycle_point=manifest.lifecycle_point,
            include_disabled=True,
        )
        candidates = [record.manifest for record in existing]
        candidates.append(manifest)
        try:
            self.compiler.order(candidates)
        except HookCycleError:
            await self._emit_definition_event(
                "hook.cycle_rejected",
                manifest,
                workspace_id=workspace_id,
                actor_id=actor_id,
                payload={"dependencies": {"before": manifest.before, "after": manifest.after}},
            )
            raise
        record = self.repository.create(manifest, content_hash, workspace_id=workspace_id)
        await self._emit_definition_event(
            "hook.definition_created",
            manifest,
            workspace_id=workspace_id,
            actor_id=actor_id,
            payload={
                "hook_version_id": record.version_id,
                "content_hash": record.content_hash,
                "ordering_class": record.ordering_class,
                "trust_class": record.trust_class,
            },
        )
        return record

    async def add_version(
        self,
        hook_id: str,
        value: dict[str, Any],
        *,
        expected_revision: int | None = None,
        actor_id: str = "user_local",
    ) -> HookRecord:
        current = self.repository.get(hook_id)
        self._assert_project_definition_may_be_parsed(value, current.workspace_id)
        manifest, content_hash = self._compile(value, current.workspace_id)
        others = [
            record.manifest
            for record in self.repository.list(
                workspace_id=current.workspace_id,
                lifecycle_point=manifest.lifecycle_point,
                include_disabled=True,
            )
            if record.id != hook_id
        ]
        self.compiler.order([*others, manifest])
        record = self.repository.add_version(
            hook_id,
            manifest,
            content_hash,
            expected_revision=expected_revision,
        )
        await self._emit_definition_event(
            "hook.version_created",
            manifest,
            workspace_id=current.workspace_id,
            actor_id=actor_id,
            payload={
                "hook_version_id": record.version_id,
                "content_hash": record.content_hash,
                "revision": record.revision,
            },
        )
        return record

    async def set_status(
        self,
        hook_id: str,
        status: HookStatus,
        *,
        expected_revision: int | None = None,
        actor_id: str = "user_local",
    ) -> HookRecord:
        record = self.repository.set_status(hook_id, status, expected_revision=expected_revision)
        kind = {
            HookStatus.ENABLED: "hook.enabled",
            HookStatus.DISABLED: "hook.disabled",
            HookStatus.DEPRECATED: "hook.deprecated",
            HookStatus.DRAFT: "hook.disabled",
        }[status]
        await self._emit_definition_event(
            kind,
            record.manifest,
            workspace_id=record.workspace_id,
            actor_id=actor_id,
            payload={"status": status.value, "revision": record.revision},
        )
        return record

    async def dispatch(
        self,
        lifecycle_point: LifecyclePoint,
        context: HookInvocationContext,
        *,
        recursion_depth: int = 0,
    ) -> HookDispatchResult:
        if not is_observer_lifecycle(lifecycle_point):
            return await asyncio.wait_for(
                self._dispatch_governed(
                    lifecycle_point,
                    context,
                    recursion_depth=recursion_depth,
                ),
                timeout=_OBSERVER_DISPATCH_TIMEOUT_SECONDS,
            )
        if lifecycle_point is LifecyclePoint.EVENT_AFTER_APPEND and recursion_depth > 0:
            return HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision="continue",
                annotations={"recursion_protected": True},
            )
        task = asyncio.create_task(
            self._dispatch_observer_isolated(
                lifecycle_point,
                context,
                recursion_depth=recursion_depth,
            ),
            name=f"hook-observer-{lifecycle_point.value}",
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return HookDispatchResult(
            lifecycle_point=lifecycle_point,
            decision="continue",
            annotations={"observer_scheduled": True},
        )

    async def _dispatch_observer_isolated(
        self,
        lifecycle_point: LifecyclePoint,
        context: HookInvocationContext,
        *,
        recursion_depth: int,
    ) -> HookDispatchResult:
        try:
            return await self._dispatch_governed(
                lifecycle_point,
                context,
                recursion_depth=recursion_depth,
            )
        except Exception as exc:  # noqa: BLE001 - committed observers are fail-isolated
            return HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision="continue",
                annotations={
                    "observer_failure": True,
                    "observer_error_type": type(exc).__name__,
                },
            )

    async def _dispatch_governed(
        self,
        lifecycle_point: LifecyclePoint,
        context: HookInvocationContext,
        *,
        recursion_depth: int,
    ) -> HookDispatchResult:
        if lifecycle_point is LifecyclePoint.EVENT_AFTER_APPEND and recursion_depth > 0:
            return HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision="continue",
                annotations={"recursion_protected": True},
            )
        context = self._govern_context(context)
        include_workspace = self._workspace_hooks_are_executable(context.workspace_id)
        records = self.repository.list(
            workspace_id=context.workspace_id if include_workspace else None,
            lifecycle_point=lifecycle_point,
            include_disabled=False,
        )
        execution_contexts = {
            record.id: self._execution_context(record, context) for record in records
        }
        manifests = self.compiler.order(
            [
                record.manifest
                for record in records
                if self._conditions_match(record, execution_contexts[record.id])
            ]
        )
        by_id = {record.id: record for record in records}
        if lifecycle_point is LifecyclePoint.COMMAND_BEFORE_VALIDATE:
            expected_plan = self._command_validation_plan_sha256.get()
            if expected_plan is not None:
                actual_plan = self._validation_plan_sha256(
                    [by_id[manifest.hook_id] for manifest in manifests]
                )
                if actual_plan != expected_plan:
                    raise Conflict("Command Hook validation plan changed before dispatch")
        results: list[HookResult] = []
        patches: list[dict[str, Any]] = []
        annotations: dict[str, Any] = {}
        observer_lifecycle = is_observer_lifecycle(lifecycle_point)
        for manifest in manifests:
            record = by_id[manifest.hook_id]
            execution_context = execution_contexts[record.id]
            if not manifest.execution.synchronous and self._event_observation_id.get() is None:
                if manifest.kind is not HookKind.OBSERVER:
                    raise InvalidDefinition("Only observer Hooks may execute asynchronously")
                task = asyncio.create_task(
                    self._invoke(record, execution_context, recursion_depth),
                    name=f"hook-{record.id}",
                )
                self._background.add(task)
                task.add_done_callback(self._background.discard)
                continue
            result = await self._invoke(record, execution_context, recursion_depth)
            results.append(result)
            patches.extend(result.patch)
            annotations.update(result.annotations)
            if result.decision != "continue" and not observer_lifecycle:
                return HookDispatchResult(
                    lifecycle_point=lifecycle_point,
                    decision=result.decision,
                    results=results,
                    patch=patches,
                    annotations=annotations,
                    approval_id=result.approval_id,
                )
        return HookDispatchResult(
            lifecycle_point=lifecycle_point,
            decision="continue",
            results=results,
            patch=patches,
            annotations=annotations,
        )

    @staticmethod
    def _validation_plan_sha256(records: Sequence[HookRecord]) -> str:
        encoded = json.dumps(
            [
                {
                    "position": position,
                    "hook_id": record.id,
                    "hook_version_id": record.version_id,
                    "content_hash": record.content_hash,
                    "status": record.status.value,
                    "revision": record.revision,
                }
                for position, record in enumerate(records)
            ],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    async def simulate(
        self,
        value: dict[str, Any],
        context: HookInvocationContext,
    ) -> HookResult:
        context = self._govern_context(context)
        require_active_trusted_workspace(
            self.store,
            context.workspace_id,
            operation="Hook simulation",
        )
        self._assert_project_definition_may_be_parsed(value, context.workspace_id)
        manifest, _ = self._compile(value, context.workspace_id)
        record = HookRecord(
            id=manifest.hook_id,
            name=manifest.name,
            title=manifest.title,
            scope=manifest.scope,
            workspace_id=context.workspace_id if manifest.scope is HookScope.WORKSPACE else None,
            status=manifest.status,
            ordering_class=self.compiler.ordering_class(manifest),
            trust_class=self.compiler.trust_class(manifest),
            revision=0,
            version_id="hookver_simulation",
            manifest=manifest,
            content_hash="simulation",
            created_at="",
            updated_at="",
        )
        return await self._execute(record, self._execution_context(record, context))

    async def simulate_record(
        self,
        record: HookRecord,
        context: HookInvocationContext,
    ) -> HookResult:
        """Test an existing immutable Hook without rebinding its authority context."""

        context = self._govern_context(context)
        require_active_trusted_workspace(
            self.store,
            context.workspace_id,
            operation="Hook test",
        )
        if record.scope is HookScope.WORKSPACE and record.workspace_id != context.workspace_id:
            raise PolicyDenied("Workspace Hook belongs to another workspace")
        return await self._execute(record, self._execution_context(record, context))

    async def resolve_approval(self, approval_id: str) -> HookResult:
        approval = await offload(self.store.get_approval, approval_id)
        if approval.continuation_kind != "hook" or approval.continuation_id is None:
            raise ValueError("Approval is not a Hook continuation")
        invocation = self.repository.get_invocation(approval.continuation_id)
        if invocation.approval_id != approval.id:
            raise Conflict("Hook invocation is bound to a different approval")
        if invocation.workspace_id != approval.workspace_id or invocation.run_id != approval.run_id:
            raise Conflict("Hook approval authority does not match its invocation")
        if approval.state is ApprovalState.PENDING:
            raise Conflict("Hook approval has not been decided")
        if invocation.state in {"completed", "failed"}:
            raise Conflict("Hook approval continuation is already terminal")
        if invocation.state != "awaiting_approval":
            raise Conflict("Hook invocation is not awaiting approval")
        try:
            require_active_trusted_workspace(
                self.store,
                approval.workspace_id,
                operation="Hook approval continuation",
            )
        except PolicyDenied:
            # Trust/state loss revokes this continuation before either the immutable
            # manifest or its stored input is parsed. Persist a structural terminal
            # denial so the shared approval outbox can complete without retrying it.
            result = HookResult(
                decision="deny",
                approval_id=approval.id,
                reason="Workspace authority is unavailable for Hook continuation",
                annotations={"authority_revalidated": False},
            )
            self.repository.update_invocation(
                invocation.id,
                state="failed",
                result=self._durable_result(result),
                decision="deny",
                approval_id=approval.id,
                error="workspace_authority_unavailable",
                expected_states={"awaiting_approval"},
            )
            await self.journal.append(
                EventAppend(
                    event_kind="hook.invocation_failed",
                    workspace_id=invocation.workspace_id,
                    run_id=invocation.run_id,
                    aggregate=AggregateRef(type="hook_invocation", id=invocation.id),
                    actor=Actor(type="system", id="hook_service"),
                    payload={
                        "hook_id": invocation.hook_id,
                        "hook_version_id": invocation.hook_version_id,
                        "decision": "deny",
                        "approval_id": approval.id,
                        "error_code": "workspace_authority_unavailable",
                    },
                    correlation_id=invocation.correlation_id,
                    # approval_ is an aggregate id, not a journal reference; the
                    # approval's own requested event is the traversable cause.
                    causation_id=(
                        await offload(
                            self.journal.latest_event_id,
                            invocation.run_id,
                            "approval.requested",
                            aggregate_id=approval.id,
                        )
                    )
                    if invocation.run_id
                    else None,
                )
            )
            return result
        record = self.repository.get_version(invocation.hook_version_id)
        context = HookInvocationContext.model_validate(invocation.input)
        if context.workspace_id != invocation.workspace_id or context.run_id != invocation.run_id:
            raise Conflict("Stored Hook context does not match its invocation authority")
        approved = approval.state is ApprovalState.APPROVED
        result = HookResult(
            decision="continue" if approved else "deny",
            approval_id=approval.id,
            reason=(
                "Operator approved the Hook continuation"
                if approved
                else "Operator denied the Hook continuation"
            ),
            annotations={"approval_override": approved},
        )
        try:
            self.repository.update_invocation(
                invocation.id,
                state="completed" if approved else "failed",
                result=self._durable_result(result),
                decision=result.decision,
                approval_id=approval.id,
                error=None if approved else result.reason,
                expected_states={"awaiting_approval"},
            )
        except Conflict:
            current = self.repository.get_invocation(invocation.id)
            if current.approval_id == approval.id and current.state in {
                "completed",
                "failed",
            }:
                raise Conflict("Hook approval continuation is already terminal") from None
            raise
        await self._emit_invocation_event(
            "hook.invocation_completed" if approved else "hook.invocation_failed",
            record,
            invocation.id,
            context,
            payload={
                "decision": result.decision,
                "approval_id": approval.id,
                "approval_state": approval.state.value,
            },
        )
        await self._emit_invocation_event(
            "hook.decision_recorded",
            record,
            invocation.id,
            context,
            payload={
                "decision": result.decision,
                "approval_id": approval.id,
                "approval_state": approval.state.value,
            },
        )
        return result

    async def resume_command_approval(self, approval_id: str) -> HookResult:
        """Return the exact decided Hook result, including after API eager resolution."""

        approval = await offload(self.store.get_approval, approval_id)
        if approval.continuation_kind != "hook" or approval.continuation_id is None:
            raise ValueError("Approval is not a Hook continuation")
        invocation = self.repository.get_invocation(approval.continuation_id)
        if invocation.approval_id != approval.id:
            raise Conflict("Hook invocation is bound to a different approval")
        if invocation.workspace_id != approval.workspace_id or invocation.run_id != approval.run_id:
            raise Conflict("Hook approval authority does not match its invocation")
        if approval.state is ApprovalState.PENDING:
            raise Conflict("Hook approval has not been decided")
        if invocation.state not in {"completed", "failed"}:
            try:
                return await self.resolve_approval(approval_id)
            except Conflict:
                # The approval decision endpoint eagerly resolves Hook continuations.
                # A same-key command retry may race that resolver after observing the
                # decided approval. Recover only the exact terminal invocation bound
                # to this approval; every other conflict remains fail-closed.
                invocation = self.repository.get_invocation(invocation.id)
                if invocation.approval_id != approval.id or invocation.state not in {
                    "completed",
                    "failed",
                }:
                    raise
        decision = invocation.decision
        if decision not in {"continue", "deny", "retry"}:
            decision = "continue" if invocation.state == "completed" else "deny"
        return HookResult(
            decision=cast(Literal["continue", "deny", "retry"], decision),
            approval_id=approval.id,
            annotations={"command_approval_replayed": True},
        )

    async def _invoke(
        self,
        record: HookRecord,
        context: HookInvocationContext,
        recursion_depth: int,
    ) -> HookResult:
        event_id = self._event_observation_id.get()
        command_id = self._command_validation_id.get()
        if event_id is None and command_id is None:
            invocation = self.repository.create_invocation(
                record,
                self._durable_context(context),
                recursion_depth,
            )
            claimed = True
        elif event_id is not None:
            digest = hashlib.sha256(
                f"{event_id}:{record.manifest.lifecycle_point.value}:{record.version_id}".encode()
            ).hexdigest()[:32]
            claimed, invocation = self.repository.claim_invocation(
                record,
                self._durable_context(context),
                recursion_depth,
                invocation_id=f"hookinv_event_{digest}",
            )
        else:
            assert command_id is not None
            digest = hashlib.sha256(
                f"{command_id}:{record.manifest.lifecycle_point.value}:{record.id}".encode()
            ).hexdigest()[:32]
            claimed, invocation = self.repository.claim_invocation(
                record,
                self._durable_context(context),
                recursion_depth,
                invocation_id=f"hookinv_command_{digest}",
            )
        if claimed:
            await self._emit_invocation_event(
                "hook.invocation_requested", record, invocation.id, context
            )
        elif invocation.state != "requested" and command_id is not None:
            return await self._replay_command_invocation(record, invocation)
        elif invocation.state != "requested":
            # A replay must never repeat an action whose durable invocation crossed
            # the started boundary. The prior outcome (or indeterminate started state)
            # remains visible through invocation evidence and producer health.
            if invocation.state == "started":
                self._event_indeterminate_count += 1
            return HookResult(
                decision="continue",
                annotations={
                    "event_replay_deduplicated": True,
                    "prior_invocation_state": invocation.state,
                },
            )
        try:
            self.repository.update_invocation(
                invocation.id,
                state="started",
                expected_states={"requested"},
            )
        except Conflict:
            return HookResult(
                decision="continue",
                annotations={"event_replay_deduplicated": True},
            )
        await self._emit_invocation_event("hook.invocation_started", record, invocation.id, context)
        try:
            result = await self._execute(record, context)
        except asyncio.CancelledError:
            # Cancellation is an execution outcome, not a reason to leave the
            # governed invocation indefinitely at the side-effect boundary. Commit
            # bounded terminal evidence, then preserve cooperative cancellation for
            # the caller.
            self.repository.update_invocation(
                invocation.id,
                state="failed",
                decision="deny",
                error="CancelledError: Hook execution cancelled",
                expected_states={"started"},
            )
            await self._emit_invocation_event(
                "hook.invocation_failed",
                record,
                invocation.id,
                context,
                payload={
                    "error_type": "CancelledError",
                    "error": "Hook execution cancelled",
                    "failure_policy": record.manifest.failure_policy.value,
                    "cancelled": True,
                },
            )
            raise
        except Exception as exc:  # noqa: BLE001 - failure policy owns all handler errors
            return await self._handle_failure(record, invocation.id, context, exc)
        if result.decision == "approval_required":
            if record.manifest.lifecycle_point is not LifecyclePoint.COMMAND_BEFORE_VALIDATE:
                return await self._reject_unsupported_approval(
                    record,
                    invocation.id,
                    context,
                    error_type="UnsupportedApprovalDecision",
                )
            return await self._suspend_for_approval(
                record,
                invocation.id,
                context,
                error_type=None,
            )
        self.repository.update_invocation(
            invocation.id,
            state="completed",
            result=self._durable_result(result),
            decision=result.decision,
            approval_id=result.approval_id,
        )
        await self._emit_invocation_event(
            "hook.invocation_completed",
            record,
            invocation.id,
            context,
            payload=self._result_event_payload(result),
        )
        await self._emit_invocation_event(
            "hook.decision_recorded",
            record,
            invocation.id,
            context,
            payload={
                "decision": result.decision,
                "reason_recorded": bool(result.reason),
            },
        )
        if result.patch:
            await self._emit_invocation_event(
                "hook.patch_proposed",
                record,
                invocation.id,
                context,
                payload={
                    "operation_count": len(result.patch),
                    "operation_types": sorted(
                        {
                            str(operation.get("op"))
                            for operation in result.patch
                            if operation.get("op") is not None
                        }
                    ),
                },
            )
        return result

    async def _replay_command_invocation(
        self,
        record: HookRecord,
        invocation: HookInvocationRecord,
    ) -> HookResult:
        """Reuse exact prior command-Hook evidence without re-executing its handler."""

        if invocation.state == "awaiting_approval":
            if invocation.approval_id is None:
                raise Conflict("Suspended command Hook has no approval authority")
            approval = await offload(self.store.get_approval, invocation.approval_id)
            if approval.state is ApprovalState.PENDING:
                return HookResult(
                    decision="approval_required",
                    approval_id=approval.id,
                    reason="Hook execution requires operator approval",
                )
            try:
                return await self.resolve_approval(approval.id)
            except Conflict:
                invocation = self.repository.get_invocation(invocation.id)
        if invocation.state in {"completed", "failed"}:
            decision = invocation.decision
            if decision in {"continue", "deny", "approval_required", "retry"}:
                return HookResult(
                    decision=cast(
                        Literal["continue", "deny", "approval_required", "retry"],
                        decision,
                    ),
                    approval_id=invocation.approval_id,
                    annotations={"command_hook_replayed": True},
                )
            if (
                invocation.state == "failed"
                and record.manifest.failure_policy is not FailurePolicy.FAIL_OPEN
            ):
                return HookResult(
                    decision="deny",
                    annotations={"command_hook_replayed": True},
                )
            return HookResult(
                decision="continue",
                annotations={"command_hook_replayed": True},
            )
        raise Conflict("Command Hook invocation is indeterminate and cannot be replayed")

    async def _execute(self, record: HookRecord, context: HookInvocationContext) -> HookResult:
        manifest = record.manifest
        validate_local_hook_instance(context.payload, manifest.input_schema)
        missing = sorted(set(manifest.required_capabilities) - set(context.effective_capabilities))
        if missing:
            raise PolicyDenied(
                "Hook effective capabilities do not satisfy its declaration",
                {"missing_capabilities": missing, "hook_id": record.id},
            )
        executor = self.executors.get(manifest.execution.mode)
        if executor is None:
            raise PolicyDenied(
                f"No governed executor is configured for {manifest.execution.mode.value} Hooks"
            )
        result: HookResult | None = None
        last_error: Exception | None = None
        for attempt in range(manifest.retry_policy.max_attempts):
            try:
                result = await asyncio.wait_for(
                    executor.execute(manifest, context),
                    timeout=manifest.execution.timeout_ms / 1000,
                )
                break
            except TimeoutError:
                # A bare TimeoutError is mapped by no handler and reached the operator
                # test/simulate routes as an untyped text/plain 500. Carry the same typed
                # problem shape as every other Hook failure.
                last_error = HookExecutionTimedOut(
                    hook_id=record.id,
                    timeout_ms=manifest.execution.timeout_ms,
                    attempts=attempt + 1,
                )
                if attempt + 1 < manifest.retry_policy.max_attempts:
                    await asyncio.sleep(manifest.retry_policy.backoff_ms / 1000)
            except Exception as exc:  # noqa: BLE001 - retry contract owns handler failures
                last_error = exc
                if attempt + 1 < manifest.retry_policy.max_attempts:
                    await asyncio.sleep(manifest.retry_policy.backoff_ms / 1000)
        if result is None:
            assert last_error is not None
            raise last_error
        safe_result = HookResult.model_validate(redact(result.model_dump(mode="json")))
        if safe_result.approval_id is not None:
            raise PolicyDenied("Hook handlers cannot supply approval identifiers")
        if safe_result.decision == "approval_required" and safe_result.patch:
            raise PolicyDenied("A Hook cannot return a patch before approval is decided")
        validate_local_hook_instance(
            safe_result.model_dump(mode="json"),
            manifest.output_schema,
        )
        self._validate_patch(manifest, safe_result.patch)
        return safe_result

    async def _handle_failure(
        self,
        record: HookRecord,
        invocation_id: str,
        context: HookInvocationContext,
        error: Exception,
    ) -> HookResult:
        manifest = record.manifest
        error_type = type(error).__name__
        # The durable invocation record is the operator's diagnosis surface, so a
        # sandboxed failure keeps a bounded, redacted cause there. Every other failure
        # keeps the fixed text: an in-process handler's exception message may carry
        # credentials. The canonical event keeps structural fields only either way.
        diagnostic_detail = durable_failure_detail(error)
        stored_error = f"{error_type}: {diagnostic_detail or 'Hook execution failed'}"
        self.repository.update_invocation(invocation_id, state="failed", error=stored_error)
        await self._emit_invocation_event(
            "hook.invocation_failed",
            record,
            invocation_id,
            context,
            payload={
                "error_type": error_type,
                "error": "Hook execution failed",
                "failure_policy": manifest.failure_policy.value,
                **structural_failure_payload(error),
            },
        )
        if manifest.failure_policy is FailurePolicy.FAIL_OPEN:
            return HookResult(
                decision="continue",
                reason="Hook failed open",
                annotations={"hook_failure": error_type, "hook_id": record.id},
            )
        if manifest.failure_policy is FailurePolicy.APPROVAL:
            if manifest.lifecycle_point is not LifecyclePoint.COMMAND_BEFORE_VALIDATE:
                result = HookResult(
                    decision="deny",
                    reason="Hook approval has no durable producer continuation",
                    annotations={
                        "approval_unavailable": True,
                        "lifecycle_point": manifest.lifecycle_point.value,
                    },
                )
                self.repository.update_invocation(
                    invocation_id,
                    state="failed",
                    result=self._durable_result(result),
                    decision="deny",
                    error=stored_error,
                    expected_states={"failed"},
                )
                await self._emit_invocation_event(
                    "hook.decision_recorded",
                    record,
                    invocation_id,
                    context,
                    payload={"decision": "deny", "approval_unavailable": True},
                )
                return result
            return await self._suspend_for_approval(
                record,
                invocation_id,
                context,
                error_type=error_type,
                stored_error=stored_error,
            )
        return HookResult(decision="deny", reason="Hook execution failed closed")

    async def _reject_unsupported_approval(
        self,
        record: HookRecord,
        invocation_id: str,
        context: HookInvocationContext,
        *,
        error_type: str,
    ) -> HookResult:
        """Fail closed without creating an orphan approval continuation."""

        result = HookResult(
            decision="deny",
            reason="Hook approval has no durable producer continuation",
            annotations={
                "approval_unavailable": True,
                "lifecycle_point": record.manifest.lifecycle_point.value,
            },
        )
        self.repository.update_invocation(
            invocation_id,
            state="failed",
            result=self._durable_result(result),
            decision="deny",
            error=f"{error_type}: approval continuation unavailable",
            expected_states={"started"},
        )
        await self._emit_invocation_event(
            "hook.invocation_failed",
            record,
            invocation_id,
            context,
            payload={
                "error_type": error_type,
                "error": "Hook approval continuation is unavailable",
                "failure_policy": record.manifest.failure_policy.value,
            },
        )
        await self._emit_invocation_event(
            "hook.decision_recorded",
            record,
            invocation_id,
            context,
            payload={"decision": "deny", "approval_unavailable": True},
        )
        return result

    async def _suspend_for_approval(
        self,
        record: HookRecord,
        invocation_id: str,
        context: HookInvocationContext,
        *,
        error_type: str | None,
        stored_error: str | None = None,
    ) -> HookResult:
        manifest = record.manifest
        if manifest.lifecycle_point is not LifecyclePoint.COMMAND_BEFORE_VALIDATE:
            raise InvalidDefinition(
                "Hook approval requires a durable command.before_validate continuation"
            )
        command_id = context.payload.get("command_id")
        command_type = context.payload.get("command_type")
        request_sha256 = context.payload.get("request_sha256")
        approval_scope = context.payload.get("approval_scope")
        approval_duration = context.payload.get("approval_duration")
        if (
            not isinstance(command_id, str)
            or not command_id
            or len(command_id) > 128
            or not isinstance(command_type, str)
            or not command_type
            or len(command_type) > 128
            or not isinstance(request_sha256, str)
            or len(request_sha256) != 64
            or any(character not in "0123456789abcdef" for character in request_sha256)
            or approval_scope != "once"
            or approval_duration != "single_command_execution"
        ):
            raise InvalidDefinition(
                "Command Hook approval lacks bounded structural request authority"
            )
        if (
            self._command_validation_id.get() != command_id
            or self._command_validation_plan_sha256.get() is None
        ):
            raise InvalidDefinition(
                "Command Hook approval requires a pinned command lifecycle scope"
            )
        title = f"Approve one-time command: {command_type}"
        summary = "Approve this exact command request after reviewing its Hook evidence."
        details: dict[str, Any] = {
            "hook_id": record.id,
            "hook_version_id": record.version_id,
            "lifecycle_point": manifest.lifecycle_point.value,
            "error_type": error_type,
            "command_type": command_type,
            "command_id": command_id,
            "workspace_id": context.workspace_id,
            "actor_type": context.actor_type,
            "actor_id": context.actor_id,
            "approval_scope": approval_scope,
            "approval_duration": approval_duration,
            "request_sha256": request_sha256,
        }
        for field_name in ("run_id", "task_id", "agent_instance_id"):
            field_value = getattr(context, field_name)
            if field_value is not None:
                details[field_name] = field_value
        approval = self.store.create_approval(
            context.workspace_id,
            context.run_id,
            "hook_execution",
            title,
            summary,
            details,
            continuation_kind="hook",
            continuation_id=invocation_id,
        )
        self.repository.update_invocation(
            invocation_id,
            state="awaiting_approval",
            decision="approval_required",
            approval_id=approval.id,
            error=stored_error,
        )
        await self.journal.append(
            EventAppend(
                event_kind="approval.requested",
                workspace_id=context.workspace_id,
                run_id=context.run_id,
                agent_instance_id=context.agent_instance_id,
                aggregate=AggregateRef(type="approval", id=approval.id),
                actor=Actor(type="system", id="hook_service"),
                payload={
                    "approval_id": approval.id,
                    "kind": approval.kind,
                    "continuation_kind": "hook",
                    "continuation_id": invocation_id,
                    "hook_id": record.id,
                    "hook_version_id": record.version_id,
                    "title": title,
                    "summary": summary,
                    "command_type": command_type,
                    "command_id": command_id,
                    "workspace_id": context.workspace_id,
                    "run_id": context.run_id,
                    "task_id": context.task_id,
                    "agent_instance_id": context.agent_instance_id,
                    "actor_type": context.actor_type,
                    "actor_id": context.actor_id,
                    "approval_scope": approval_scope,
                    "approval_duration": approval_duration,
                    "request_sha256": request_sha256,
                },
                correlation_id=context.correlation_id,
                causation_id=event_causation_id(context.causation_id),
            )
        )
        await self._emit_invocation_event(
            "hook.approval_required",
            record,
            invocation_id,
            context,
            payload={"approval_id": approval.id, "error_type": error_type},
        )
        return HookResult(
            decision="approval_required",
            approval_id=approval.id,
            reason="Hook execution requires operator approval",
        )

    def _assert_project_definition_may_be_parsed(
        self, value: dict[str, Any], workspace_id: str | None
    ) -> None:
        if value.get("scope") != HookScope.WORKSPACE.value:
            return
        if workspace_id is None:
            raise ValueError("workspace_id is required before loading a workspace Hook")
        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="Project-local Hook loading",
        )

    def _workspace_hooks_are_executable(self, workspace_id: str) -> bool:
        try:
            require_active_trusted_workspace(
                self.store,
                workspace_id,
                operation="Project-local Hook dispatch",
            )
        except PolicyDenied:
            return False
        return True

    def _compile(
        self,
        value: dict[str, Any],
        workspace_id: str | None,
    ) -> tuple[HookManifest, str]:
        manifest, content_hash = self.compiler.compile(value)
        if manifest.scope is not HookScope.WORKSPACE or self._handler_pinner is None:
            return manifest, content_hash
        if workspace_id is None:
            raise ValueError("workspace_id is required for a workspace Hook")
        pinned = self._handler_pinner(manifest, workspace_id)
        return self.compiler.compile(pinned.model_dump(mode="json"))

    def _govern_context(self, context: HookInvocationContext) -> HookInvocationContext:
        """Validate relational authority and remove credentials before persistence/execution."""

        self.store.get_workspace(context.workspace_id)
        if context.run_id is not None:
            run = self.store.get_run(context.run_id)
            if run.workspace_id != context.workspace_id:
                raise PolicyDenied("Hook run belongs to another workspace")
        if context.task_id is not None:
            task = self.store.get_task(context.task_id)
            if context.run_id is None or task.run_id != context.run_id:
                raise PolicyDenied("Hook task belongs to another run")
        if context.agent_instance_id is not None:
            agent = self.store.get_agent_instance(context.agent_instance_id)
            if context.run_id is None or agent.run_id != context.run_id:
                raise PolicyDenied("Hook agent belongs to another run")
        governed = HookInvocationContext.model_validate(redact(context.model_dump(mode="json")))
        if self._capability_provider is not None:
            governed = governed.model_copy(
                update={"effective_capabilities": sorted(set(self._capability_provider(governed)))}
            )
        return governed

    def _execution_context(
        self,
        record: HookRecord,
        context: HookInvocationContext,
    ) -> HookInvocationContext:
        active = self._active_hook_bindings.get()
        selected = active is not None and record.id in active.hook_ids
        if active is not None and active.workspace_id != context.workspace_id:
            raise PolicyDenied("Skill Hook binding escaped its workspace authority")
        payload = dict(context.payload)
        if selected:
            payload.update(
                {
                    "skill_binding_id": record.id,
                    "skill_binding_selected": True,
                }
            )
        content_granted = (
            HOOK_CONTEXT_CONTENT_CAPABILITY in record.manifest.required_capabilities
            and HOOK_CONTEXT_CONTENT_CAPABILITY in context.effective_capabilities
        )
        if record.scope is HookScope.WORKSPACE and not content_granted:
            payload = self._structural_payload(payload)
        return context.model_copy(update={"payload": payload})

    @classmethod
    def _structural_payload(cls, payload: dict[str, Any]) -> dict[str, Any]:
        """Expose bounded operation facts to project code, never content by default."""

        structural: dict[str, Any] = {"structural_only": True}
        redacted_shapes: dict[str, int] = {}
        for key, value in payload.items():
            safe = cls._structural_value(key, value)
            if safe is not None:
                structural[key] = safe
                continue
            shape = cls._value_shape(value)
            redacted_shapes[shape] = redacted_shapes.get(shape, 0) + 1
        structural["redacted_field_count"] = sum(redacted_shapes.values())
        structural["redacted_shapes"] = redacted_shapes
        return structural

    @staticmethod
    def _structural_value(key: str, value: Any) -> str | bool | int | float | None:
        if key == "request_sha256" and isinstance(value, str):
            if len(value) == 64 and all(character in "0123456789abcdef" for character in value):
                return value
            return None
        if key == "command_id" and isinstance(value, str):
            if 1 <= len(value) <= 128 and all(
                character.isalnum() or character in "._:-" for character in value
            ):
                return value
            return None
        if key in _STRUCTURAL_TEXT_KEYS and isinstance(value, str):
            return value[:256]
        if (
            key in _STRUCTURAL_BOOL_KEYS
            or key.startswith("has_")
            or key.endswith("_recorded")
            or key.endswith("_present")
        ) and isinstance(value, bool):
            return value
        numeric_key = (
            key in _STRUCTURAL_NUMBER_KEYS or key.endswith("_count") or key.endswith("_bytes")
        )
        if numeric_key and not isinstance(value, bool):
            if isinstance(value, int) and 0 <= value <= 2**63 - 1:
                return value
            if isinstance(value, float) and math.isfinite(value) and 0 <= value <= 2**63 - 1:
                return value
        return None

    @staticmethod
    def _value_shape(value: Any) -> str:
        if isinstance(value, str):
            return "string"
        if isinstance(value, dict):
            return "object"
        if isinstance(value, (list, tuple, set)):
            return "array"
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, (int, float)):
            return "number"
        return "other"

    @staticmethod
    def _conditions_match(record: HookRecord, context: HookInvocationContext) -> bool:
        for key, expected in record.manifest.conditions.items():
            actual: Any = context.payload
            for part in key.split("."):
                if not isinstance(actual, dict) or part not in actual:
                    return False
                actual = actual[part]
            if actual != expected:
                return False
        return True

    @staticmethod
    def _validate_patch(manifest: HookManifest, patch: Iterable[dict[str, Any]]) -> None:
        patch = list(patch)
        if len(patch) > 4_096:
            raise InvalidDefinition("Hook patch exceeds the operation-count limit")
        encoded_patch = json.dumps(patch, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded_patch) > 1_000_000:
            raise InvalidDefinition("Hook patch exceeds the serialized-size limit")
        if patch and not manifest.mutation_policy.allowed:
            raise PolicyDenied("Hook patch mutation is not allowed by policy")
        if patch and manifest.kind not in {HookKind.TRANSFORMER, HookKind.WRAPPER}:
            raise InvalidDefinition("This Hook kind may not return a patch")
        allowed = manifest.mutation_policy.paths
        for operation in patch:
            if operation.get("op") not in {"add", "remove", "replace", "test"}:
                raise InvalidDefinition("Hook patch contains an unsupported JSON Patch operation")
            path = operation.get("path")
            if not isinstance(path, str) or not path.startswith("/"):
                raise InvalidDefinition("Hook patch paths must be absolute JSON Pointers")
            if allowed and not any(path == root or path.startswith(f"{root}/") for root in allowed):
                raise PolicyDenied(f"Hook patch path {path!r} is outside its mutation policy")

    @staticmethod
    def _durable_result(result: HookResult) -> dict[str, Any]:
        """Persist only bounded structural evidence, never free-form handler output."""

        return {
            "decision": result.decision,
            "approval_id": result.approval_id,
            "annotation_count": len(result.annotations),
            "message_count": len(result.messages),
            "artifact_ref_count": len(result.artifact_refs),
            "evidence_ref_count": len(result.evidence_refs),
            "reason_recorded": bool(result.reason),
            "patch_operation_count": len(result.patch),
        }

    @staticmethod
    def _result_event_payload(result: HookResult) -> dict[str, Any]:
        return {
            "decision": result.decision,
            "approval_id": result.approval_id,
            "annotation_count": len(result.annotations),
            "message_count": len(result.messages),
            "artifact_ref_count": len(result.artifact_refs),
            "evidence_ref_count": len(result.evidence_refs),
            "patch_operation_count": len(result.patch),
        }

    @classmethod
    def _durable_context(cls, context: HookInvocationContext) -> HookInvocationContext:
        """Retain bounded authority facts without lifecycle payload content."""

        return context.model_copy(
            update={
                "payload": cls._structural_payload(context.payload),
                "effective_capabilities": [],
            }
        )

    async def _emit_definition_event(
        self,
        kind: str,
        manifest: HookManifest,
        *,
        workspace_id: str | None,
        actor_id: str,
        payload: dict[str, Any],
    ) -> None:
        if workspace_id is None:
            workspaces = await offload(self.store.list_workspaces)
            if not workspaces:
                return
            workspace_id = workspaces[0].id
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=workspace_id,
                aggregate=AggregateRef(type="hook", id=manifest.hook_id),
                actor=Actor(type="operator", id=actor_id),
                payload={
                    "hook_id": manifest.hook_id,
                    "hook_version": manifest.version,
                    "lifecycle_point": manifest.lifecycle_point.value,
                    **payload,
                },
                correlation_id=new_id("corr"),
            )
        )

    async def _emit_invocation_event(
        self,
        kind: str,
        record: HookRecord,
        invocation_id: str,
        context: HookInvocationContext,
        *,
        payload: dict[str, Any] | None = None,
    ) -> None:
        actor_type: Literal["agent", "system"] = (
            "agent" if context.actor_type == "agent" else "system"
        )
        linked_cause = event_causation_id(context.causation_id)
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=context.workspace_id,
                run_id=context.run_id,
                turn_id=context.turn_id,
                task_id=context.task_id,
                agent_instance_id=context.agent_instance_id,
                aggregate=AggregateRef(type="hook_invocation", id=invocation_id),
                actor=Actor(type=actor_type, id=context.actor_id),
                payload={
                    "hook_id": record.id,
                    "hook_version_id": record.version_id,
                    "hook_invocation_id": invocation_id,
                    "lifecycle_point": record.manifest.lifecycle_point.value,
                    # A dispatching cause that is not an event id (a model request, a
                    # tool call) cannot be a journal link, but discarding it would lose
                    # what triggered this Hook. Keep it as payload provenance.
                    **(
                        {"cause_ref": context.causation_id}
                        if context.causation_id is not None and linked_cause is None
                        else {}
                    ),
                    **(payload or {}),
                },
                correlation_id=context.correlation_id,
                causation_id=linked_cause,
            )
        )


__all__ = ["HookService"]
