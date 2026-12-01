from __future__ import annotations

from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.execution.backends.base import (
    ExecutionBackend,
    OneShotProcessBackend,
)
from punty.execution.models import (
    ExecutionEnvelope,
    ExecutionResult,
    execution_envelope_projection,
    execution_result_for_audit,
    execution_result_projection,
)
from punty.hooks.dispatch import (
    HookDispatch,
    HookProducerHealth,
    dispatch_before,
    dispatch_observer,
    producer_health,
)
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.ids import event_causation_id
from punty.store.base import SqlStore
from punty.store.executor import offload


class ExecutionManager:
    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        hooks: HookDispatch | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.hooks = hooks
        self.backends: dict[str, ExecutionBackend] = {}

    def bind_hook_dispatcher(self, hooks: HookDispatch) -> None:
        self.hooks = hooks

    def hook_producer_health(self) -> list[HookProducerHealth]:
        reason = "ExecutionManager has not been bound to the application Hook authority"
        return [
            producer_health(
                point, "ExecutionManager.execute", self.hooks, unavailable_reason=reason
            )
            for point in (
                LifecyclePoint.PROCESS_BEFORE_SPAWN,
                LifecyclePoint.PROCESS_AFTER_SPAWN,
                LifecyclePoint.PROCESS_ON_EXIT,
            )
        ]

    def register_backend(self, backend: ExecutionBackend) -> None:
        self.backends[backend.name] = backend

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        run = await offload(self.store.get_run, envelope.run_id)
        backend = self.backends.get(envelope.backend)
        if backend is None:
            raise RuntimeError(f"Execution backend {envelope.backend!r} is not registered")
        process_boundary = self._is_hook_visible_process(backend, envelope)
        context: HookInvocationContext | None = None
        if process_boundary:
            context = HookInvocationContext(
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=envelope.agent_instance_id,
                actor_type="system",
                actor_id="execution_manager",
                correlation_id=envelope.correlation_id,
                causation_id=envelope.tool_call_id,
                payload={
                    "execution_id": envelope.execution_id,
                    "tool_call_id": envelope.tool_call_id,
                    "tool_name": envelope.tool_name,
                    "tool_version": envelope.tool_version,
                    "backend": envelope.backend,
                    "sandbox_profile": envelope.sandbox_profile,
                    "network_profile": envelope.network_profile,
                    "workspace_access": envelope.workspace_mount.access,
                    "secret_ref_count": len(envelope.secret_refs),
                    "resource_limits": envelope.resources.model_dump(mode="json"),
                },
            )
            await dispatch_before(
                self.hooks,
                LifecyclePoint.PROCESS_BEFORE_SPAWN,
                context,
            )
        self.store.create_execution_job(envelope.model_dump(mode="json"))
        await self.journal.append(
            EventAppend(
                event_kind="execution.queued",
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=envelope.agent_instance_id,
                aggregate=AggregateRef(type="execution", id=envelope.execution_id),
                actor=Actor(type="system", id="execution_manager"),
                payload=execution_envelope_projection(envelope),
                correlation_id=envelope.correlation_id,
                causation_id=event_causation_id(envelope.causation_id),
            )
        )
        self.store.update_execution_job(envelope.execution_id, "running")
        await self.journal.append(
            EventAppend(
                event_kind="execution.started",
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=envelope.agent_instance_id,
                aggregate=AggregateRef(type="execution", id=envelope.execution_id),
                actor=Actor(type="worker", id=backend.name),
                payload={"backend": backend.name, "sandbox_profile": envelope.sandbox_profile},
                correlation_id=envelope.correlation_id,
                causation_id=event_causation_id(envelope.causation_id),
            )
        )
        if not process_boundary:
            result = await backend.execute(envelope)
        else:
            assert context is not None
            assert isinstance(backend, OneShotProcessBackend)
            lifecycle = _HookProcessLifecycle(self.hooks, context, backend.name)
            result = await backend.execute_one_shot(envelope, lifecycle)
        kind = "execution.completed" if result.status.value == "succeeded" else "execution.failed"
        stored_result = execution_result_for_audit(
            result,
            envelope.audit_output_policy,
        )
        self.store.update_execution_job(
            envelope.execution_id,
            result.status.value,
            stored_result.model_dump(mode="json"),
        )
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=envelope.agent_instance_id,
                aggregate=AggregateRef(type="execution", id=envelope.execution_id),
                actor=Actor(type="worker", id=backend.name),
                payload=execution_result_projection(result),
                correlation_id=envelope.correlation_id,
                causation_id=event_causation_id(envelope.causation_id),
            )
        )
        return result

    async def execute_workspace_service(
        self,
        envelope: ExecutionEnvelope,
        *,
        actor_id: str,
    ) -> ExecutionResult:
        """Run a platform-owned workspace sandbox without inventing an Agent.

        ``execution_jobs`` is intentionally agent/run scoped. Workspace service
        execution instead records structural canonical execution events, preserving a
        durable audit boundary without inserting fake domain identities.
        """

        workspace = await offload(self.store.get_workspace, envelope.workspace_id)
        expected_run = f"platform_workspace_{workspace.id}"
        if envelope.run_id != expected_run or envelope.agent_instance_id != actor_id:
            raise RuntimeError("workspace service execution identity is invalid")
        backend = self.backends.get(envelope.backend)
        if backend is None:
            raise RuntimeError(f"Execution backend {envelope.backend!r} is not registered")
        process_context = HookInvocationContext(
            workspace_id=workspace.id,
            actor_type="service",
            actor_id=actor_id,
            correlation_id=envelope.correlation_id,
            causation_id=envelope.tool_call_id,
            payload={
                "execution_id": envelope.execution_id,
                "tool_call_id": envelope.tool_call_id,
                "tool_name": envelope.tool_name,
                "tool_version": envelope.tool_version,
                "backend": envelope.backend,
                "sandbox_profile": envelope.sandbox_profile,
                "network_profile": envelope.network_profile,
                "workspace_access": envelope.workspace_mount.access,
                "secret_ref_count": len(envelope.secret_refs),
                "resource_limits": envelope.resources.model_dump(mode="json"),
                "owner": "workspace_service",
            },
        )
        process_boundary = self._is_hook_visible_process(backend, envelope)
        if process_boundary:
            await dispatch_before(
                self.hooks,
                LifecyclePoint.PROCESS_BEFORE_SPAWN,
                process_context,
            )
        await self._workspace_execution_event(
            "execution.queued",
            envelope,
            actor=Actor(type="system", id=actor_id),
            payload={
                **execution_envelope_projection(envelope),
                "workspace_service": True,
            },
        )
        await self._workspace_execution_event(
            "execution.started",
            envelope,
            actor=Actor(type="worker", id=backend.name),
            payload={
                "backend": backend.name,
                "sandbox_profile": envelope.sandbox_profile,
                "workspace_service": True,
            },
        )
        try:
            if process_boundary:
                assert isinstance(backend, OneShotProcessBackend)
                result = await backend.execute_one_shot(
                    envelope,
                    _HookProcessLifecycle(self.hooks, process_context, backend.name),
                )
            else:
                result = await backend.execute(envelope)
        except BaseException as exc:
            await self._workspace_execution_event(
                "execution.failed",
                envelope,
                actor=Actor(type="worker", id=backend.name),
                payload={
                    "workspace_service": True,
                    "completed": True,
                    "error_type": type(exc).__name__,
                },
            )
            raise
        await self._workspace_execution_event(
            ("execution.completed" if result.status.value == "succeeded" else "execution.failed"),
            envelope,
            actor=Actor(type="worker", id=backend.name),
            payload={
                **execution_result_projection(result),
                "workspace_service": True,
            },
        )
        return result

    @staticmethod
    def _is_hook_visible_process(
        backend: ExecutionBackend,
        envelope: ExecutionEnvelope,
    ) -> bool:
        # A sandboxed Hook is itself an implementation detail of Hook dispatch.
        # Redispatching process Hooks around that runner would recursively invoke the
        # same project Hook. Structural execution events remain authoritative evidence.
        return (
            isinstance(backend, OneShotProcessBackend)
            and envelope.metadata.get("sandbox_adapter") != "hook_runner"
        )

    async def _workspace_execution_event(
        self,
        kind: str,
        envelope: ExecutionEnvelope,
        *,
        actor: Actor,
        payload: dict[str, object],
    ) -> None:
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=envelope.workspace_id,
                aggregate=AggregateRef(type="execution", id=envelope.execution_id),
                actor=actor,
                payload=payload,
                correlation_id=envelope.correlation_id,
                causation_id=event_causation_id(envelope.causation_id),
            )
        )

    async def health(self) -> list[dict[str, object]]:
        return [await backend.health() for backend in self.backends.values()]


class _HookProcessLifecycle:
    """Idempotent adapter called by a one-shot backend at the real child boundary."""

    def __init__(
        self,
        hooks: HookDispatch | None,
        context: HookInvocationContext,
        backend_name: str,
    ) -> None:
        self.hooks = hooks
        self.context = context
        self.backend_name = backend_name
        self.spawned = False
        self.exited = False

    async def after_spawn(self) -> None:
        if self.spawned:
            return
        self.spawned = True
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.PROCESS_AFTER_SPAWN,
            self.context.model_copy(
                update={
                    "payload": {
                        "execution_id": self.context.payload["execution_id"],
                        "backend": self.backend_name,
                        "spawned": True,
                    }
                }
            ),
        )

    async def on_exit(self, *, return_code: int | None) -> None:
        # Do not manufacture an exit for a backend that never reported a spawn.
        if not self.spawned or self.exited:
            return
        self.exited = True
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.PROCESS_ON_EXIT,
            self.context.model_copy(
                update={
                    "payload": {
                        "execution_id": self.context.payload["execution_id"],
                        "backend": self.backend_name,
                        "completed": True,
                        "exit_code_recorded": return_code is not None,
                    }
                }
            ),
        )
