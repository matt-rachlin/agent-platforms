from __future__ import annotations

import asyncio

import pytest

from punty.hooks import (
    BuiltinHookExecutor,
    HookCompiler,
    HookInvocationContext,
    HookRepository,
    HookResult,
    HookService,
    LifecyclePoint,
)


@pytest.mark.asyncio
async def test_cancelled_hook_terminalizes_started_invocation_and_event(state) -> None:
    workspace = state.store.create_workspace("cancelled Hook", "/tmp/cancelled-hook")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def block(_context: HookInvocationContext) -> HookResult:
        entered.set()
        await release.wait()
        return HookResult()

    executor = BuiltinHookExecutor()
    executor.register("cancel-test", block)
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
            "hook_id": "hook_cancel_test",
            "name": "cancel-test",
            "title": "Cancellation terminalization",
            "version": "1.0.0",
            "lifecycle_point": "model.before_call",
            "kind": "validator",
            "scope": "system",
            "status": "enabled",
            "priority": 100,
            "before": [],
            "after": [],
            "conditions": {},
            "execution": {
                "mode": "builtin",
                "handler_ref": "cancel-test",
                "synchronous": True,
                "timeout_ms": 10_000,
            },
            "failure_policy": "fail_closed",
            "retry_policy": {"max_attempts": 1, "backoff_ms": 0},
            "required_capabilities": [],
            "secret_refs": [],
            "input_schema": {"type": "object"},
            "output_schema": {"type": "object"},
            "mutation_policy": {"allowed": False, "paths": []},
            "provenance": {"source": "test"},
        }
    )
    dispatch = asyncio.create_task(
        hooks.dispatch(
            LifecyclePoint.MODEL_BEFORE_CALL,
            HookInvocationContext(
                workspace_id=workspace.id,
                payload={"safe": True},
                correlation_id="corr_hook_cancel",
            ),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    dispatch.cancel()

    with pytest.raises(asyncio.CancelledError):
        await dispatch

    invocation = hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    assert invocation.state == "failed"
    assert invocation.decision == "deny"
    assert invocation.error == "CancelledError: Hook execution cancelled"
    events = [
        event for event in state.store.read_events_from() if event.aggregate.id == invocation.id
    ]
    assert events[-1].event_kind == "hook.invocation_failed"
    assert events[-1].payload["hook_id"] == "hook_cancel_test"
    assert events[-1].payload["hook_invocation_id"] == invocation.id
    assert events[-1].payload["lifecycle_point"] == "model.before_call"
    assert events[-1].payload["error_type"] == "CancelledError"
    assert events[-1].payload["error"] == "Hook execution cancelled"
    assert events[-1].payload["failure_policy"] == "fail_closed"
    assert events[-1].payload["cancelled"] is True
