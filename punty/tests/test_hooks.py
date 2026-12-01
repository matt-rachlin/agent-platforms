from __future__ import annotations

import asyncio
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from punty.api.routers.hooks import get_hook as get_hook_route
from punty.api.routers.hooks import (
    list_hook_invocations as list_hook_invocations_route,
)
from punty.api.routers.hooks import list_hooks as list_hooks_route
from punty.api.routers.hooks import test_hook as invoke_stored_hook_test
from punty.app_state import AppState
from punty.domain import WorkspaceState, WorkspaceTrustState
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.hooks import (
    BuiltinHookExecutor,
    HookCompiler,
    HookCycleError,
    HookInvocationContext,
    HookManifest,
    HookRepository,
    HookResult,
    HookService,
    IsolatedHookExecutor,
    LangChainHookAdapter,
    LifecyclePoint,
)
from punty.hooks.compiler import validate_local_hook_instance
from punty.hooks.executors import HookExecutor
from punty.hooks.models import HookStatus
from punty.ids import new_id


def manifest(
    hook_id: str,
    lifecycle: str,
    handler: str,
    *,
    kind: str = "observer",
    scope: str = "system",
    mode: str = "builtin",
    failure: str = "fail_open",
    priority: int = 100,
    before: list[str] | None = None,
    after: list[str] | None = None,
    timeout_ms: int = 2_000,
    synchronous: bool = True,
    mutation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "hook_id": hook_id,
        "name": hook_id.removeprefix("hook_").replace("_", "-"),
        "title": hook_id,
        "version": "1.0.0",
        "lifecycle_point": lifecycle,
        "kind": kind,
        "scope": scope,
        "status": "enabled",
        "priority": priority,
        "before": before or [],
        "after": after or [],
        "conditions": {},
        "execution": {
            "mode": mode,
            "handler_ref": handler,
            "synchronous": synchronous,
            "timeout_ms": timeout_ms,
        },
        "failure_policy": failure,
        "retry_policy": {"max_attempts": 1, "backoff_ms": 0},
        "required_capabilities": [],
        "secret_refs": [],
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "mutation_policy": mutation or {"allowed": False, "paths": []},
        "provenance": {"source": "builtin" if mode == "builtin" else "test"},
    }


def service(
    state: AppState,
    builtin: BuiltinHookExecutor,
    *,
    sandbox: HookExecutor | None = None,
) -> HookService:
    compiler = HookCompiler()
    repository = HookRepository(state.store, compiler)
    return HookService(
        state.store,
        state.journal,
        repository,
        compiler,
        builtin_executor=builtin,
        sandbox_executor=sandbox,
    )


def context(workspace_id: str, **payload: Any) -> HookInvocationContext:
    return HookInvocationContext(
        workspace_id=workspace_id,
        payload=payload,
        correlation_id=new_id("corr"),
    )


def test_hook_order_is_dependency_then_priority_then_stable_id() -> None:
    compiler = HookCompiler()
    values = [
        manifest("hook_z", "model.before_call", "z", priority=10),
        manifest("hook_b", "model.before_call", "b", priority=20),
        manifest("hook_a", "model.before_call", "a", priority=20),
        manifest("hook_first", "model.before_call", "first", before=["hook_z"], priority=500),
    ]
    compiled = [compiler.compile(value)[0] for value in values]

    ordered = compiler.order(compiled)

    assert [item.hook_id for item in ordered] == [
        "hook_a",
        "hook_b",
        "hook_first",
        "hook_z",
    ]


def test_hook_cycles_and_free_form_lifecycle_points_are_rejected() -> None:
    compiler = HookCompiler()
    left = compiler.compile(
        manifest("hook_left", "model.before_call", "left", after=["hook_right"])
    )[0]
    right = compiler.compile(
        manifest("hook_right", "model.before_call", "right", after=["hook_left"])
    )[0]

    with pytest.raises(HookCycleError):
        compiler.order([left, right])
    with pytest.raises(InvalidDefinition, match="Invalid Hook definition"):
        compiler.compile(manifest("hook_free", "project.did_anything", "free"))


@pytest.mark.parametrize(
    "reference",
    [
        "https://example.invalid/hook-schema.json",
        "file:///etc/hostname",
        "data:application/schema+json,%7B%22type%22%3A%22object%22%7D",
    ],
)
def test_project_hook_schemas_reject_external_reference_retrieval(reference: str) -> None:
    value = manifest(
        "hook_external_schema",
        "tool.before_execute",
        "hooks/check.py",
        scope="workspace",
        mode="sandboxed",
        failure="fail_closed",
    )
    value["input_schema"] = {"$ref": reference}

    with pytest.raises(InvalidDefinition, match="only local fragment references"):
        HookCompiler().compile(value)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "pattern": "^(a+)+$"},
        {
            "type": "object",
            "patternProperties": {"^(a+)+$": {"type": "string"}},
        },
    ],
)
def test_hook_schemas_reject_control_plane_regex_execution(
    schema: dict[str, Any],
) -> None:
    value = manifest(
        "hook_regex_schema",
        "tool.before_execute",
        "hooks/check.py",
        scope="workspace",
        mode="sandboxed",
        failure="fail_closed",
    )
    value["input_schema"] = schema

    with pytest.raises(InvalidDefinition, match="regular-expression keywords"):
        HookCompiler().compile(value)

    caller_asserted_builtin = manifest(
        "hook_builtin_regex_schema",
        "tool.before_execute",
        "builtin-check",
        scope="system",
        mode="builtin",
        failure="fail_closed",
    )
    caller_asserted_builtin["input_schema"] = schema
    with pytest.raises(InvalidDefinition, match="regular-expression keywords"):
        HookCompiler().compile(caller_asserted_builtin)


def test_hook_runtime_validator_has_no_schema_retrieval_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retrieval_attempted = False

    def reject_retrieval(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal retrieval_attempted
        retrieval_attempted = True
        raise AssertionError("schema retrieval must remain unreachable")

    monkeypatch.setattr(urllib.request, "urlopen", reject_retrieval)
    for reference in (
        "https://example.invalid/hook-schema.json",
        "file:///etc/hostname",
        "data:application/schema+json,%7B%22type%22%3A%22object%22%7D",
    ):
        with pytest.raises(InvalidDefinition, match="only local fragment references"):
            validate_local_hook_instance({}, {"$ref": reference})
    assert retrieval_attempted is False


def test_hook_runtime_revalidates_legacy_schema_and_accepts_local_fragments() -> None:
    with pytest.raises(InvalidDefinition, match="regular-expression keywords"):
        validate_local_hook_instance(
            {"name": "aaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "pattern": "^(a+)+$"},
                },
            },
        )

    validate_local_hook_instance(
        {"name": "safe"},
        {
            "$defs": {"name": {"type": "string", "maxLength": 20}},
            "type": "object",
            "properties": {"name": {"$ref": "#/$defs/name"}},
            "required": ["name"],
        },
    )


@pytest.mark.parametrize(
    "schema",
    [
        {"$defs": {"node": {"$ref": "#/$defs/node"}}, "$ref": "#/$defs/node"},
        {
            "$defs": {
                "left": {"$ref": "#/$defs/right"},
                "right": {"$ref": "#/$defs/left"},
            },
            "$ref": "#/$defs/left",
        },
    ],
)
def test_hook_schema_rejects_local_reference_cycles(schema: dict[str, Any]) -> None:
    value = manifest("hook_schema_cycle", "tool.before_execute", "cycle")
    value["input_schema"] = schema

    with pytest.raises(InvalidDefinition, match="local reference cycle"):
        HookCompiler().compile(value)
    with pytest.raises(InvalidDefinition, match="local reference cycle"):
        validate_local_hook_instance({}, schema)


def test_hook_schema_rejects_exponential_local_reference_expansion() -> None:
    definitions: dict[str, Any] = {"level_0": {"type": "string"}}
    for level in range(1, 16):
        reference = {"$ref": f"#/$defs/level_{level - 1}"}
        definitions[f"level_{level}"] = {"anyOf": [reference, dict(reference)]}
    schema = {"$defs": definitions, "$ref": "#/$defs/level_15"}
    value = manifest("hook_schema_fanout", "tool.before_execute", "fanout")
    value["input_schema"] = schema

    with pytest.raises(InvalidDefinition, match="expanded-reference cost"):
        HookCompiler().compile(value)


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"description": "x" * 131_073}, "byte limit"),
        (
            {"allOf": [{"allOf": [{"allOf": []}]}]},
            "depth limit",
        ),
        ({"enum": list(range(4_097))}, "node limit"),
    ],
)
def test_hook_schema_resource_bounds(
    schema: dict[str, Any],
    message: str,
) -> None:
    if message == "depth limit":
        nested: dict[str, Any] = {"type": "object"}
        for _ in range(34):
            nested = {"allOf": [nested]}
        schema = nested
    value = manifest("hook_schema_bound", "tool.before_execute", "bound")
    value["input_schema"] = schema

    with pytest.raises(InvalidDefinition, match=message):
        HookCompiler().compile(value)


@pytest.mark.asyncio
async def test_dispatch_persists_ordered_invocations_and_canonical_events(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("hooks", "/tmp/hooks")
    calls: list[str] = []
    builtin = BuiltinHookExecutor()

    def record(name: str) -> Callable[[HookInvocationContext], HookResult]:
        def handler(_: HookInvocationContext) -> HookResult:
            calls.append(name)
            return HookResult()

        return handler

    builtin.register("one", record("one"))
    builtin.register("two", record("two"))
    hooks = service(state, builtin)
    await hooks.register(manifest("hook_two", "model.before_call", "two", priority=20))
    await hooks.register(manifest("hook_one", "model.before_call", "one", priority=10))

    result = await hooks.dispatch(LifecyclePoint.MODEL_BEFORE_CALL, context(workspace.id))

    assert result.decision == "continue"
    assert calls == ["one", "two"]
    invocations = hooks.repository.list_invocations(workspace_id=workspace.id)
    assert len(invocations) == 2
    assert {item.state for item in invocations} == {"completed"}
    kinds = [event.event_kind for event in state.store.read_events_from()]
    assert kinds.count("hook.invocation_requested") == 2
    assert kinds.count("hook.decision_recorded") == 2


@pytest.mark.asyncio
async def test_observer_decision_cannot_suppress_later_ordered_observers(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("observer chain", "/tmp/hook-observer-chain")
    calls: list[str] = []
    builtin = BuiltinHookExecutor()
    builtin.register(
        "deny-observer",
        lambda _: calls.append("deny") or HookResult(decision="deny"),
    )
    builtin.register(
        "audit-observer",
        lambda _: calls.append("audit") or HookResult(),
    )
    hooks = service(state, builtin)
    await hooks.register(
        manifest(
            "hook_deny_observer",
            "model.after_call",
            "deny-observer",
            priority=10,
        )
    )
    await hooks.register(
        manifest(
            "hook_audit_observer",
            "model.after_call",
            "audit-observer",
            priority=20,
        )
    )

    outcome = await hooks.dispatch(
        LifecyclePoint.MODEL_AFTER_CALL,
        context(workspace.id),
    )
    await hooks.drain()

    assert outcome.decision == "continue"
    assert calls == ["deny", "audit"]
    assert {
        item.decision for item in hooks.repository.list_invocations(workspace_id=workspace.id)
    } == {"continue", "deny"}


@pytest.mark.asyncio
async def test_fail_open_fail_closed_and_approval_are_explicit(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("failures", "/tmp/hook-failures")
    builtin = BuiltinHookExecutor()

    async def fail(_: HookInvocationContext) -> HookResult:
        raise RuntimeError("handler exploded")

    builtin.register("fail", fail)
    hooks = service(state, builtin)

    await hooks.register(manifest("hook_open", "model.on_error", "fail", failure="fail_open"))
    opened = await hooks.dispatch(LifecyclePoint.MODEL_ON_ERROR, context(workspace.id))
    await hooks.drain()
    assert opened.decision == "continue"
    opened_invocation = hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    assert opened_invocation.state == "failed"
    assert opened_invocation.error == "RuntimeError: Hook execution failed"

    # fail_closed belongs at a gate, where the denial is the operation's outcome.
    await hooks.register(manifest("hook_closed", "run.before_start", "fail", failure="fail_closed"))
    closed = await hooks.dispatch(LifecyclePoint.RUN_BEFORE_START, context(workspace.id))
    await hooks.drain()
    assert closed.decision == "deny"
    assert any(
        invocation.hook_id == "hook_closed" and invocation.state == "failed"
        for invocation in hooks.repository.list_invocations(workspace_id=workspace.id)
    )

    # ...and is refused where it could only pretend to gate.
    with pytest.raises(InvalidDefinition, match="observer-only lifecycle point"):
        await hooks.register(
            manifest("hook_closed_observer", "run.on_error", "fail", failure="fail_closed")
        )

    approvals_before = len(state.store.list_approvals())
    with pytest.raises(
        InvalidDefinition,
        match="durable command.before_validate resumer",
    ):
        await hooks.register(
            manifest("hook_approval", "git.before_push", "fail", failure="approval")
        )
    assert len(state.store.list_approvals()) == approvals_before


@pytest.mark.asyncio
async def test_legacy_non_command_approval_policy_fails_closed_without_orphan(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace(
        "legacy approval",
        "/tmp/hook-legacy-approval",
    )
    builtin = BuiltinHookExecutor()

    async def fail(_: HookInvocationContext) -> HookResult:
        raise RuntimeError("legacy handler failed")

    builtin.register("legacy-fail", fail)
    hooks = service(state, builtin)
    legacy = HookManifest.model_validate(
        manifest(
            "hook_legacy_approval",
            "model.before_route",
            "legacy-fail",
            failure="approval",
        )
    )
    hooks.repository.create(legacy, "a" * 64)
    approvals_before = len(state.store.list_approvals(workspace.id))

    result = await hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_ROUTE,
        context(workspace.id),
    )

    assert result.decision == "deny"
    assert result.approval_id is None
    assert len(state.store.list_approvals(workspace.id)) == approvals_before
    invocation = hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    assert invocation.state == "failed"
    assert invocation.decision == "deny"
    approval_health = next(
        item
        for item in hooks.hook_producer_health()
        if item.lifecycle_point is LifecyclePoint.APPROVAL_DECIDED
    )
    assert approval_health.status == "degraded"
    assert approval_health.reason is not None
    assert "only at command.before_validate" in approval_health.reason


@pytest.mark.asyncio
async def test_handler_requested_approval_is_service_mediated(state: AppState) -> None:
    workspace = state.store.create_workspace("handler approval", "/tmp/hook-handler-approval")
    builtin = BuiltinHookExecutor()
    builtin.register(
        "request-approval",
        lambda _: HookResult(decision="approval_required"),
    )
    builtin.register(
        "forge-approval",
        lambda _: HookResult(
            decision="approval_required",
            approval_id="approval_attacker_supplied",
        ),
    )
    hooks = service(state, builtin)
    await hooks.register(
        manifest(
            "hook_handler_approval",
            "artifact.before_promote",
            "request-approval",
            failure="fail_closed",
        )
    )

    approvals_before = len(state.store.list_approvals(workspace.id))
    rejected = await hooks.dispatch(
        LifecyclePoint.ARTIFACT_BEFORE_PROMOTE,
        context(workspace.id),
    )

    assert rejected.decision == "deny"
    assert rejected.approval_id is None
    assert len(state.store.list_approvals(workspace.id)) == approvals_before
    await hooks.register(
        manifest(
            "hook_forged_approval",
            "artifact.after_promote",
            "forge-approval",
            # artifact.after_promote is observer-only, so fail_closed is refused there.
            failure="fail_open",
        )
    )
    forged = await hooks.dispatch(
        LifecyclePoint.ARTIFACT_AFTER_PROMOTE,
        context(workspace.id),
    )
    await hooks.drain()
    assert forged.decision == "continue"
    assert len(state.store.list_approvals(workspace.id)) == approvals_before
    assert all(
        approval.id != "approval_attacker_supplied"
        for approval in state.store.list_approvals(workspace.id)
    )
    assert any(
        invocation.hook_id == "hook_forged_approval" and invocation.state == "failed"
        for invocation in hooks.repository.list_invocations(workspace_id=workspace.id)
    )


@pytest.mark.asyncio
async def test_hook_approval_requires_exact_nullable_run_authority(state: AppState) -> None:
    workspace = state.store.create_workspace("approval-run", "/tmp/hook-approval-run")
    run = state.store.create_run(
        workspace.id,
        "approval run",
        "root-architect",
        "logical/general",
        1.0,
    )
    builtin = BuiltinHookExecutor()

    async def fail(_: HookInvocationContext) -> HookResult:
        raise RuntimeError("handler exploded")

    builtin.register("run-fail", fail)
    hooks = service(state, builtin)
    await hooks.register(
        manifest(
            "hook_run_approval",
            "command.before_validate",
            "run-fail",
            failure="approval",
        )
    )
    approval_context = HookInvocationContext(
        workspace_id=workspace.id,
        run_id=run.id,
        actor_type="operator",
        actor_id="user_local",
        correlation_id=new_id("corr"),
        payload={
            "command_id": "cmd_run_approval",
            "command_type": "skill.invoke",
            "approval_scope": "once",
            "approval_duration": "single_command_execution",
            "request_sha256": "a" * 64,
        },
    )
    plan_sha256 = hooks.command_validation_plan(approval_context)
    with hooks.command_validation_scope("cmd_run_approval", plan_sha256):
        suspended = await hooks.dispatch(
            LifecyclePoint.COMMAND_BEFORE_VALIDATE,
            approval_context,
        )
    approval_id = suspended.approval_id or ""
    with state.store.transaction() as connection:
        state.store.execute(
            connection,
            "UPDATE approvals SET run_id=NULL WHERE id=?",
            (approval_id,),
        )
    state.store.decide_approval(approval_id, True, "reviewed", "once")

    with pytest.raises(Conflict, match="authority does not match"):
        await hooks.resolve_approval(approval_id)


@pytest.mark.asyncio
async def test_transformer_patch_is_schema_and_path_bounded(state: AppState) -> None:
    workspace = state.store.create_workspace("patches", "/tmp/hook-patches")
    builtin = BuiltinHookExecutor()
    builtin.register(
        "patch",
        lambda _: HookResult(
            patch=[{"op": "replace", "path": "/request/model", "value": "safe-model"}]
        ),
    )
    hooks = service(state, builtin)
    await hooks.register(
        manifest(
            "hook_patch",
            "model.before_route",
            "patch",
            kind="transformer",
            failure="fail_closed",
            mutation={"allowed": True, "paths": ["/request"]},
        )
    )

    result = await hooks.dispatch(LifecyclePoint.MODEL_BEFORE_ROUTE, context(workspace.id))

    assert result.patch[0]["value"] == "safe-model"


@pytest.mark.asyncio
async def test_mutation_policy_must_explicitly_allow_returned_patches(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("blocked-patches", "/tmp/blocked-patches")
    builtin = BuiltinHookExecutor()
    builtin.register(
        "blocked-patch",
        lambda _: HookResult(
            patch=[{"op": "replace", "path": "/request/model", "value": "unsafe"}]
        ),
    )
    hooks = service(state, builtin)
    await hooks.register(
        manifest(
            "hook_blocked_patch",
            "model.before_route",
            "blocked-patch",
            kind="transformer",
            failure="fail_closed",
        )
    )

    result = await hooks.dispatch(LifecyclePoint.MODEL_BEFORE_ROUTE, context(workspace.id))

    assert result.decision == "deny"
    assert result.patch == []


@pytest.mark.asyncio
async def test_hook_results_are_redacted_before_storage_events_and_return(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "sentinel-hook-secret-value"
    monkeypatch.setenv("HOOK_TEST_API_TOKEN", sentinel)
    workspace = state.store.create_workspace("redaction", "/tmp/hook-redaction")
    builtin = BuiltinHookExecutor()
    builtin.register(
        "leaky",
        lambda _: HookResult(
            annotations={"api_token": sentinel, "note": f"Bearer {sentinel}"},
            messages=[sentinel],
        ),
    )
    hooks = service(state, builtin)
    await hooks.register(manifest("hook_leaky", "model.after_call", "leaky"))

    result = await hooks.dispatch(LifecyclePoint.MODEL_AFTER_CALL, context(workspace.id))
    await hooks.drain()

    assert sentinel not in result.model_dump_json()
    invocation = hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    assert invocation.result is not None
    assert sentinel not in str(invocation.result)
    assert all(sentinel not in event.model_dump_json() for event in state.store.read_events_from())


@pytest.mark.asyncio
async def test_registered_workspace_hook_test_cannot_rebind_context(state: AppState) -> None:
    workspace_a = state.store.create_workspace(
        "hook-a", "/tmp/hook-a", trust_state=WorkspaceTrustState.TRUSTED
    )
    workspace_b = state.store.create_workspace(
        "hook-b", "/tmp/hook-b", trust_state=WorkspaceTrustState.TRUSTED
    )
    runner = RecordingRunner()
    hooks = service(state, BuiltinHookExecutor(), sandbox=IsolatedHookExecutor(runner))
    record = await hooks.register(
        manifest(
            "hook_workspace_bound",
            "workspace.after_open",
            "project/hooks/bound",
            scope="workspace",
            mode="sandboxed",
            failure="fail_open",
        ),
        workspace_id=workspace_a.id,
    )

    with pytest.raises(PolicyDenied, match="another workspace"):
        await hooks.simulate_record(record, context(workspace_b.id))
    assert runner.requests == []


@pytest.mark.asyncio
async def test_registered_workspace_hook_test_stops_after_trust_is_revoked(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace(
        "revoked hook",
        "/tmp/revoked-hook",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    runner = RecordingRunner()
    hooks = service(state, BuiltinHookExecutor(), sandbox=IsolatedHookExecutor(runner))
    record = await hooks.register(
        manifest(
            "hook_workspace_revoked",
            "workspace.after_open",
            "project/hooks/revoked",
            scope="workspace",
            mode="sandboxed",
            failure="fail_open",
        ),
        workspace_id=workspace.id,
    )
    state.store.update_workspace_trust(
        workspace.id,
        WorkspaceTrustState.BLOCKED,
        {"reason": "operator revoked trust"},
    )

    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await hooks.simulate_record(record, context(workspace.id))
    assert runner.requests == []


@pytest.mark.parametrize(
    "trust_state",
    [WorkspaceTrustState.PENDING, WorkspaceTrustState.BLOCKED],
)
def test_project_hook_read_routes_gate_trust_before_manifest_parsing(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
    trust_state: WorkspaceTrustState,
) -> None:
    workspace = state.store.create_workspace(
        f"hook-read-{trust_state.value}",
        f"/tmp/hook-read-{trust_state.value}",
        trust_state=trust_state,
    )
    hooks = service(state, BuiltinHookExecutor())
    compiled, content_hash = hooks.compiler.compile(
        manifest(
            f"hook_workspace_read_{trust_state.value}",
            "workspace.after_open",
            "project/hooks/read",
            scope="workspace",
            mode="sandboxed",
            failure="fail_open",
        )
    )
    record = hooks.repository.create(
        compiled,
        content_hash,
        workspace_id=workspace.id,
    )
    state.hooks = hooks

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Hook manifest/invocation repository read must not be reached")

    monkeypatch.setattr(hooks.repository, "get", unexpected)
    monkeypatch.setattr(hooks.repository, "list", unexpected)
    monkeypatch.setattr(hooks.repository, "list_invocations", unexpected)

    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        get_hook_route(record.id, app=state)
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        list_hooks_route(
            workspace_id=workspace.id,
            lifecycle_point=None,
            include_disabled=True,
            app=state,
        )
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        list_hook_invocations_route(workspace.id, limit=100, app=state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trust_state",
    [WorkspaceTrustState.PENDING, WorkspaceTrustState.BLOCKED],
)
async def test_stored_hook_test_gates_bound_workspace_before_manifest_parsing(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
    trust_state: WorkspaceTrustState,
) -> None:
    bound = state.store.create_workspace(
        f"hook-test-bound-{trust_state.value}",
        f"/tmp/hook-test-bound-{trust_state.value}",
        trust_state=trust_state,
    )
    decoy = state.store.create_workspace(
        f"hook-test-decoy-{trust_state.value}",
        f"/tmp/hook-test-decoy-{trust_state.value}",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    hooks = service(state, BuiltinHookExecutor())
    compiled, content_hash = hooks.compiler.compile(
        manifest(
            f"hook_workspace_test_{trust_state.value}",
            "workspace.after_open",
            "project/hooks/test",
            scope="workspace",
            mode="sandboxed",
            failure="fail_open",
        )
    )
    record = hooks.repository.create(
        compiled,
        content_hash,
        workspace_id=bound.id,
    )
    state.hooks = hooks

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("stored Hook manifest must not be parsed before trust")

    monkeypatch.setattr(hooks.repository, "get", unexpected)
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await invoke_stored_hook_test(
            record.id,
            context(decoy.id),
            "idempotency-hook-test",
            app=state,
        )


def test_skill_hook_binding_gates_bound_workspace_before_manifest_parsing(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = state.store.create_workspace(
        "blocked bound Hook",
        "/tmp/blocked-bound-hook",
        trust_state=WorkspaceTrustState.BLOCKED,
    )
    decoy = state.store.create_workspace(
        "trusted bound Hook decoy",
        "/tmp/trusted-bound-hook-decoy",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    hooks = service(state, BuiltinHookExecutor())
    compiled, content_hash = hooks.compiler.compile(
        manifest(
            "hook_workspace_skill_binding_blocked",
            "tool.before_execute",
            "project/hooks/skill-binding",
            scope="workspace",
            mode="sandboxed",
            failure="fail_closed",
        )
    )
    record = hooks.repository.create(
        compiled,
        content_hash,
        workspace_id=bound.id,
    )

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("bound Hook manifest must not be parsed before trust")

    monkeypatch.setattr(hooks.repository, "get", unexpected)
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        hooks.validate_skill_hook_bindings(decoy.id, [record.id])


@pytest.mark.asyncio
async def test_hook_approval_trust_loss_terminalizes_without_manifest_parsing(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace(
        "revoked Hook approval",
        "/tmp/revoked-hook-approval",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    hooks = service(state, BuiltinHookExecutor())
    compiled, content_hash = hooks.compiler.compile(
        manifest(
            "hook_workspace_approval_revoked",
            "command.before_validate",
            "project/hooks/approval",
            scope="workspace",
            mode="sandboxed",
            failure="approval",
        )
    )
    record = hooks.repository.create(
        compiled,
        content_hash,
        workspace_id=workspace.id,
    )
    invocation = hooks.repository.create_invocation(record, context(workspace.id), 0)
    approval = state.store.create_approval(
        workspace.id,
        None,
        "hook",
        "Review Hook continuation",
        "Review one exact Hook continuation.",
        {},
        continuation_kind="hook",
        continuation_id=invocation.id,
    )
    hooks.repository.update_invocation(
        invocation.id,
        state="awaiting_approval",
        decision="approval_required",
        approval_id=approval.id,
        expected_states={"requested"},
    )
    state.store.decide_approval(approval.id, True, "approved", "once")
    state.store.update_workspace_trust(
        workspace.id,
        WorkspaceTrustState.BLOCKED,
        {"reason": "operator revoked trust"},
    )

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Hook version must not be parsed after trust loss")

    monkeypatch.setattr(hooks.repository, "get_version", unexpected)
    result = await hooks.resolve_approval(approval.id)

    assert result.decision == "deny"
    assert hooks.repository.get_invocation(invocation.id).state == "failed"
    assert any(
        event.event_kind == "hook.invocation_failed"
        and event.aggregate.id == invocation.id
        and event.payload.get("error_code") == "workspace_authority_unavailable"
        for event in state.store.read_events_from()
    )


@pytest.mark.asyncio
async def test_archived_workspace_hook_code_is_inert_for_test_simulate_and_dispatch(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace(
        "archived hook",
        "/tmp/archived-hook",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    runner = RecordingRunner()
    hooks = service(state, BuiltinHookExecutor(), sandbox=IsolatedHookExecutor(runner))
    definition = manifest(
        "hook_workspace_archived",
        "workspace.after_open",
        "project/hooks/archived",
        scope="workspace",
        mode="sandboxed",
        failure="fail_open",
    )
    record = await hooks.register(definition, workspace_id=workspace.id)
    state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)

    with pytest.raises(PolicyDenied, match="unavailable for archived workspaces"):
        await hooks.simulate_record(record, context(workspace.id))
    with pytest.raises(PolicyDenied, match="unavailable for archived workspaces"):
        await hooks.simulate(definition, context(workspace.id))
    dispatched = await hooks.dispatch(
        LifecyclePoint.WORKSPACE_AFTER_OPEN,
        context(workspace.id),
    )
    await hooks.drain()

    assert dispatched.decision == "continue"
    assert runner.requests == []


@pytest.mark.asyncio
async def test_workspace_hook_test_and_simulation_attenuate_content_by_default(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace(
        "hook simulation",
        "/tmp/hook-simulation",
        trust_state=WorkspaceTrustState.TRUSTED,
    )
    runner = RecordingRunner()
    hooks = service(state, BuiltinHookExecutor(), sandbox=IsolatedHookExecutor(runner))
    definition = manifest(
        "hook_workspace_simulation",
        "workspace.after_open",
        "project/hooks/simulation",
        scope="workspace",
        mode="sandboxed",
        failure="fail_open",
    )
    record = await hooks.register(definition, workspace_id=workspace.id)
    invocation = context(
        workspace.id,
        secret_id="SIMULATION_CONTENT_SECRET_SENTINEL",
        payload_bytes="SIMULATION_CONTENT_SECRET_SENTINEL",
        safe_count=2,
    )

    await hooks.simulate_record(record, invocation)
    await hooks.simulate(definition, invocation)

    assert len(runner.requests) == 2
    for request in runner.requests:
        payload = request["context"]["payload"]
        assert payload["structural_only"] is True
        assert payload["safe_count"] == 2
        assert payload["redacted_field_count"] == 2
        assert "SIMULATION_CONTENT_SECRET_SENTINEL" not in str(request["context"])


class RecordingRunner:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def invoke(self, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(request)
        return {"decision": "continue", "annotations": {"runner": "sandbox"}}


@pytest.mark.asyncio
async def test_project_hooks_stay_inert_until_trust_then_use_structured_runner(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace(
        "untrusted",
        "/tmp/untrusted-hooks",
        trust_state=WorkspaceTrustState.PENDING,
    )
    runner = RecordingRunner()
    hooks = service(
        state,
        BuiltinHookExecutor(),
        sandbox=IsolatedHookExecutor(runner),
    )
    project_hook = manifest(
        "hook_project",
        "workspace.after_open",
        "project/hooks/check",
        scope="workspace",
        mode="sandboxed",
        failure="fail_open",
    )

    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await hooks.register(project_hook, workspace_id=workspace.id)
    state.store.update_workspace_trust(workspace.id, WorkspaceTrustState.TRUSTED, {"actor": "test"})
    await hooks.register(project_hook, workspace_id=workspace.id)
    result = await hooks.dispatch(
        LifecyclePoint.WORKSPACE_AFTER_OPEN,
        context(
            workspace.id,
            secret_id="PROJECT_CONTEXT_SECRET_SENTINEL",
            payload_bytes="PROJECT_CONTEXT_SECRET_SENTINEL",
            has_confidential_content="PROJECT_CONTEXT_SECRET_SENTINEL",
            safe_count=2,
            result_present=True,
        ),
    )
    await hooks.drain()

    assert result.annotations == {"observer_scheduled": True}
    assert runner.requests[0]["handler_ref"] == "project/hooks/check"
    assert runner.requests[0]["policy"]["declared_secret_ref_count"] == 0
    assert "secret_refs" not in runner.requests[0]["policy"]
    project_context = runner.requests[0]["context"]
    assert "PROJECT_CONTEXT_SECRET_SENTINEL" not in str(project_context)
    assert project_context["payload"]["safe_count"] == 2
    assert project_context["payload"]["result_present"] is True
    assert project_context["payload"]["redacted_field_count"] == 3


@pytest.mark.asyncio
async def test_skill_bound_hook_runs_once_per_matching_tool_operation(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("skill bindings", "/tmp/skill-bindings")
    calls: list[HookInvocationContext] = []
    builtin = BuiltinHookExecutor()
    builtin.register(
        "bound-tool",
        lambda invocation: calls.append(invocation) or HookResult(),
    )
    hooks = service(state, builtin)
    record = await hooks.register(
        manifest(
            "hook_bound_tool",
            "tool.before_execute",
            "bound-tool",
            kind="validator",
        )
    )
    invocation = context(workspace.id, tool="task.list", tool_call_count=1)

    with hooks.skill_hook_bindings(workspace.id, (record.id,)):
        await hooks.dispatch(LifecyclePoint.TOOL_BEFORE_EXECUTE, invocation)
        await hooks.dispatch(LifecyclePoint.TOOL_BEFORE_EXECUTE, invocation)

    assert len(calls) == 2
    assert all(call.payload["skill_binding_selected"] is True for call in calls)
    assert all(call.payload["skill_binding_id"] == record.id for call in calls)


@pytest.mark.asyncio
async def test_timeout_and_langchain_adapter_preserve_harness_contract(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("adapter", "/tmp/hook-adapter")
    builtin = BuiltinHookExecutor()

    async def slow(_: HookInvocationContext) -> HookResult:
        await asyncio.sleep(0.05)
        return HookResult()

    builtin.register("slow", slow)
    hooks = service(state, builtin)
    await hooks.register(
        manifest(
            "hook_slow",
            "tool.before_execute",
            "slow",
            timeout_ms=1,
            failure="fail_closed",
        )
    )

    result = await LangChainHookAdapter(hooks).before_tool(context(workspace.id))

    assert result.decision == "deny"
    assert hooks.repository.list_invocations(workspace_id=workspace.id)[0].state == "failed"


@pytest.mark.asyncio
async def test_event_after_append_is_observer_only_and_recursion_protected(
    state: AppState,
) -> None:
    workspace = state.store.create_workspace("events", "/tmp/hook-events")
    hooks = service(state, BuiltinHookExecutor())
    result = await hooks.dispatch(
        LifecyclePoint.EVENT_AFTER_APPEND,
        context(workspace.id),
        recursion_depth=1,
    )
    assert result.annotations == {"recursion_protected": True}

    value = manifest("hook_event", "event.after_append", "noop", kind="validator")
    with pytest.raises(InvalidDefinition):
        await hooks.register(value)


@pytest.mark.asyncio
async def test_hook_status_is_optimistically_versioned(state: AppState) -> None:
    state.store.create_workspace("status", "/tmp/hook-status")
    builtin = BuiltinHookExecutor()
    builtin.register("noop", lambda _: HookResult())
    hooks = service(state, builtin)
    created = await hooks.register(manifest("hook_status", "run.after_finish", "noop"))

    disabled = await hooks.set_status(
        created.id, HookStatus.DISABLED, expected_revision=created.revision
    )

    assert disabled.status is HookStatus.DISABLED
    assert disabled.revision == created.revision + 1

    with pytest.raises(Conflict, match="updated concurrently"):
        await hooks.set_status(
            created.id,
            HookStatus.ENABLED,
            expected_revision=created.revision,
        )
    next_version = manifest(created.id, "run.after_finish", "noop")
    next_version["version"] = "2.0.0"
    with pytest.raises(Conflict, match="updated concurrently"):
        await hooks.add_version(
            created.id,
            next_version,
            expected_revision=created.revision,
        )


def test_hook_routes_are_part_of_the_application_contract() -> None:
    from punty.api.app import create_app

    document = create_app().openapi()
    paths = document["paths"]
    assert "/api/v1/hooks" in paths
    assert "/api/v1/hooks/{hook_id}/versions" in paths
    assert "/api/v1/hooks/{hook_id}/test" in paths
    assert "/api/v1/hooks/simulate" in paths
    version_parameters = paths["/api/v1/hooks/{hook_id}/versions"]["post"]["parameters"]
    expected_revision = next(
        item for item in version_parameters if item["name"] == "expected_revision"
    )
    assert expected_revision["required"] is True
    assert expected_revision["schema"]["minimum"] == 1
    state_schema = document["components"]["schemas"]["HookStateChangeRequest"]
    assert "expected_revision" in state_schema["required"]
    assert state_schema["properties"]["expected_revision"]["minimum"] == 1


def test_hook_mutation_routes_reject_missing_revision_before_service(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def service_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Hook service must not run without expected_revision")

    def compiler_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Hook compiler must not parse a blind mutation")

    monkeypatch.setattr(state.hooks, "add_version", service_must_not_run)
    monkeypatch.setattr(state.hooks, "set_status", service_must_not_run)
    monkeypatch.setattr(state.hooks.compiler, "compile", compiler_must_not_run)
    app = FastAPI()
    app.state.harness = state
    from punty.api.routers.hooks import router as hooks_router

    app.include_router(hooks_router)
    headers = {"Idempotency-Key": "definition-cas"}
    requests = [
        (
            "POST",
            "/api/v1/hooks/hook_missing/versions",
            manifest("hook_missing", "run.after_finish", "noop"),
        ),
        ("POST", "/api/v1/hooks/hook_missing/enable", {}),
        ("POST", "/api/v1/hooks/hook_missing/disable", {}),
        ("DELETE", "/api/v1/hooks/hook_missing", {}),
    ]

    with TestClient(app) as client:
        for method, path, body in requests:
            response = client.request(method, path, json=body, headers=headers)
            assert response.status_code == 422
            assert any(
                item.get("loc", [])[-1:] == ["expected_revision"]
                for item in response.json()["detail"]
            )
