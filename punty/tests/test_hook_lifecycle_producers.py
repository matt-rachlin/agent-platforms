from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, cast

import pytest

from punty.agents.builtins import builtins
from punty.domain import (
    AgentState,
    ApprovalDecision,
    ApprovalIntent,
    ApprovalResource,
    approval_request_sha256,
)
from punty.errors import PolicyDenied
from punty.hooks import BuiltinHookExecutor, HookResult, LangChainHookAdapter
from punty.hooks.enforcement import is_observer_lifecycle
from punty.hooks.models import ExecutionMode, HookInvocationContext, LifecyclePoint
from punty.ids import new_id
from punty.models.base import ChatMessage, ModelRequest, ModelResponse
from punty.policy.models import GrantSet
from punty.runtime.context import ModelClient
from punty.runtime.demo import DemoRuntime, demo_approval_continuation_id
from punty.tools.models import ToolRequest


def _manifest(
    hook_id: str,
    lifecycle: LifecyclePoint,
    handler_ref: str,
    *,
    kind: str = "validator",
    mutation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "hook_id": hook_id,
        "name": hook_id.removeprefix("hook_").replace("_", "-"),
        "title": hook_id,
        "version": "1.0.0",
        "lifecycle_point": lifecycle.value,
        "kind": kind,
        "scope": "system",
        "status": "enabled",
        "priority": 100,
        "before": [],
        "after": [],
        "conditions": {},
        "execution": {
            "mode": "builtin",
            "handler_ref": handler_ref,
            "synchronous": True,
            "timeout_ms": 2_000,
        },
        # An observer-only point cannot fail closed, so declaring it there is refused at
        # definition time; gates keep the strict policy this suite exercises.
        "failure_policy": "fail_open" if is_observer_lifecycle(lifecycle) else "fail_closed",
        "retry_policy": {"max_attempts": 1, "backoff_ms": 0},
        "required_capabilities": [],
        "secret_refs": [],
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "mutation_policy": mutation or {"allowed": False, "paths": []},
        "provenance": {"source": "lifecycle-producer-test"},
    }


async def _install(
    state: Any,
    lifecycle: LifecyclePoint,
    suffix: str,
    handler: Callable[[HookInvocationContext], HookResult],
    *,
    kind: str = "validator",
    mutation: dict[str, Any] | None = None,
) -> None:
    executor = cast(
        BuiltinHookExecutor,
        state.hooks.executors[ExecutionMode.BUILTIN],
    )
    handler_ref = f"tests.lifecycle.{suffix}"
    executor.register(handler_ref, handler)
    await state.hooks.register(
        _manifest(
            f"hook_lifecycle_{suffix}",
            lifecycle,
            handler_ref,
            kind=kind,
            mutation=mutation,
        )
    )


async def _run_and_agent(state: Any, name: str) -> tuple[Any, Any, GrantSet]:
    workspace = state.store.create_workspace(
        name,
        str(state.settings.workspace_root / name),
    )
    run = state.store.create_run(
        workspace.id,
        name,
        "root-architect",
        "logical/general",
        2.0,
    )
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id=new_id("corr"),
    )
    return run, compiled, ceiling


async def _drain_hooks(state: Any) -> None:
    await state.hooks.drain()
    await state.hub.drain_observers()
    await state.hooks.drain()


def _tool_request(run: Any, agent_id: str, suffix: str) -> ToolRequest:
    return ToolRequest(
        tool_call_id=f"toolcall_{suffix}",
        workspace_id=run.workspace_id,
        run_id=run.id,
        agent_instance_id=agent_id,
        tool_name="task.list",
        arguments={},
        correlation_id=f"corr_{suffix}",
    )


@pytest.mark.asyncio
async def test_tool_broker_produces_ordered_success_and_error_lifecycle(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, compiled, _ = await _run_and_agent(state, "tool-hook-order")
    state.tool_broker.hooks = state.hooks
    calls: list[str] = []
    error_contexts: list[dict[str, Any]] = []

    def record(label: str) -> Callable[[HookInvocationContext], HookResult]:
        def handler(context: HookInvocationContext) -> HookResult:
            calls.append(label)
            if label == "on_error":
                error_contexts.append(context.payload)
            return HookResult(decision="continue")

        return handler

    for lifecycle, label in (
        (LifecyclePoint.TOOL_BEFORE_AUTHORIZE, "before_authorize"),
        (LifecyclePoint.TOOL_BEFORE_EXECUTE, "before_execute"),
        (LifecyclePoint.TOOL_AFTER_EXECUTE, "after_execute"),
        (LifecyclePoint.TOOL_ON_ERROR, "on_error"),
    ):
        await _install(
            state,
            lifecycle,
            f"tool_{label}",
            record(label),
        )

    outcome = await state.tool_broker.invoke(
        _tool_request(run, compiled.instance.id, "success"),
        compiled.grants,
    )
    await _drain_hooks(state)
    assert outcome["result"]["status"] == "succeeded"
    public_envelope = outcome["envelope"]
    assert public_envelope["execution_id"]
    assert public_envelope["arguments_sha256"]
    assert "arguments" not in public_envelope
    assert "metadata" not in public_envelope
    assert "secret_refs" not in public_envelope
    assert "workspace_mount" not in public_envelope
    assert state.store.get_workspace(run.workspace_id).root_path not in json.dumps(public_envelope)
    assert calls == ["before_authorize", "before_execute", "after_execute"]

    sentinel = "TOOL_HOOK_SECRET_SENTINEL_91b66d"

    async def fail_execution(_envelope: Any) -> Any:
        raise RuntimeError(sentinel)

    monkeypatch.setattr(state.execution, "execute", fail_execution)
    with pytest.raises(RuntimeError, match=sentinel):
        await state.tool_broker.invoke(
            _tool_request(run, compiled.instance.id, "failure"),
            compiled.grants,
        )
    await _drain_hooks(state)
    assert calls[-3:] == ["before_authorize", "before_execute", "on_error"]
    assert error_contexts[-1]["error"] == {
        "type": "RuntimeError",
        "code": "tool_execution_exception",
    }
    durable = state.hooks.repository.list_invocations(
        workspace_id=run.workspace_id,
    )
    events = state.journal.list(run.id, limit=10_000)
    assert sentinel not in json.dumps(
        {
            "contexts": error_contexts,
            "invocations": [item.model_dump(mode="json") for item in durable],
            "events": [item.model_dump(mode="json") for item in events],
        },
        default=str,
    )


@pytest.mark.asyncio
async def test_tool_before_execute_denial_prevents_execution(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, compiled, _ = await _run_and_agent(state, "tool-hook-deny")
    state.tool_broker.hooks = state.hooks
    executed = False

    await _install(
        state,
        LifecyclePoint.TOOL_BEFORE_EXECUTE,
        "tool_deny",
        lambda _context: HookResult(decision="deny", reason="blocked by tool Hook"),
    )

    async def execute(_envelope: Any) -> Any:
        nonlocal executed
        executed = True
        raise AssertionError("execution must not be reached")

    monkeypatch.setattr(state.execution, "execute", execute)
    with pytest.raises(PolicyDenied) as caught:
        await state.tool_broker.invoke(
            _tool_request(run, compiled.instance.id, "denied"),
            compiled.grants,
        )
    assert caught.value.code == "hook_denied"
    assert executed is False


@pytest.mark.asyncio
async def test_agent_factory_produces_before_and_after_lifecycle(state: Any) -> None:
    workspace = state.store.create_workspace(
        "agent-hook-order",
        str(state.settings.workspace_root / "agent-hook-order"),
    )
    run = state.store.create_run(
        workspace.id,
        "agent-hook-order",
        "root-architect",
        "logical/general",
        2.0,
    )
    calls: list[str] = []
    await _install(
        state,
        LifecyclePoint.AGENT_BEFORE_INSTANTIATE,
        "agent_before",
        lambda _context: calls.append("before") or HookResult(),
    )
    await _install(
        state,
        LifecyclePoint.AGENT_AFTER_INSTANTIATE,
        "agent_after",
        lambda _context: calls.append("after") or HookResult(),
    )
    state.agent_factory.hooks = state.hooks
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )

    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_agent_hooks",
    )
    await _drain_hooks(state)

    assert calls == ["before", "after"]
    assert any(
        event.event_kind == "agent.instance_created"
        and event.agent_instance_id == compiled.instance.id
        for event in state.journal.list(run.id)
    )


@pytest.mark.asyncio
async def test_agent_after_hook_denial_cannot_falsify_completed_instantiation(
    state: Any,
) -> None:
    workspace = state.store.create_workspace(
        "agent-hook-deny",
        str(state.settings.workspace_root / "agent-hook-deny"),
    )
    run = state.store.create_run(
        workspace.id,
        "agent-hook-deny",
        "root-architect",
        "logical/general",
        2.0,
    )
    await _install(
        state,
        LifecyclePoint.AGENT_AFTER_INSTANTIATE,
        "agent_after_deny",
        lambda _context: HookResult(decision="deny", reason="agent rejected after provision"),
    )
    state.agent_factory.hooks = state.hooks
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )

    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_agent_hook_deny",
    )
    await _drain_hooks(state)

    instance = state.store.get_agent_instance(compiled.instance.id)
    assert instance.state is AgentState.CREATED
    assert any(
        event.event_kind == "agent.instance_created" and event.agent_instance_id == instance.id
        for event in state.journal.list(run.id)
    )


@pytest.mark.asyncio
async def test_context_hooks_wrap_build_and_after_denial_prevents_persistence(
    state: Any,
) -> None:
    run, compiled, _ = await _run_and_agent(state, "context-hooks")
    state.context.hooks = state.hooks
    calls: list[str] = []
    await _install(
        state,
        LifecyclePoint.CONTEXT_BEFORE_BUILD,
        "context_before",
        lambda context: calls.append(f"before:{context.payload['user_message']}") or HookResult(),
    )
    await _install(
        state,
        LifecyclePoint.CONTEXT_AFTER_BUILD,
        "context_after",
        lambda context: (
            calls.append(f"after:{context.payload['total_estimated_tokens']}") or HookResult()
        ),
    )

    manifest = await state.context.build(
        run_id=run.id,
        agent_instance_id=compiled.instance.id,
        model_profile="logical/general",
        instructions="governed instructions",
        user_message="operator message",
        correlation_id="corr_context_hooks",
    )
    await _drain_hooks(state)
    assert calls[0] == "before:operator message"
    assert calls[1] == f"after:{manifest.total_estimated_tokens}"
    persisted_before = len(state.store.list_context_manifests(run.id))

    await _install(
        state,
        LifecyclePoint.CONTEXT_AFTER_BUILD,
        "context_after_deny",
        lambda _context: HookResult(decision="deny", reason="context rejected"),
    )
    second = await state.context.build(
        run_id=run.id,
        agent_instance_id=compiled.instance.id,
        model_profile="logical/general",
        instructions="governed instructions",
        user_message="second message",
        correlation_id="corr_context_hook_deny",
    )
    await _drain_hooks(state)
    assert second.context_id
    assert len(state.store.list_context_manifests(run.id)) == persisted_before + 1


@pytest.mark.asyncio
async def test_control_service_produces_single_approval_and_cancel_lifecycle(
    state: Any,
) -> None:
    workspace = state.store.create_workspace(
        "control-hooks",
        str(state.settings.workspace_root / "control-hooks"),
    )
    run = state.store.create_run(
        workspace.id,
        "control-hooks",
        "root-architect",
        "logical/general",
        2.0,
    )
    calls: list[str] = []
    await _install(
        state,
        LifecyclePoint.APPROVAL_DECIDED,
        "approval_decided",
        lambda context: calls.append(f"approval:{context.payload['state']}") or HookResult(),
    )
    await _install(
        state,
        LifecyclePoint.RUN_ON_CANCEL,
        "run_cancel",
        lambda context: calls.append(f"cancel:{context.payload['state']}") or HookResult(),
    )
    approval = state.store.create_approval(
        workspace.id,
        run.id,
        "test",
        "Approve test",
        "test summary",
        {},
        continuation_kind="test",
    )

    await state.control.decide_approval(
        approval.id,
        ApprovalDecision(decision="approve"),
    )
    await _drain_hooks(state)
    decided = [
        event for event in state.journal.list(run.id) if event.event_kind == "approval.decided"
    ]
    assert len(decided) == 1
    assert calls == ["approval:approved"]

    await state.control.cancel_run(run.id)
    await _drain_hooks(state)
    assert calls[-1] == "cancel:created"


@pytest.mark.asyncio
async def test_model_client_uses_langchain_adapter_for_success_and_error(
    state: Any,
) -> None:
    run, compiled, _ = await _run_and_agent(state, "model-hooks")
    calls: list[str] = []
    error_contexts: list[dict[str, Any]] = []

    def record(label: str) -> Callable[[HookInvocationContext], HookResult]:
        def handler(context: HookInvocationContext) -> HookResult:
            calls.append(label)
            if label == "error":
                error_contexts.append(context.payload)
            return HookResult()

        return handler

    for lifecycle, label in (
        (LifecyclePoint.MODEL_BEFORE_CALL, "before"),
        (LifecyclePoint.MODEL_AFTER_CALL, "after"),
        (LifecyclePoint.MODEL_ON_ERROR, "error"),
    ):
        await _install(
            state,
            lifecycle,
            f"model_{label}",
            record(label),
        )

    sentinel = "MODEL_HOOK_SECRET_SENTINEL_bac17a"

    class Gateway:
        failing = False

        async def invoke(self, request: ModelRequest, _correlation_id: str) -> ModelResponse:
            if self.failing:
                raise RuntimeError(sentinel)
            return ModelResponse(
                request_id=request.request_id,
                provider="fake",
                model="demo-reasoning",
                content="ok",
            )

    gateway = Gateway()
    client = ModelClient(
        cast(Any, gateway),
        "corr_model_hooks",
        LangChainHookAdapter(state.hooks),
    )
    request = ModelRequest(
        request_id="modelreq_hooks",
        workspace_id=run.workspace_id,
        run_id=run.id,
        agent_instance_id=compiled.instance.id,
        profile="logical/general",
        messages=[ChatMessage(role="user", content="hello")],
    )

    assert (await client.invoke(request)).content == "ok"
    await _drain_hooks(state)
    assert calls == ["before", "after"]
    gateway.failing = True
    with pytest.raises(RuntimeError, match=sentinel):
        await client.invoke(request.model_copy(update={"request_id": "modelreq_error"}))
    await _drain_hooks(state)
    assert calls[-2:] == ["before", "error"]
    assert error_contexts[-1]["error"] == {
        "type": "RuntimeError",
        "code": "framework_callback_exception",
    }
    durable = state.hooks.repository.list_invocations(
        workspace_id=run.workspace_id,
    )
    events = state.journal.list(run.id, limit=10_000)
    assert sentinel not in json.dumps(
        {
            "contexts": error_contexts,
            "invocations": [item.model_dump(mode="json") for item in durable],
            "events": [item.model_dump(mode="json") for item in events],
        },
        default=str,
    )


@pytest.mark.asyncio
async def test_demo_runtime_wraps_root_turn_with_agent_callbacks_once(state: Any) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _compiled, _ = await _run_and_agent(state, "agent-turn-hooks")
    calls: list[tuple[str, str | None]] = []
    await _install(
        state,
        LifecyclePoint.AGENT_BEFORE_TURN,
        "turn_before",
        lambda context: calls.append(("before", context.payload["status"])) or HookResult(),
    )
    await _install(
        state,
        LifecyclePoint.AGENT_AFTER_TURN,
        "turn_after",
        lambda context: calls.append(("after", context.payload["status"])) or HookResult(),
    )
    state.agent_factory.hooks = state.hooks
    state.runtime.hook_adapter = LangChainHookAdapter(state.hooks)

    await state.runtime.process_message(run.id, "hello", "discuss")
    await _drain_hooks(state)

    assert calls == [("before", None), ("after", "discussed")]


@pytest.mark.parametrize("decision", ["deny", "approval_required"])
@pytest.mark.asyncio
async def test_agent_before_turn_non_continue_prevents_model_call(
    state: Any,
    decision: str,
) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _compiled, _ = await _run_and_agent(state, f"agent-turn-{decision}")
    await _install(
        state,
        LifecyclePoint.AGENT_BEFORE_TURN,
        f"turn_before_{decision}",
        lambda _context: HookResult(
            decision=cast(Any, decision),
            reason=f"turn {decision}",
        ),
    )
    state.agent_factory.hooks = state.hooks
    state.runtime.hook_adapter = LangChainHookAdapter(state.hooks)

    with pytest.raises(PolicyDenied):
        await state.runtime.process_message(run.id, "must not reach model", "discuss")

    kinds = [event.event_kind for event in state.journal.list(run.id, limit=10_000)]
    assert "model.request_started" not in kinds
    if decision == "approval_required":
        assert state.store.list_approvals(run_id=run.id) == []
        invocation = next(
            item
            for item in state.hooks.repository.list_invocations(
                workspace_id=run.workspace_id,
            )
            if item.hook_id == "hook_lifecycle_turn_before_approval_required"
            and item.run_id == run.id
        )
        assert invocation.state == "failed"
        assert invocation.decision == "deny"


@pytest.mark.asyncio
async def test_agent_after_turn_patch_is_proposed_but_never_claimed_applied(
    state: Any,
) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _compiled, _ = await _run_and_agent(state, "agent-turn-patch")
    await _install(
        state,
        LifecyclePoint.AGENT_AFTER_TURN,
        "turn_after_patch",
        lambda _context: HookResult(patch=[{"op": "add", "path": "/status", "value": "reviewed"}]),
        kind="transformer",
        mutation={"allowed": True, "paths": ["/status"]},
    )
    state.agent_factory.hooks = state.hooks
    state.runtime.hook_adapter = LangChainHookAdapter(state.hooks)

    await state.runtime.process_message(run.id, "hello", "discuss")
    await _drain_hooks(state)

    kinds = [event.event_kind for event in state.journal.list(run.id, limit=10_000)]
    assert kinds.count("turn.completed") == 1
    assert "hook.patch_proposed" in kinds
    assert "hook.patch_applied" not in kinds


@pytest.mark.asyncio
async def test_demo_terminal_transition_produces_run_after_finish(state: Any) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _compiled, _ = await _run_and_agent(state, "run-finish-hook")
    states_seen: list[str] = []
    await _install(
        state,
        LifecyclePoint.RUN_AFTER_FINISH,
        "run_after_finish",
        lambda context: states_seen.append(str(context.payload["status"])) or HookResult(),
    )
    state.agent_factory.hooks = state.hooks
    continuation_id = demo_approval_continuation_id(run.id)
    intent = ApprovalIntent(
        producer="demo_runtime",
        kind="runtime_review",
        continuation_kind="runtime",
        continuation_id=continuation_id,
        actor_type="system",
        actor_id="runtime-test",
        workspace_id=run.workspace_id,
        run_id=run.id,
        action="runtime.continue",
        resource=ApprovalResource(
            type="run",
            id=run.id,
            name=run.title,
            operation="runtime.continue",
            side_effect="runtime_state_transition",
            authority_class="single_runtime_continuation",
        ),
        request_sha256=approval_request_sha256(
            {
                "producer": "demo_runtime",
                "workspace_id": run.workspace_id,
                "run_id": run.id,
                "action": "runtime.continue",
            }
        ),
    )
    approval = state.store.create_approval(
        run.workspace_id,
        run.id,
        "runtime_review",
        "Resume run",
        "complete the run",
        intent.model_dump(mode="json"),
        continuation_kind="runtime",
        continuation_id=continuation_id,
    )
    state.store.decide_approval(approval.id, True, "approved", "once")

    await state.runtime.resume_after_approval(approval.id)
    await _drain_hooks(state)

    assert states_seen == ["completed"]
    kinds = [event.event_kind for event in state.journal.list(run.id)]
    assert "hook.invocation_completed" in kinds
    assert "run.completed" in kinds


@pytest.mark.asyncio
async def test_demo_live_task_failure_produces_run_on_error(state: Any) -> None:
    assert isinstance(state.runtime, DemoRuntime)
    run, _compiled, _ = await _run_and_agent(state, "run-error-hook")
    states_seen: list[str] = []
    error_contexts: list[dict[str, Any]] = []

    def record(context: HookInvocationContext) -> HookResult:
        states_seen.append(
            f"{state.store.get_run(run.id).state.value}:{context.payload['error']['type']}"
        )
        error_contexts.append(context.payload)
        return HookResult()

    await _install(
        state,
        LifecyclePoint.RUN_ON_ERROR,
        "run_on_error",
        record,
    )
    state.agent_factory.hooks = state.hooks
    sentinel = "RUN_HOOK_SECRET_SENTINEL_69cb8f"

    async def fail() -> None:
        raise RuntimeError(sentinel)

    await state.runtime._guarded(run.id, fail())
    await _drain_hooks(state)

    assert states_seen == ["failed:RuntimeError"]
    assert any(event.event_kind == "run.failed" for event in state.journal.list(run.id))
    assert error_contexts[-1]["error"] == {
        "type": "RuntimeError",
        "code": "runtime_execution_exception",
    }
    durable = state.hooks.repository.list_invocations(
        workspace_id=run.workspace_id,
    )
    events = state.journal.list(run.id, limit=10_000)
    assert sentinel not in json.dumps(
        {
            "contexts": error_contexts,
            "invocations": [item.model_dump(mode="json") for item in durable],
            "events": [item.model_dump(mode="json") for item in events],
        },
        default=str,
    )
