from __future__ import annotations

import asyncio
from typing import Any

import pytest

from punty.api.routers.hooks import (
    create_hook,
    create_hook_version,
    disable_hook,
    simulate_hook,
)
from punty.api.routers.hooks import (
    test_hook as invoke_hook_test,
)
from punty.api.routers.skills import _execute_command
from punty.api.routers.workspace_git import _run_git_command
from punty.domain import CommandActor, CommandEnvelope
from punty.errors import NotFound
from punty.events.hub import EventHub
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.execution.backends.base import (
    ExecutionBackend,
    OneShotProcessBackend,
    ProcessLifecycle,
)
from punty.execution.backends.connector import ConnectorExecutor
from punty.execution.backends.local_dev import LocalDevExecutor
from punty.execution.backends.native import NativeToolExecutor
from punty.execution.backends.podman import PodmanExecutor
from punty.execution.models import (
    ExecutionEnvelope,
    ExecutionResult,
    ExecutionState,
    WorkspaceMount,
)
from punty.hooks import (
    BuiltinHookExecutor,
    CommandHookLifecycle,
    HookCompiler,
    HookLifecycleBlocked,
    HookRepository,
    HookResult,
    HookService,
    IsolatedHookExecutor,
    LifecyclePoint,
)
from punty.hooks.commands import CommandAuthorityUnavailable
from punty.hooks.executors import BrokeredHookRunner
from punty.hooks.models import (
    HookDispatchResult,
    HookInvocationContext,
    HookManifest,
    HookSimulationRequest,
    HookStateChangeRequest,
)
from punty.ids import new_id
from punty.skills.models import SkillResolveRequest
from punty.time import iso_now
from punty.workspace.git_models import GitRepositoryCreateRequest
from tests.model_helpers import make_request, make_run_and_agent


class RecordingHooks:
    def __init__(
        self,
        decisions: dict[LifecyclePoint, HookDispatchResult] | None = None,
        *,
        fail_at: set[LifecyclePoint] | None = None,
        process_release: asyncio.Event | None = None,
    ) -> None:
        self.decisions = decisions or {}
        self.fail_at = fail_at or set()
        self.process_release = process_release
        self.calls: list[tuple[LifecyclePoint, HookInvocationContext]] = []

    async def dispatch(
        self,
        lifecycle_point: LifecyclePoint,
        context: HookInvocationContext,
        *,
        recursion_depth: int = 0,
    ) -> HookDispatchResult:
        del recursion_depth
        self.calls.append((lifecycle_point, context))
        if (
            lifecycle_point is LifecyclePoint.PROCESS_AFTER_SPAWN
            and self.process_release is not None
        ):
            self.process_release.set()
        if lifecycle_point in self.fail_at:
            raise RuntimeError("observer sentinel failure")
        return self.decisions.get(
            lifecycle_point,
            HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision="continue",
            ),
        )


@pytest.mark.asyncio
async def test_observer_drains_retire_already_completed_task_snapshots(state: Any) -> None:
    completed = asyncio.create_task(asyncio.sleep(0))
    await completed
    state.hooks._background.add(completed)
    state.hub._observer_tasks.add(completed)

    await asyncio.wait_for(state.hooks.drain(), timeout=1.0)
    await asyncio.wait_for(state.hub.drain_observers(), timeout=1.0)

    assert not state.hooks._background
    assert not state.hub._observer_tasks


class SentinelBackend(OneShotProcessBackend):
    name = "sentinel"

    def __init__(self, order: list[str], release: asyncio.Event) -> None:
        self.order = order
        self.release = release
        self.calls = 0

    async def execute_one_shot(
        self,
        envelope: ExecutionEnvelope,
        lifecycle: ProcessLifecycle,
    ) -> ExecutionResult:
        self.calls += 1
        self.order.append("backend.started")
        await lifecycle.after_spawn()
        await self.release.wait()
        self.order.append("backend.exited")
        await lifecycle.on_exit(return_code=0)
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=ExecutionState.SUCCEEDED,
            started_at=iso_now(),
            completed_at=iso_now(),
            duration_ms=1,
        )

    async def health(self) -> dict[str, object]:
        return {"backend": self.name, "healthy": True}


class ServiceBackend(ExecutionBackend):
    def __init__(self, name: str) -> None:
        self.name = name

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=ExecutionState.SUCCEEDED,
            started_at=iso_now(),
            completed_at=iso_now(),
            duration_ms=1,
        )

    async def health(self) -> dict[str, object]:
        return {"backend": self.name, "healthy": True}


def _envelope(state: Any, tmp_path: Any) -> ExecutionEnvelope:
    workspace = state.store.create_workspace("producer", str(tmp_path / "workspace"))
    run = state.store.create_run(
        workspace.id,
        "producer",
        "root-architect",
        "logical/general",
        1.0,
    )
    definition = state.agent_registry.register(
        __import__("punty.agents.builtins", fromlist=["builtins"]).builtins()[1]
    )
    agent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        definition["name"],
        definition["title"],
        "logical/general",
        set(),
        workspace_path=str(tmp_path / "agent"),
    )
    return ExecutionEnvelope(
        execution_id=new_id("exec"),
        tool_call_id=new_id("toolcall"),
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=agent.id,
        tool_name="test.sentinel",
        tool_version="1.0.0",
        arguments={"secret": "HOOK_PRODUCER_SENTINEL"},
        backend=SentinelBackend.name,
        sandbox_profile="test",
        workspace_mount=WorkspaceMount(source=agent.workspace_path or ""),
        correlation_id=new_id("corr"),
    )


@pytest.mark.asyncio
async def test_model_before_route_is_a_real_gate_without_prompt_leak(state: Any) -> None:
    run, agent_id = await make_run_and_agent(state, "before-route")
    denied = HookDispatchResult(
        lifecycle_point=LifecyclePoint.MODEL_BEFORE_ROUTE,
        decision="deny",
    )
    hooks = RecordingHooks({LifecyclePoint.MODEL_BEFORE_ROUTE: denied})
    state.models.bind_hook_dispatcher(hooks)
    request = make_request(
        run,
        agent_id,
        prompt="MODEL_ROUTE_SECRET_SENTINEL",
    )

    with pytest.raises(HookLifecycleBlocked) as caught:
        await state.models.invoke(request, new_id("corr"))

    assert caught.value.code == "hook_denied"
    assert [point for point, _ in hooks.calls] == [LifecyclePoint.MODEL_BEFORE_ROUTE]
    payload = hooks.calls[0][1].payload
    assert "MODEL_ROUTE_SECRET_SENTINEL" not in str(payload)
    assert payload["message_count"] == 1
    assert not any(
        event.event_kind == "model.route_requested" and event.aggregate.id == request.request_id
        for event in state.store.read_events_from()
    )


@pytest.mark.asyncio
async def test_execution_process_points_wrap_the_authoritative_backend_task(
    state: Any,
    tmp_path: Any,
) -> None:
    envelope = _envelope(state, tmp_path)
    release = asyncio.Event()
    order: list[str] = []

    class OrderedHooks(RecordingHooks):
        async def dispatch(
            self,
            lifecycle_point: LifecyclePoint,
            context: HookInvocationContext,
            *,
            recursion_depth: int = 0,
        ) -> HookDispatchResult:
            order.append(lifecycle_point.value)
            return await super().dispatch(
                lifecycle_point,
                context,
                recursion_depth=recursion_depth,
            )

    hooks = OrderedHooks(process_release=release)
    backend = SentinelBackend(order, release)
    state.execution.bind_hook_dispatcher(hooks)
    state.execution.register_backend(backend)

    result = await state.execution.execute(envelope)

    assert result.status is ExecutionState.SUCCEEDED
    assert order == [
        LifecyclePoint.PROCESS_BEFORE_SPAWN.value,
        "backend.started",
        LifecyclePoint.PROCESS_AFTER_SPAWN.value,
        "backend.exited",
        LifecyclePoint.PROCESS_ON_EXIT.value,
    ]
    for _point, context in hooks.calls:
        assert "HOOK_PRODUCER_SENTINEL" not in str(context.payload)


@pytest.mark.asyncio
async def test_process_before_decision_prevents_backend_spawn(
    state: Any,
    tmp_path: Any,
) -> None:
    envelope = _envelope(state, tmp_path)
    release = asyncio.Event()
    release.set()
    backend = SentinelBackend([], release)
    hooks = RecordingHooks(
        {
            LifecyclePoint.PROCESS_BEFORE_SPAWN: HookDispatchResult(
                lifecycle_point=LifecyclePoint.PROCESS_BEFORE_SPAWN,
                decision="retry",
            )
        }
    )
    state.execution.bind_hook_dispatcher(hooks)
    state.execution.register_backend(backend)

    with pytest.raises(HookLifecycleBlocked) as caught:
        await state.execution.execute(envelope)

    assert caught.value.code == "hook_retry_required"
    assert backend.calls == 0
    assert state.store.get_execution_job(envelope.execution_id) is None


@pytest.mark.asyncio
async def test_after_process_failures_cannot_corrupt_completed_execution(
    state: Any,
    tmp_path: Any,
) -> None:
    envelope = _envelope(state, tmp_path)
    release = asyncio.Event()
    hooks = RecordingHooks(
        fail_at={
            LifecyclePoint.PROCESS_AFTER_SPAWN,
            LifecyclePoint.PROCESS_ON_EXIT,
        },
        process_release=release,
    )
    backend = SentinelBackend([], release)
    state.execution.bind_hook_dispatcher(hooks)
    state.execution.register_backend(backend)

    result = await state.execution.execute(envelope)

    assert result.status is ExecutionState.SUCCEEDED
    assert state.store.get_execution_job(envelope.execution_id)["state"] == "succeeded"


@pytest.mark.asyncio
async def test_service_backends_do_not_emit_process_lifecycle_hooks(
    state: Any,
    tmp_path: Any,
) -> None:
    assert issubclass(LocalDevExecutor, OneShotProcessBackend)
    assert issubclass(PodmanExecutor, OneShotProcessBackend)
    assert not issubclass(NativeToolExecutor, OneShotProcessBackend)
    assert not issubclass(ConnectorExecutor, OneShotProcessBackend)
    hooks = RecordingHooks()
    state.execution.bind_hook_dispatcher(hooks)
    for backend_name in ("native", "connector"):
        backend = ServiceBackend(backend_name)
        state.execution.register_backend(backend)
        envelope = _envelope(state, tmp_path / backend_name).model_copy(
            update={"backend": backend_name}
        )
        result = await state.execution.execute(envelope)
        assert result.status is ExecutionState.SUCCEEDED
    assert hooks.calls == []
    local_envelope = _envelope(state, tmp_path / "local-dev").model_copy(
        update={
            "backend": "local_dev",
            "arguments": {"argv": ["true"]},
        }
    )
    local_result = await state.execution.execute(local_envelope)
    assert local_result.status is ExecutionState.SUCCEEDED
    assert [point for point, _ in hooks.calls] == [
        LifecyclePoint.PROCESS_BEFORE_SPAWN,
        LifecyclePoint.PROCESS_AFTER_SPAWN,
        LifecyclePoint.PROCESS_ON_EXIT,
    ]


@pytest.mark.asyncio
async def test_project_process_hook_runner_cannot_recursively_dispatch_itself(
    state: Any,
    tmp_path: Any,
) -> None:
    workspace = state.store.create_workspace("recursive hook", str(tmp_path / "workspace"))
    release = asyncio.Event()
    release.set()
    backend = SentinelBackend([], release)
    state.execution.register_backend(backend)

    class ReentrantBroker:
        def __init__(self) -> None:
            self.calls = 0

        async def invoke_platform_tool(self, _request: Any) -> dict[str, Any]:
            raise AssertionError("workspace Hook must not fabricate run/agent authority")

        async def invoke_workspace_platform_tool(self, request: Any) -> dict[str, Any]:
            self.calls += 1
            envelope = ExecutionEnvelope(
                execution_id=new_id("exec"),
                tool_call_id=request.tool_call_id,
                workspace_id=workspace.id,
                run_id=f"platform_workspace_{workspace.id}",
                agent_instance_id="hook_service",
                tool_name="hook.execute",
                tool_version="1.0.0",
                arguments=request.arguments,
                backend=backend.name,
                sandbox_profile="test-hook-runner",
                workspace_mount=WorkspaceMount(source=workspace.root_path),
                correlation_id=request.correlation_id,
                metadata={"sandbox_adapter": "hook_runner"},
                audit_output_policy="structural_only",
            )
            result = await state.execution.execute_workspace_service(
                envelope,
                actor_id="hook_service",
            )
            return {
                "decision": {"allowed": True},
                "result": result.model_copy(
                    update={"structured_value": {"decision": "continue"}}
                ).model_dump(mode="json"),
            }

    broker = ReentrantBroker()
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=BuiltinHookExecutor(),
        sandbox_executor=IsolatedHookExecutor(BrokeredHookRunner(broker)),
    )
    state.execution.bind_hook_dispatcher(hooks)
    await hooks.register(
        {
            "hook_id": "hook_process_recursion_guard",
            "name": "process-recursion-guard",
            "title": "Process recursion guard",
            "version": "1.0.0",
            "lifecycle_point": "process.before_spawn",
            "kind": "validator",
            "scope": "workspace",
            "status": "enabled",
            "execution": {
                "mode": "sandboxed",
                "handler_ref": "hooks/process_guard.py",
            },
            "failure_policy": "fail_closed",
        },
        workspace_id=workspace.id,
    )

    outcome = await hooks.dispatch(
        LifecyclePoint.PROCESS_BEFORE_SPAWN,
        HookInvocationContext(
            workspace_id=workspace.id,
            actor_type="system",
            actor_id="test",
            correlation_id=new_id("corr"),
            payload={"backend": "podman"},
        ),
    )
    await state.hub.drain_observers()
    await hooks.drain()

    assert outcome.decision == "continue"
    assert broker.calls == 1
    assert backend.calls == 1
    assert len(hooks.repository.list_invocations(workspace_id=workspace.id)) == 1


@pytest.mark.asyncio
async def test_event_after_append_is_exact_once_recursive_safe_and_payload_free(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("event observer", "/tmp/event-observer")
    calls: list[HookInvocationContext] = []

    def record(context: HookInvocationContext) -> HookResult:
        calls.append(context)
        return HookResult()

    executor = BuiltinHookExecutor()
    executor.register("event-observer", record)
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=executor,
    )
    await hooks.register(
        {
            "hook_id": "hook_event_observer",
            "name": "event-observer",
            "title": "Event observer",
            "version": "1.0.0",
            "lifecycle_point": "event.after_append",
            "kind": "observer",
            "scope": "system",
            "status": "enabled",
            "execution": {
                "mode": "builtin",
                "handler_ref": "event-observer",
                "synchronous": True,
            },
            "failure_policy": "fail_open",
        }
    )
    await state.hub.drain_observers()
    calls.clear()
    event = await state.journal.append(
        EventAppend(
            event_kind="workspace.updated",
            workspace_id=workspace.id,
            aggregate=AggregateRef(type="workspace", id=workspace.id),
            actor=Actor(type="operator", id="user_local"),
            payload={"secret": "EVENT_PAYLOAD_SECRET_SENTINEL"},
            correlation_id=new_id("corr"),
        )
    )
    await state.hub.drain_observers()
    await state.hub.publish(event)
    await state.hub.drain_observers()
    await hooks.observe_event_after_append(event)

    assert len(calls) == 1
    assert calls[0].payload["event_id"] == event.event_id
    assert "EVENT_PAYLOAD_SECRET_SENTINEL" not in str(calls[0].payload)
    invocation_events = [
        item
        for item in state.store.read_events_from()
        if item.causation_id == event.event_id and item.event_kind == "hook.invocation_requested"
    ]
    assert len(invocation_events) == 1


@pytest.mark.asyncio
async def test_pending_event_observer_claim_recovers_without_repeating_hook_action(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("event recovery", "/tmp/event-recovery")
    calls: list[str] = []
    executor = BuiltinHookExecutor()
    executor.register(
        "event-recovery",
        lambda context: calls.append(context.causation_id or "") or HookResult(),
    )
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=executor,
    )
    await hooks.register(
        {
            "hook_id": "hook_event_recovery",
            "name": "event-recovery",
            "title": "Event recovery",
            "version": "1.0.0",
            "lifecycle_point": "event.after_append",
            "kind": "observer",
            "scope": "system",
            "status": "enabled",
            "execution": {"mode": "builtin", "handler_ref": "event-recovery"},
            "failure_policy": "fail_open",
        }
    )
    await state.hub.drain_observers()
    calls.clear()
    event = state.store.append_event(
        EventAppend(
            event_kind="workspace.updated",
            workspace_id=workspace.id,
            aggregate=AggregateRef(type="workspace", id=workspace.id),
            actor=Actor(type="operator", id="user_local"),
            payload={"changed": True},
            correlation_id=new_id("corr"),
        )
    )
    complete = state.store.complete_idempotent_command

    def crash_before_completion(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated observer crash")

    monkeypatch.setattr(
        state.store,
        "complete_idempotent_command",
        crash_before_completion,
    )
    await state.hub.publish(event)
    await state.hub.drain_observers()

    assert calls == [event.event_id]
    assert state.store.list_pending_idempotent_commands("hook.event_after_append:")

    monkeypatch.setattr(state.store, "complete_idempotent_command", complete)
    restart_hub = EventHub()
    restart_journal = EventJournal(state.store, state.vocabulary, restart_hub)
    restarted = HookService(
        state.store,
        restart_journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=executor,
    )

    assert await restarted.recover_event_observers() == 1
    assert calls == [event.event_id]
    stored = state.store.get_idempotent_response(
        f"hook.event_after_append:{workspace.id}",
        event.event_id,
    )
    assert stored is not None
    assert stored["_command_state"] == "completed"
    matching = [
        invocation
        for invocation in restarted.repository.list_invocations(workspace_id=workspace.id)
        if invocation.input.get("causation_id") == event.event_id
    ]
    assert len(matching) == 1


@pytest.mark.asyncio
async def test_event_observer_infrastructure_failure_keeps_claim_pending_for_recovery(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("event failure", "/tmp/event-failure")
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=BuiltinHookExecutor(),
    )
    event = state.store.append_event(
        EventAppend(
            event_kind="workspace.updated",
            workspace_id=workspace.id,
            aggregate=AggregateRef(type="workspace", id=workspace.id),
            actor=Actor(type="operator", id="user_local"),
            payload={"changed": True},
            correlation_id=new_id("corr"),
        )
    )

    async def fail_dispatch(*_args: Any, **_kwargs: Any) -> HookDispatchResult:
        raise RuntimeError("simulated dispatcher infrastructure failure")

    monkeypatch.setattr(hooks, "_dispatch_governed", fail_dispatch)
    await state.hub.publish(event)
    await state.hub.drain_observers()

    pending = state.store.list_pending_idempotent_commands("hook.event_after_append:")
    assert [item["key"] for item in pending] == [event.event_id]
    assert state.hub.observer_health()["failures"] == 1

    restart_hub = EventHub()
    restart_journal = EventJournal(state.store, state.vocabulary, restart_hub)
    restarted = HookService(
        state.store,
        restart_journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=BuiltinHookExecutor(),
    )

    assert await restarted.recover_event_observers() == 1
    stored = state.store.get_idempotent_response(
        f"hook.event_after_append:{workspace.id}",
        event.event_id,
    )
    assert stored is not None
    assert stored["_command_state"] == "completed"


@pytest.mark.asyncio
async def test_canonical_approval_event_is_the_single_global_requested_producer(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("approval observer", "/tmp/approval-observer")
    calls: list[HookInvocationContext] = []
    executor = BuiltinHookExecutor()
    executor.register(
        "approval-observer",
        lambda context: calls.append(context) or HookResult(),
    )
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=executor,
    )
    await hooks.register(
        {
            "hook_id": "hook_approval_observer",
            "name": "approval-observer",
            "title": "Approval observer",
            "version": "1.0.0",
            "lifecycle_point": "approval.requested",
            "kind": "observer",
            "scope": "system",
            "status": "enabled",
            "execution": {
                "mode": "builtin",
                "handler_ref": "approval-observer",
                "synchronous": True,
            },
            "failure_policy": "fail_open",
        }
    )
    await state.hub.drain_observers()
    calls.clear()
    event = await state.journal.append(
        EventAppend(
            event_kind="approval.requested",
            workspace_id=workspace.id,
            aggregate=AggregateRef(type="approval", id="approval_exact_once"),
            actor=Actor(type="system", id="test_producer"),
            payload={
                "continuation_kind": "tool",
                "arguments": {"secret": "APPROVAL_DETAILS_SECRET_SENTINEL"},
            },
            correlation_id=new_id("corr"),
        )
    )
    await state.hub.drain_observers()
    await state.hub.publish(event)
    await state.hub.drain_observers()

    assert len(calls) == 1
    assert calls[0].payload == {
        "approval_id": "approval_exact_once",
        "event_id": event.event_id,
        "producer_type": "system",
        "producer_id": "test_producer",
        "continuation_kind": "tool",
        "has_run_authority": False,
        "has_agent_authority": False,
    }
    assert "APPROVAL_DETAILS_SECRET_SENTINEL" not in str(calls[0].payload)


@pytest.mark.asyncio
async def test_team_after_compose_comes_from_the_committed_team_creation_event(
    state: Any,
) -> None:
    run, root_agent_id = await make_run_and_agent(state, "team-compose")
    calls: list[HookInvocationContext] = []
    executor = BuiltinHookExecutor()
    executor.register(
        "team-observer",
        lambda context: calls.append(context) or HookResult(),
    )
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=executor,
    )
    await hooks.register(
        {
            "hook_id": "hook_team_observer",
            "name": "team-observer",
            "title": "Team observer",
            "version": "1.0.0",
            "lifecycle_point": "team.after_compose",
            "kind": "observer",
            "scope": "system",
            "status": "enabled",
            "execution": {
                "mode": "builtin",
                "handler_ref": "team-observer",
                "synchronous": True,
            },
            "failure_policy": "fail_open",
        }
    )
    await state.hub.drain_observers()
    calls.clear()
    team = state.store.create_team_instance(
        run.id,
        "parallel",
        root_agent_id,
        [root_agent_id],
        {"secret": "TEAM_DEFINITION_SECRET_SENTINEL"},
    )
    event = await state.journal.append(
        EventAppend(
            event_kind="team.instance_created",
            workspace_id=run.workspace_id,
            run_id=run.id,
            agent_instance_id=root_agent_id,
            aggregate=AggregateRef(type="team_instance", id=team.id),
            actor=Actor(type="agent", id=root_agent_id),
            payload={"secret": "TEAM_EVENT_SECRET_SENTINEL"},
            correlation_id=new_id("corr"),
        )
    )
    await state.hub.drain_observers()
    await state.hub.publish(event)
    await state.hub.drain_observers()

    assert len(calls) == 1
    assert calls[0].payload == {
        "team_instance_id": team.id,
        "topology": "parallel",
        "member_count": 1,
        "has_definition": True,
        "event_id": event.event_id,
    }
    assert "SECRET_SENTINEL" not in str(calls[0].payload)


@pytest.mark.asyncio
async def test_governed_memory_facade_gates_writes_and_observes_retrieval(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("memory hooks", "/tmp/memory-hooks")
    authority = HookInvocationContext(
        workspace_id=workspace.id,
        actor_type="operator",
        actor_id="user_local",
        correlation_id=new_id("corr"),
    )
    hooks = RecordingHooks()
    state.memory.bind_hook_dispatcher(hooks)
    item = await state.memory.create_candidate_governed(
        workspace.id,
        "project",
        "semantic",
        "MEMORY_CONTENT_SECRET_SENTINEL",
        [],
        authority=authority,
    )
    found = await state.memory.search_governed(
        workspace.id,
        "MEMORY_CONTENT_SECRET_SENTINEL",
        authority=authority,
    )

    assert item in found
    assert [point for point, _ in hooks.calls] == [
        LifecyclePoint.MEMORY_BEFORE_WRITE,
        LifecyclePoint.MEMORY_AFTER_WRITE,
        LifecyclePoint.MEMORY_AFTER_RETRIEVE,
    ]
    assert "MEMORY_CONTENT_SECRET_SENTINEL" not in str(
        [context.payload for _, context in hooks.calls]
    )

    denied = RecordingHooks(
        {
            LifecyclePoint.MEMORY_BEFORE_WRITE: HookDispatchResult(
                lifecycle_point=LifecyclePoint.MEMORY_BEFORE_WRITE,
                decision="deny",
            )
        }
    )
    state.memory.bind_hook_dispatcher(denied)
    with pytest.raises(HookLifecycleBlocked):
        await state.memory.update_governed(
            str(item["id"]),
            content="must not land",
            namespace="project",
            kind="semantic",
            state="accepted",
            authority=authority,
        )
    assert state.store.get_memory_item(str(item["id"]))["content"] != "must not land"


@pytest.mark.asyncio
async def test_governed_artifact_promotion_enforces_patch_and_isolates_after_failure(
    state: Any,
    tmp_path: Any,
) -> None:
    workspace = state.store.create_workspace("artifact hooks", str(tmp_path / "shared"))
    source_root = tmp_path / "agent"
    target_root = tmp_path / "shared"
    source_root.mkdir()
    target_root.mkdir()
    (source_root / "report.txt").write_text("artifact", encoding="utf-8")
    authority = HookInvocationContext(
        workspace_id=workspace.id,
        actor_type="operator",
        actor_id="user_local",
        correlation_id=new_id("corr"),
    )
    patched = RecordingHooks(
        {
            LifecyclePoint.ARTIFACT_BEFORE_PROMOTE: HookDispatchResult(
                lifecycle_point=LifecyclePoint.ARTIFACT_BEFORE_PROMOTE,
                decision="continue",
                patch=[{"op": "replace", "path": "/overwrite", "value": True}],
            )
        }
    )
    state.workspace.bind_hook_dispatcher(patched)
    with pytest.raises(HookLifecycleBlocked) as caught:
        await state.workspace.promote_file_governed(
            source_root,
            "report.txt",
            target_root,
            "published.txt",
            overwrite=False,
            workspace_id=workspace.id,
            authority=authority,
        )
    assert caught.value.code == "hook_patch_unapplied"
    assert not (target_root / "published.txt").exists()

    observer_failure = RecordingHooks(fail_at={LifecyclePoint.ARTIFACT_AFTER_PROMOTE})
    state.workspace.bind_hook_dispatcher(observer_failure)
    result = await state.workspace.promote_file_governed(
        source_root,
        "report.txt",
        target_root,
        "published.txt",
        overwrite=False,
        workspace_id=workspace.id,
        authority=authority,
    )
    assert result["sha256"]
    assert (target_root / "published.txt").read_text(encoding="utf-8") == "artifact"


@pytest.mark.asyncio
async def test_command_lifecycle_is_structural_and_idempotent_exact_once(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("command hooks", "/tmp/command-hooks")
    hooks = RecordingHooks(fail_at={LifecyclePoint.COMMAND_AFTER_ACCEPT})
    state.skill_platform.command_hooks = CommandHookLifecycle(hooks)
    request = SkillResolveRequest(
        workspace_id=workspace.id,
        command_text="/review COMMAND_ARGUMENT_SECRET_SENTINEL",
    )
    calls = 0

    async def operation(current: SkillResolveRequest) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"accepted": True, "correlation_id": current.correlation_id}

    first = await _execute_command(
        state.skill_platform,
        f"skill.resolve:{workspace.id}",
        "command-exact-once",
        request,
        operation,
    )
    second = await _execute_command(
        state.skill_platform,
        f"skill.resolve:{workspace.id}",
        "command-exact-once",
        request,
        operation,
    )

    assert first == second
    assert calls == 1
    assert [point for point, _ in hooks.calls] == [
        LifecyclePoint.COMMAND_BEFORE_VALIDATE,
        LifecyclePoint.COMMAND_AFTER_ACCEPT,
    ]
    assert "COMMAND_ARGUMENT_SECRET_SENTINEL" not in str(
        [context.payload for _, context in hooks.calls]
    )


@pytest.mark.asyncio
async def test_command_before_gate_enforces_approval_without_exposing_envelope_payload() -> None:
    outcome = HookDispatchResult(
        lifecycle_point=LifecyclePoint.COMMAND_BEFORE_VALIDATE,
        decision="approval_required",
        approval_id="approval_structural",
    )
    hooks = RecordingHooks({LifecyclePoint.COMMAND_BEFORE_VALIDATE: outcome})
    lifecycle = CommandHookLifecycle(hooks)
    envelope = CommandEnvelope(
        command_id="cmd_structural",
        command_type="skill.resolve",
        workspace_id="ws_structural",
        actor=CommandActor(type="operator", id="user_local"),
        idempotency_key="IDEMPOTENCY_SECRET_SENTINEL",
        correlation_id="corr_structural",
        payload={"secret": "COMMAND_PAYLOAD_SECRET_SENTINEL"},
        submitted_at=iso_now(),
    )

    with pytest.raises(HookLifecycleBlocked) as caught:
        await lifecycle.before_validate(envelope)

    assert caught.value.code == "hook_approval_required"
    assert caught.value.extra is not None
    assert caught.value.extra["approval_id"] == "approval_structural"
    assert "SECRET_SENTINEL" not in str(hooks.calls[0][1].payload)


@pytest.mark.asyncio
async def test_hook_api_commands_dispatch_exact_once_after_outer_claim(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("Hook API commands", "/tmp/hook-api-commands")
    command_calls: list[str] = []
    target_calls: list[str] = []
    builtin = BuiltinHookExecutor()
    builtin.register(
        "command-before",
        lambda context: command_calls.append(str(context.payload["phase"])) or HookResult(),
    )
    builtin.register(
        "command-after",
        lambda context: command_calls.append(str(context.payload["phase"])) or HookResult(),
    )
    builtin.register(
        "simulated-target",
        lambda _context: target_calls.append("simulate") or HookResult(),
    )

    class Runner:
        async def invoke(self, _request: dict[str, Any]) -> dict[str, Any]:
            target_calls.append("test")
            return {"decision": "continue"}

    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=builtin,
        sandbox_executor=IsolatedHookExecutor(Runner()),
    )
    for hook_id, lifecycle, handler in (
        ("hook_api_command_before", "command.before_validate", "command-before"),
        ("hook_api_command_after", "command.after_accept", "command-after"),
    ):
        await hooks.register(
            {
                "hook_id": hook_id,
                "name": hook_id.removeprefix("hook_").replace("_", "-"),
                "title": hook_id,
                "version": "1.0.0",
                "lifecycle_point": lifecycle,
                "kind": "observer",
                "scope": "system",
                "status": "enabled",
                "execution": {"mode": "builtin", "handler_ref": handler},
                # command.after_accept is observer-only: fail_closed is refused there.
                "failure_policy": (
                    "fail_closed" if lifecycle == "command.before_validate" else "fail_open"
                ),
            }
        )
    state.hooks = hooks
    target = HookManifest.model_validate(
        {
            "hook_id": "hook_api_workspace_target",
            "name": "api-workspace-target",
            "title": "API workspace target",
            "version": "1.0.0",
            "lifecycle_point": "workspace.after_open",
            "kind": "observer",
            "scope": "workspace",
            "status": "enabled",
            "execution": {"mode": "sandboxed", "handler_ref": "hooks/check.py"},
            "failure_policy": "fail_open",
        }
    )

    created = await create_hook(target, "hook-create-exact", workspace.id, state)
    assert await create_hook(target, "hook-create-exact", workspace.id, state) == created

    version = target.model_copy(update={"version": "1.1.0"})
    versioned = await create_hook_version(
        target.hook_id,
        version,
        "hook-version-exact",
        1,
        state,
    )
    assert (
        await create_hook_version(
            target.hook_id,
            version,
            "hook-version-exact",
            1,
            state,
        )
        == versioned
    )

    status_request = HookStateChangeRequest(expected_revision=2)
    disabled = await disable_hook(
        target.hook_id,
        status_request,
        "hook-disable-exact",
        state,
    )
    assert (
        await disable_hook(
            target.hook_id,
            status_request,
            "hook-disable-exact",
            state,
        )
        == disabled
    )

    test_context = HookInvocationContext(
        workspace_id=workspace.id,
        actor_type="operator",
        actor_id="user_local",
        correlation_id=new_id("corr"),
        payload={"secret_id": "HOOK_API_COMMAND_SECRET_SENTINEL"},
    )
    tested = await invoke_hook_test(
        target.hook_id,
        test_context,
        "hook-test-exact",
        state,
    )
    assert (
        await invoke_hook_test(
            target.hook_id,
            test_context,
            "hook-test-exact",
            state,
        )
        == tested
    )

    simulation = HookSimulationRequest(
        manifest=HookManifest.model_validate(
            {
                "hook_id": "hook_api_simulated_target",
                "name": "api-simulated-target",
                "title": "API simulated target",
                "version": "1.0.0",
                "lifecycle_point": "model.before_call",
                "kind": "validator",
                "scope": "system",
                "status": "enabled",
                "execution": {"mode": "builtin", "handler_ref": "simulated-target"},
                "failure_policy": "fail_closed",
            }
        ),
        context=test_context,
    )
    simulated = await simulate_hook(simulation, "hook-simulate-exact", state)
    assert await simulate_hook(simulation, "hook-simulate-exact", state) == simulated
    await hooks.drain()
    await state.hub.drain_observers()

    assert command_calls.count("before_validate") == 5
    assert command_calls.count("after_accept") == 5
    assert target_calls == ["test", "simulate"]
    assert hooks.repository.get(target.hook_id).revision == 3


@pytest.mark.asyncio
async def test_global_hook_http_mutation_is_typed_unavailable_before_claim(
    state: Any,
) -> None:
    body = HookManifest.model_validate(
        {
            "hook_id": "hook_global_command_unavailable",
            "name": "global-command-unavailable",
            "title": "Global command unavailable",
            "version": "1.0.0",
            "lifecycle_point": "model.before_call",
            "kind": "validator",
            "scope": "system",
            "status": "enabled",
            "execution": {"mode": "builtin", "handler_ref": "never-runs"},
            "failure_policy": "fail_closed",
        }
    )

    with pytest.raises(CommandAuthorityUnavailable) as caught:
        await create_hook(body, "global-hook-command", None, state)

    assert caught.value.code == "command_hook_authority_unavailable"
    assert caught.value.status_code == 503
    assert (
        state.store.get_idempotent_response(
            "hook.create:global",
            "global-hook-command",
        )
        is None
    )
    with pytest.raises(NotFound):
        state.hooks.repository.get(body.hook_id)


@pytest.mark.asyncio
async def test_git_command_hooks_are_exact_once_across_service_idempotent_readback(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("git command", "/tmp/git-command")
    calls: list[HookInvocationContext] = []
    executor = BuiltinHookExecutor()
    executor.register("command-before", lambda ctx: calls.append(ctx) or HookResult())
    executor.register("command-after", lambda ctx: calls.append(ctx) or HookResult())
    compiler = HookCompiler()
    hooks = HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=executor,
    )
    for hook_id, lifecycle, handler in (
        ("hook_git_command_before", "command.before_validate", "command-before"),
        ("hook_git_command_after", "command.after_accept", "command-after"),
    ):
        await hooks.register(
            {
                "hook_id": hook_id,
                "name": hook_id.removeprefix("hook_").replace("_", "-"),
                "title": hook_id,
                "version": "1.0.0",
                "lifecycle_point": lifecycle,
                "kind": "observer",
                "scope": "system",
                "status": "enabled",
                "execution": {
                    "mode": "builtin",
                    "handler_ref": handler,
                    "synchronous": True,
                },
                # command.after_accept is observer-only: fail_closed is refused there.
                "failure_policy": (
                    "fail_closed" if lifecycle == "command.before_validate" else "fail_open"
                ),
            }
        )
    state.hooks = hooks
    request = GitRepositoryCreateRequest(
        mode="initialize",
        trust_confirmed=True,
        create_initial_commit=True,
        idempotency_key="GIT_IDEMPOTENCY_SECRET_SENTINEL",
    )
    operation_calls = 0
    readback_calls = 0

    async def operation() -> dict[str, str]:
        nonlocal operation_calls
        operation_calls += 1
        return {"repository_id": "repo_exact_once"}

    async def readback() -> dict[str, str]:
        nonlocal readback_calls
        readback_calls += 1
        return {"repository_id": "repo_exact_once"}

    first = await _run_git_command(
        state,
        "git.register_repository",
        workspace.id,
        request,
        operation,
        replay_operation=readback,
    )
    second = await _run_git_command(
        state,
        "git.register_repository",
        workspace.id,
        request,
        operation,
        replay_operation=readback,
    )
    await hooks.drain()
    await state.hub.drain_observers()

    assert first == second == {"repository_id": "repo_exact_once"}
    assert operation_calls == 1
    assert readback_calls == 1
    assert len(calls) == 2
    assert [context.payload["phase"] for context in calls] == [
        "before_validate",
        "after_accept",
    ]
    assert "GIT_IDEMPOTENCY_SECRET_SENTINEL" not in str([context.payload for context in calls])
