from __future__ import annotations

import itertools
import json
from types import SimpleNamespace
from typing import Any

import pytest

from punty.api.routers.hooks import test_hook as invoke_stored_hook_test
from punty.domain import ApprovalState, WorkspaceTrustState
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.hooks import (
    BuiltinHookExecutor,
    HookCompiler,
    HookCycleError,
    HookInvocationContext,
    HookRepository,
    HookResult,
    HookService,
    IsolatedHookExecutor,
    LifecyclePoint,
)
from punty.hooks.executors import HookExecutor
from punty.hooks.models import ExecutionMode
from punty.ids import new_id

SENTINEL = "HOOK_QA_SECRET_5eb4badd"


def _manifest(
    hook_id: str,
    lifecycle: LifecyclePoint | str,
    handler_ref: str,
    *,
    version: str = "1.0.0",
    kind: str = "observer",
    scope: str = "system",
    mode: str = "builtin",
    failure: str = "fail_open",
    priority: int = 100,
    before: list[str] | None = None,
    after: list[str] | None = None,
    mutation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "hook_id": hook_id,
        "name": hook_id.removeprefix("hook_").replace("_", "-"),
        "title": hook_id,
        "version": version,
        "lifecycle_point": (
            lifecycle.value if isinstance(lifecycle, LifecyclePoint) else lifecycle
        ),
        "kind": kind,
        "scope": scope,
        "status": "enabled",
        "priority": priority,
        "before": before or [],
        "after": after or [],
        "conditions": {},
        "execution": {
            "mode": mode,
            "handler_ref": handler_ref,
            "synchronous": True,
            "timeout_ms": 2_000,
        },
        "failure_policy": failure,
        "retry_policy": {"max_attempts": 1, "backoff_ms": 0},
        "required_capabilities": [],
        "secret_refs": [],
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "mutation_policy": mutation or {"allowed": False, "paths": []},
        "provenance": {"source": "builtin" if mode == "builtin" else "authority-qa"},
    }


def _service(
    state: Any,
    builtin: BuiltinHookExecutor,
    *,
    sandbox: HookExecutor | None = None,
) -> HookService:
    compiler = HookCompiler()
    return HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=builtin,
        sandbox_executor=sandbox,
    )


def _context(workspace_id: str, **updates: Any) -> HookInvocationContext:
    values: dict[str, Any] = {
        "workspace_id": workspace_id,
        "payload": {},
        "correlation_id": new_id("corr"),
    }
    values.update(updates)
    return HookInvocationContext.model_validate(values)


def _seed_agent(state: Any, run_id: str) -> str:
    definition = state.store.upsert_agent_definition(
        {
            "name": f"hook-agent-{run_id}",
            "title": "Hook agent",
            "description": "Authority QA fixture",
            "source": "test",
            "version": "1.0.0",
        },
        f"sha256:{run_id}",
    )
    return state.store.create_agent_instance(
        run_id,
        definition["id"],
        "hook-agent",
        "Hook agent",
        "logical/general",
        [],
    ).id


class _RecordingRunner:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def invoke(self, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(request)
        return {"decision": "continue", "annotations": {"boundary": "structured"}}


@pytest.mark.asyncio
async def test_project_hook_is_pretrust_inert_and_uses_only_structured_runner(
    state: Any,
) -> None:
    workspace = state.store.create_workspace(
        "pending hook project",
        "/tmp/hooks-authority-pending",
        trust_state=WorkspaceTrustState.PENDING,
    )
    runner = _RecordingRunner()
    hooks = _service(
        state,
        BuiltinHookExecutor(),
        sandbox=IsolatedHookExecutor(runner),
    )

    # The trust check must happen before Pydantic/JSON Schema parses attacker input.
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await hooks.register(
            {"scope": "workspace", "handler_ref": f"$(echo {SENTINEL})"},
            workspace_id=workspace.id,
        )
    assert runner.requests == []

    state.store.update_workspace_trust(
        workspace.id, WorkspaceTrustState.TRUSTED, {"review": "authority-qa"}
    )
    handler_ref = f"project/hooks/check; echo {SENTINEL}"
    await hooks.register(
        _manifest(
            "hook_project_structured",
            LifecyclePoint.WORKSPACE_AFTER_OPEN,
            handler_ref,
            scope="workspace",
            mode="sandboxed",
            failure="fail_open",
        ),
        workspace_id=workspace.id,
    )
    result = await hooks.dispatch(
        LifecyclePoint.WORKSPACE_AFTER_OPEN,
        _context(workspace.id, payload={"shell_shaped": f"$(touch {SENTINEL})"}),
    )
    await hooks.drain()

    assert result.decision == "continue"
    assert len(runner.requests) == 1
    assert runner.requests[0]["handler_ref"] == handler_ref
    assert runner.requests[0]["context"]["payload"] == {
        "structural_only": True,
        "redacted_field_count": 1,
        "redacted_shapes": {"string": 1},
    }
    assert SENTINEL not in str(runner.requests[0]["context"])
    assert set(runner.requests[0]) == {"handler_ref", "hook", "context", "policy"}


def test_live_hook_service_mounts_a_sandbox_executor(state: Any) -> None:
    assert state.hooks.executors[ExecutionMode.SANDBOXED] is not None


@pytest.mark.asyncio
async def test_hook_dispatch_rejects_cross_workspace_run_and_agent_context(
    state: Any,
) -> None:
    first = state.store.create_workspace("first hooks", "/tmp/hooks-authority-first")
    second = state.store.create_workspace("second hooks", "/tmp/hooks-authority-second")
    second_run = state.store.create_run(
        second.id, "second hook run", "root", "logical/general", 1.0
    )
    second_agent = _seed_agent(state, second_run.id)
    builtin = BuiltinHookExecutor()
    builtin.register("allow", lambda _context: HookResult())
    hooks = _service(state, builtin)
    await hooks.register(
        _manifest(
            "hook_cross_scope",
            LifecyclePoint.MODEL_BEFORE_CALL,
            "allow",
            failure="fail_closed",
        )
    )

    with pytest.raises(PolicyDenied, match="workspace|run|agent"):
        await hooks.dispatch(
            LifecyclePoint.MODEL_BEFORE_CALL,
            _context(
                first.id,
                run_id=second_run.id,
                agent_instance_id=second_agent,
                actor_type="agent",
                actor_id=second_agent,
            ),
        )


@pytest.mark.asyncio
async def test_stored_workspace_hook_test_cannot_rebind_to_another_workspace(
    state: Any,
) -> None:
    first = state.store.create_workspace("hook A", "/tmp/hooks-authority-a")
    second = state.store.create_workspace("hook B", "/tmp/hooks-authority-b")
    runner = _RecordingRunner()
    hooks = _service(
        state,
        BuiltinHookExecutor(),
        sandbox=IsolatedHookExecutor(runner),
    )
    record = await hooks.register(
        _manifest(
            "hook_workspace_a_only",
            LifecyclePoint.WORKSPACE_AFTER_OPEN,
            "project/hooks/a",
            scope="workspace",
            mode="sandboxed",
            failure="fail_open",
        ),
        workspace_id=first.id,
    )

    with pytest.raises(PolicyDenied, match="another workspace"):
        await invoke_stored_hook_test(
            record.id,
            _context(second.id),
            "hook-test-authority-qa",
            SimpleNamespace(hooks=hooks, store=state.store),
        )
    assert runner.requests == []


def test_hook_patch_paths_are_bounded_by_declared_roots() -> None:
    compiler = HookCompiler()
    manifest, _ = compiler.compile(
        _manifest(
            "hook_patch_path",
            LifecyclePoint.MODEL_BEFORE_CALL,
            "patch",
            kind="transformer",
            mutation={"allowed": True, "paths": ["/request"]},
        )
    )

    with pytest.raises(PolicyDenied, match="outside its mutation policy"):
        HookService._validate_patch(
            manifest,
            [{"op": "replace", "path": "/response/model", "value": "unsafe"}],
        )


def test_hook_patch_requires_explicit_mutation_permission() -> None:
    compiler = HookCompiler()
    manifest, _ = compiler.compile(
        _manifest(
            "hook_patch_disabled",
            LifecyclePoint.MODEL_BEFORE_CALL,
            "patch",
            kind="transformer",
            mutation={"allowed": False, "paths": []},
        )
    )

    with pytest.raises(PolicyDenied, match="not allowed"):
        HookService._validate_patch(
            manifest,
            [{"op": "replace", "path": "/anything", "value": "unsafe"}],
        )


def test_hook_patch_operation_count_is_bounded() -> None:
    compiler = HookCompiler()
    manifest, _ = compiler.compile(
        _manifest(
            "hook_patch_unbounded",
            LifecyclePoint.MODEL_BEFORE_CALL,
            "patch",
            kind="transformer",
            mutation={"allowed": True, "paths": ["/request"]},
        )
    )
    oversized = [
        {"op": "test", "path": f"/request/items/{index}", "value": index} for index in range(4_097)
    ]

    with pytest.raises(InvalidDefinition, match="limit|bound|large"):
        HookService._validate_patch(manifest, oversized)


def test_hook_order_cycle_recursion_and_replay_are_deterministic(state: Any) -> None:
    compiler = HookCompiler()
    values = [
        _manifest("hook_a", LifecyclePoint.MODEL_BEFORE_CALL, "a", priority=20),
        _manifest(
            "hook_b",
            LifecyclePoint.MODEL_BEFORE_CALL,
            "b",
            priority=20,
            after=["hook_a"],
        ),
        _manifest("hook_c", LifecyclePoint.MODEL_BEFORE_CALL, "c", priority=10),
    ]
    compiled = [compiler.compile(value)[0] for value in values]
    orders = {
        tuple(item.hook_id for item in compiler.order(list(permutation)))
        for permutation in itertools.permutations(compiled)
    }
    assert orders == {("hook_c", "hook_a", "hook_b")}

    left = compiler.compile(
        _manifest(
            "hook_left",
            LifecyclePoint.MODEL_AFTER_CALL,
            "left",
            after=["hook_right"],
        )
    )[0]
    right = compiler.compile(
        _manifest(
            "hook_right",
            LifecyclePoint.MODEL_AFTER_CALL,
            "right",
            after=["hook_left"],
        )
    )[0]
    with pytest.raises(HookCycleError):
        compiler.order([left, right])

    workspace = state.store.create_workspace("recursion", "/tmp/hooks-authority-recursion")
    hooks = _service(state, BuiltinHookExecutor())
    before = hooks.repository.list_invocations(workspace_id=workspace.id)

    async def recurse() -> None:
        result = await hooks.dispatch(
            LifecyclePoint.EVENT_AFTER_APPEND,
            _context(workspace.id),
            recursion_depth=1,
        )
        assert result.annotations == {"recursion_protected": True}

    import asyncio

    asyncio.run(recurse())
    assert hooks.repository.list_invocations(workspace_id=workspace.id) == before


async def _suspend(
    hooks: HookService,
    workspace_id: str,
    run_id: str,
    hook_id: str,
    lifecycle: LifecyclePoint,
) -> tuple[Any, Any]:
    del lifecycle
    command_id = f"cmd_{hook_id}"
    definition = _manifest(
        hook_id,
        LifecyclePoint.COMMAND_BEFORE_VALIDATE,
        "fail",
        failure="approval",
    )
    definition["conditions"] = {"command_id": command_id}
    await hooks.register(definition)
    invocation_context = _context(
        workspace_id,
        run_id=run_id,
        actor_type="operator",
        actor_id="user_local",
        payload={
            "command_id": command_id,
            "command_type": "skill.invoke",
            "approval_scope": "once",
            "approval_duration": "single_command_execution",
            "request_sha256": "a" * 64,
        },
    )
    plan_sha256 = hooks.command_validation_plan(invocation_context)
    with hooks.command_validation_scope(command_id, plan_sha256):
        result = await hooks.dispatch(
            LifecyclePoint.COMMAND_BEFORE_VALIDATE,
            invocation_context,
        )
    approval = hooks.store.get_approval(result.approval_id or "")
    invocation = hooks.repository.get_invocation(approval.continuation_id or "")
    return approval, invocation


@pytest.mark.asyncio
async def test_hook_approval_states_mismatch_and_historical_version_are_pinned(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("hook approvals", "/tmp/hooks-authority-approvals")
    run = state.store.create_run(workspace.id, "hook approvals", "root", "logical/general", 1.0)
    builtin = BuiltinHookExecutor()

    async def fail(_context: HookInvocationContext) -> HookResult:
        raise RuntimeError("governed runner failed")

    builtin.register("fail", fail)
    hooks = _service(state, builtin)

    pending, _ = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_pending",
        LifecyclePoint.GIT_BEFORE_PUSH,
    )
    with pytest.raises(Conflict, match="has not been decided"):
        await hooks.resolve_approval(pending.id)

    denied_approval, denied_invocation = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_denied",
        LifecyclePoint.GIT_BEFORE_COMMIT,
    )
    state.store.decide_approval(denied_approval.id, False, "denied", "once")
    denied = await hooks.resolve_approval(denied_approval.id)
    assert denied.decision == "deny"
    assert hooks.repository.get_invocation(denied_invocation.id).state == "failed"

    expired_approval, expired_invocation = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_expired",
        LifecyclePoint.GIT_BEFORE_INTEGRATE,
    )
    with state.store.transaction() as connection:
        state.store.execute(
            connection,
            "UPDATE approvals SET state=? WHERE id=?",
            (ApprovalState.EXPIRED.value, expired_approval.id),
        )
    expired = await hooks.resolve_approval(expired_approval.id)
    assert expired.decision == "deny"
    assert hooks.repository.get_invocation(expired_invocation.id).state == "failed"

    mismatched_approval, mismatched_invocation = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_mismatched",
        LifecyclePoint.ARTIFACT_BEFORE_PROMOTE,
    )
    unrelated = state.store.create_approval(
        workspace.id,
        run.id,
        "hook_execution",
        "Unrelated",
        "Must not bind to another invocation.",
        {},
        continuation_kind="hook",
        continuation_id=mismatched_invocation.id,
    )
    state.store.decide_approval(unrelated.id, True, "approved", "once")
    with pytest.raises(Conflict, match="different approval"):
        await hooks.resolve_approval(unrelated.id)
    assert state.store.get_approval(mismatched_approval.id).state is ApprovalState.PENDING

    historical_approval, historical_invocation = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_historical",
        LifecyclePoint.WORKSPACE_BEFORE_OPEN,
    )
    first_version_id = historical_invocation.hook_version_id
    current = hooks.repository.get("hook_historical")
    await hooks.add_version(
        current.id,
        _manifest(
            current.id,
            LifecyclePoint.COMMAND_BEFORE_VALIDATE,
            "fail",
            version="2.0.0",
            failure="approval",
        ),
        expected_revision=current.revision,
    )
    assert hooks.repository.get(current.id).version_id != first_version_id
    state.store.decide_approval(historical_approval.id, True, "approve exact v1", "once")
    await hooks.resolve_approval(historical_approval.id)
    decision_events = [
        event
        for event in state.store.read_events_from()
        if event.event_kind == "hook.decision_recorded"
        and event.payload.get("hook_invocation_id") == historical_invocation.id
    ]
    assert decision_events[-1].payload["hook_version_id"] == first_version_id


@pytest.mark.asyncio
async def test_hook_approval_requires_exact_nullable_run_match(state: Any) -> None:
    workspace = state.store.create_workspace("hook run binding", "/tmp/hooks-authority-run-binding")
    run = state.store.create_run(workspace.id, "hook run binding", "root", "logical/general", 1.0)
    builtin = BuiltinHookExecutor()
    builtin.register("fail", lambda _context: (_ for _ in ()).throw(RuntimeError("fail")))
    hooks = _service(state, builtin)
    _, invocation = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_run_binding",
        LifecyclePoint.MODEL_BEFORE_ROUTE,
    )
    workspace_only = state.store.create_approval(
        workspace.id,
        None,
        "hook_execution",
        "Wrong run binding",
        "Workspace approval must not authorize a run continuation.",
        {},
        continuation_kind="hook",
        continuation_id=invocation.id,
    )
    hooks.repository.update_invocation(
        invocation.id,
        state="awaiting_approval",
        decision="approval_required",
        approval_id=workspace_only.id,
    )
    state.store.decide_approval(workspace_only.id, True, "approved", "once")

    with pytest.raises(Conflict, match="does not match"):
        await hooks.resolve_approval(workspace_only.id)


@pytest.mark.asyncio
async def test_hook_approval_continuation_is_single_use(state: Any) -> None:
    workspace = state.store.create_workspace("hook replay", "/tmp/hooks-authority-replay")
    run = state.store.create_run(workspace.id, "hook replay", "root", "logical/general", 1.0)
    builtin = BuiltinHookExecutor()
    builtin.register("fail", lambda _context: (_ for _ in ()).throw(RuntimeError("fail")))
    hooks = _service(state, builtin)
    approval, _ = await _suspend(
        hooks,
        workspace.id,
        run.id,
        "hook_single_use",
        LifecyclePoint.CONTEXT_BEFORE_BUILD,
    )
    state.store.decide_approval(approval.id, True, "approved", "once")
    await hooks.resolve_approval(approval.id)

    with pytest.raises(Conflict, match="already|terminal|awaiting"):
        await hooks.resolve_approval(approval.id)


@pytest.mark.asyncio
async def test_hook_failure_payloads_do_not_leak_exception_secret(state: Any) -> None:
    workspace = state.store.create_workspace("hook redaction", "/tmp/hooks-authority-redaction")
    builtin = BuiltinHookExecutor()

    async def fail(_context: HookInvocationContext) -> HookResult:
        raise RuntimeError(f"provider included {SENTINEL}")

    builtin.register("fail-secret", fail)
    hooks = _service(state, builtin)
    await hooks.register(
        _manifest(
            "hook_failure_redaction",
            LifecyclePoint.MODEL_ON_ERROR,
            "fail-secret",
            failure="fail_open",
        )
    )
    await hooks.dispatch(LifecyclePoint.MODEL_ON_ERROR, _context(workspace.id))
    await hooks.drain()
    invocation = hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    events = [
        event for event in state.store.read_events_from() if event.event_kind.startswith("hook.")
    ]

    assert SENTINEL not in (invocation.error or "")
    assert SENTINEL not in json.dumps(
        [event.model_dump(mode="json") for event in events], sort_keys=True
    )
    assert all(event.event_kind in state.vocabulary for event in events)


@pytest.mark.asyncio
async def test_hook_success_payloads_cannot_emit_secret_values(state: Any) -> None:
    workspace = state.store.create_workspace(
        "hook success redaction", "/tmp/hooks-authority-success-redaction"
    )
    builtin = BuiltinHookExecutor()
    builtin.register(
        "return-secret",
        lambda _context: HookResult(
            annotations={"diagnostic": SENTINEL},
            reason=f"runner returned {SENTINEL}",
        ),
    )
    hooks = _service(state, builtin)
    await hooks.register(
        _manifest(
            "hook_success_redaction",
            LifecyclePoint.MODEL_AFTER_CALL,
            "return-secret",
        )
    )
    await hooks.dispatch(LifecyclePoint.MODEL_AFTER_CALL, _context(workspace.id))
    await hooks.drain()
    events = [
        event.model_dump(mode="json")
        for event in state.store.read_events_from()
        if event.event_kind.startswith("hook.")
    ]

    assert SENTINEL not in json.dumps(events, sort_keys=True)
