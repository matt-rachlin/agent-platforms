from __future__ import annotations

import json
from typing import Any

import pytest

from punty.domain import (
    ApprovalAuthoritySummary,
    ApprovalDecision,
    ApprovalIntent,
    ApprovalResource,
    ApprovalState,
    ApprovalTarget,
    approval_request_sha256,
    approval_requested_event_payload,
)
from punty.errors import Conflict, PolicyDenied
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.policy.models import GrantSet
from punty.runtime.demo import (
    _require_demo_approval_intent,
    demo_approval_continuation_id,
)
from punty.runtime.graph_runtime import (
    _require_graph_approval_intent,
    graph_approval_continuation_id,
)
from punty.skills.composition import _skill_selector_text
from punty.skills.models import (
    SkillConsentProjection,
    SkillInvocationState,
)
from punty.tools.broker import (
    _compile_tool_approval_target,
    _require_safe_display_text,
)
from punty.tools.models import (
    ToolConsentProjection,
    ToolManifest,
    ToolRequest,
)


def _authority(side_effect: str = "read_only") -> ApprovalAuthoritySummary:
    return ApprovalAuthoritySummary(
        tools=("workspace.read",),
        max_side_effect=side_effect,  # type: ignore[arg-type]
        allow_network=False,
        readable_scopes=("workspace:**",),
        writable_scopes=() if side_effect == "read_only" else ("workspace:**",),
        connection_refs=(),
        network_scope="deny",
    )


def _intent(
    *,
    producer: str,
    workspace_id: str,
    run_id: str,
    continuation_id: str,
    request_value: Any,
) -> ApprovalIntent:
    if producer == "tool_broker":
        return ApprovalIntent(
            producer="tool_broker",
            kind="tool_execution",
            continuation_kind="tool",
            continuation_id=continuation_id,
            actor_type="agent",
            actor_id="agent_test",
            workspace_id=workspace_id,
            run_id=run_id,
            agent_instance_id="agent_test",
            action="tool.execute",
            resource=ApprovalResource(
                type="tool",
                id="workspace.write",
                name="Workspace write",
                version="1.0.0",
                operation="tool.execute",
                side_effect="workspace_write",
                authority_class="write",
                invocation_id=continuation_id,
                affected_target=ApprovalTarget(
                    type="workspace_path",
                    id="reports/output.txt",
                    label="Workspace path",
                    selector_sha256=approval_request_sha256({"path": "reports/output.txt"}),
                ),
                authority=_authority("workspace_write"),
            ),
            request_sha256=approval_request_sha256(
                {"producer": producer, "request": request_value}
            ),
        )
    if producer == "skill_platform":
        return ApprovalIntent(
            producer="skill_platform",
            kind="skill_invocation",
            continuation_kind="skill",
            continuation_id=continuation_id,
            actor_type="agent",
            actor_id="agent_test",
            workspace_id=workspace_id,
            run_id=run_id,
            action="skill.execute",
            resource=ApprovalResource(
                type="skill_version",
                id="skill_test@1.0.0",
                name="Test Skill",
                version="1.0.0",
                operation="skill.execute",
                side_effect="read_only",
                authority_class="operator_review",
                invocation_id=continuation_id,
                arguments_sha256=approval_request_sha256(request_value),
                authority=_authority(),
            ),
            request_sha256=approval_request_sha256(
                {"producer": producer, "request": request_value}
            ),
        )
    runtime_producer = "demo_runtime" if producer == "demo_runtime" else "graph_runtime"
    return ApprovalIntent(
        producer=runtime_producer,
        kind="runtime_review",
        continuation_kind="runtime",
        continuation_id=continuation_id,
        actor_type="system",
        actor_id="runtime_test",
        workspace_id=workspace_id,
        run_id=run_id,
        action="runtime.continue",
        resource=ApprovalResource(
            type="run",
            id=run_id,
            name="Test run",
            operation="runtime.continue",
            side_effect="runtime_state_transition",
            authority_class="single_runtime_continuation",
        ),
        request_sha256=approval_request_sha256({"producer": producer, "request": request_value}),
    )


async def _create_approval_with_event(state: Any, intent: ApprovalIntent) -> Any:
    with state.store.unit_of_work():
        approval = state.store.create_approval(
            intent.workspace_id,
            intent.run_id,
            intent.kind,
            "Review one exact continuation",
            "Authorize or deny only the immutable continuation described below.",
            intent.model_dump(mode="json"),
            continuation_kind=intent.continuation_kind,
            continuation_id=intent.continuation_id,
        )
        event = state.journal.append_sync(
            EventAppend(
                event_kind="approval.requested",
                workspace_id=intent.workspace_id,
                run_id=intent.run_id,
                aggregate=AggregateRef(type="approval", id=approval.id),
                actor=Actor(type="system", id=intent.producer),
                payload=approval_requested_event_payload(approval, intent),
                correlation_id=f"corr_{approval.id}",
            )
        )
    await state.journal.hub.publish(event)
    return approval


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "producer",
    ["tool_broker", "skill_platform", "demo_runtime", "graph_runtime"],
)
async def test_bounded_approval_intent_and_requested_event_never_store_raw_request(
    state: Any,
    producer: str,
) -> None:
    sentinel = "APPROVAL_RAW_ARGUMENT_SENTINEL_8e5273"
    workspace = state.store.create_workspace(f"approval {producer}", f"/tmp/approval-{producer}")
    run = state.store.create_run(
        workspace.id,
        f"approval {producer}",
        "root-architect",
        "logical/general",
        1.0,
    )
    continuation_id = f"{producer}:continuation:{run.id}"
    intent = _intent(
        producer=producer,
        workspace_id=workspace.id,
        run_id=run.id,
        continuation_id=continuation_id,
        request_value={"arguments": {"payload": sentinel}},
    )
    approval = await _create_approval_with_event(state, intent)

    persisted = state.store.get_approval(approval.id)
    requested = next(
        event
        for event in state.store.list_events(run.id, limit=100)
        if event.event_kind == "approval.requested"
    )
    assert sentinel not in json.dumps(persisted.details, sort_keys=True)
    assert sentinel not in json.dumps(requested.payload, sort_keys=True)
    assert persisted.details == intent.model_dump(mode="json")
    assert requested.payload["request_sha256"] == intent.request_sha256


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation_kind", ["skill", "runtime"])
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_decision_outbox_recovers_after_crash_before_dispatch(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
    continuation_kind: str,
    decision: str,
) -> None:
    sentinel_comment = "OPERATOR_COMMENT_SENTINEL_42f925"
    workspace = state.store.create_workspace(
        f"{continuation_kind} outbox", f"/tmp/{continuation_kind}-outbox"
    )
    run = state.store.create_run(
        workspace.id,
        f"{continuation_kind} outbox",
        "root-architect",
        "logical/general",
        1.0,
    )
    producer = "skill_platform" if continuation_kind == "skill" else "demo_runtime"
    continuation_id = f"{continuation_kind}:restart:{run.id}:{decision}"
    intent = _intent(
        producer=producer,
        workspace_id=workspace.id,
        run_id=run.id,
        continuation_id=continuation_id,
        request_value={"bounded": True},
    )
    approval = await _create_approval_with_event(state, intent)
    durable_dispatch = state.control.dispatch_approval_continuation

    async def crash_after_decision(_approval_id: str) -> Any:
        raise RuntimeError("simulated process death before dispatch")

    monkeypatch.setattr(state.control, "dispatch_approval_continuation", crash_after_decision)
    with pytest.raises(RuntimeError, match="simulated process death"):
        await state.control.decide_approval(
            approval.id,
            ApprovalDecision(
                decision=decision,  # type: ignore[arg-type]
                comment=sentinel_comment,
                scope="once",
            ),
        )

    decided = state.store.get_approval(approval.id)
    assert decided.state is (
        ApprovalState.APPROVED if decision == "approve" else ApprovalState.DENIED
    )
    assert decided.decision_comment == sentinel_comment
    assert decided.decision_scope == "once"
    assert decided.continuation_dispatch_state == "pending"
    decided_events = [
        event
        for event in state.store.list_events(run.id, limit=100)
        if event.event_kind == "approval.decided"
    ]
    assert len(decided_events) == 1
    assert sentinel_comment not in json.dumps(decided_events[0].payload, sort_keys=True)
    assert "details" not in decided_events[0].payload

    dispatched: list[str] = []

    async def handler(approval_id: str) -> None:
        dispatched.append(approval_id)

    state.control.bind_approval_continuation(continuation_kind, handler)
    monkeypatch.setattr(
        state.control,
        "dispatch_approval_continuation",
        durable_dispatch,
    )
    await state.control.recover_approval_continuations()
    await state.control.recover_approval_continuations()

    assert dispatched == [approval.id]
    recovered = state.store.get_approval(approval.id)
    assert recovered.continuation_dispatch_state == "dispatched"
    assert recovered.continuation_attempt_count == 1
    assert recovered.continuation_dispatched_at is not None


@pytest.mark.asyncio
async def test_non_once_approve_scope_is_rejected_before_commit(state: Any) -> None:
    workspace = state.store.create_workspace("scope", "/tmp/approval-scope")
    run = state.store.create_run(workspace.id, "scope", "root-architect", "logical/general", 1.0)
    intent = _intent(
        producer="demo_runtime",
        workspace_id=workspace.id,
        run_id=run.id,
        continuation_id=demo_approval_continuation_id(run.id),
        request_value={"scope": "once"},
    )
    approval = await _create_approval_with_event(state, intent)

    for scope in ("run", "workspace"):
        with pytest.raises(PolicyDenied, match="once"):
            await state.control.decide_approval(
                approval.id,
                ApprovalDecision(decision="approve", scope=scope),  # type: ignore[arg-type]
            )
        assert state.store.get_approval(approval.id).state is ApprovalState.PENDING
        with pytest.raises(PolicyDenied, match="only one exact continuation"):
            state.store.decide_approval(approval.id, True, None, scope)
        assert state.store.get_approval(approval.id).state is ApprovalState.PENDING


def test_runtime_approval_owners_cannot_alias_same_kind(state: Any) -> None:
    workspace = state.store.create_workspace("alias", "/tmp/approval-alias")
    run = state.store.create_run(workspace.id, "alias", "root-architect", "logical/general", 1.0)
    demo_id = demo_approval_continuation_id(run.id)
    graph_id = graph_approval_continuation_id(run.id)
    assert demo_id and graph_id and demo_id != graph_id
    demo_intent = _intent(
        producer="demo_runtime",
        workspace_id=workspace.id,
        run_id=run.id,
        continuation_id=demo_id,
        request_value={"runtime": "demo"},
    )
    graph_intent = _intent(
        producer="graph_runtime",
        workspace_id=workspace.id,
        run_id=run.id,
        continuation_id=graph_id,
        request_value={"runtime": "graph"},
    )
    demo = state.store.create_approval(
        workspace.id,
        run.id,
        demo_intent.kind,
        "Demo",
        "Demo continuation",
        demo_intent.model_dump(mode="json"),
        continuation_kind="runtime",
        continuation_id=demo_id,
    )
    graph = state.store.create_approval(
        workspace.id,
        run.id,
        graph_intent.kind,
        "Graph",
        "Graph continuation",
        graph_intent.model_dump(mode="json"),
        continuation_kind="runtime",
        continuation_id=graph_id,
    )

    assert _require_demo_approval_intent(demo, run.id).producer == "demo_runtime"
    assert _require_graph_approval_intent(graph, run.id).producer == "graph_runtime"
    with pytest.raises(Conflict, match="exact Demo continuation"):
        _require_demo_approval_intent(graph, run.id)
    with pytest.raises(Conflict, match="exact Graph continuation"):
        _require_graph_approval_intent(demo, run.id)


@pytest.mark.parametrize(
    ("target_type", "selector", "value", "side_effect"),
    [
        ("workspace_path", "path", "reports/output.txt", "workspace_write"),
        (
            "external_destination",
            "destination",
            "https://api.example.test/v1/items",
            "external_write",
        ),
        ("external_account", "connection_id", "connection_reviewed", "credentialed_action"),
        ("external_entity", "resource_id", "record_123", "destructive"),
        ("command", "argv.0", "pytest", "host_control"),
    ],
)
def test_tool_consent_projection_covers_affected_target_classes(
    target_type: str,
    selector: str,
    value: str,
    side_effect: str,
) -> None:
    arguments: dict[str, Any] = (
        {"argv": [value, "-q"]} if selector == "argv.0" else {selector: value}
    )
    manifest = ToolManifest(
        name="approval.target-test",
        version="1.0.0",
        title="Target test",
        description="Validate one declared target projection.",
        source="test-package",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        execution_backend="in_process",
        side_effect=side_effect,  # type: ignore[arg-type]
        idempotency="unknown",
        retry_safe=False,
        timeout_seconds=30,
        package_id="toolpkg_test",
        consent_projection=ToolConsentProjection(
            target_type=target_type,  # type: ignore[arg-type]
            selector_paths=(selector,),
            target_label="Affected target",
            review_summary="Review the exact affected target before authorization.",
        ),
    )
    request = ToolRequest(
        tool_call_id="toolcall_target_test",
        workspace_id="ws_target_test",
        run_id="run_target_test",
        agent_instance_id="agent_target_test",
        tool_name=manifest.name,
        arguments=arguments,
        correlation_id="corr_target_test",
    )

    target, summary = _compile_tool_approval_target(manifest, request)

    assert target.type == target_type
    assert value in target.id
    assert target.selector_sha256
    assert "affected target" in summary


def test_consent_selector_values_fail_closed_on_known_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "CONSENT_SELECTOR_SECRET_31ed92"
    monkeypatch.setenv("CONSENT_SELECTOR_API_TOKEN", secret)
    manifest = ToolManifest(
        name="approval.secret-target",
        version="1.0.0",
        title="Secret target",
        description="A secret must never qualify as consent evidence.",
        source="test-package",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        execution_backend="in_process",
        side_effect="credentialed_action",
        idempotency="unknown",
        retry_safe=False,
        timeout_seconds=30,
        package_id="toolpkg_secret",
        consent_projection=ToolConsentProjection(
            target_type="external_destination",
            selector_paths=("destination",),
            target_label="Destination",
            review_summary="Review the destination.",
        ),
    )
    request = ToolRequest(
        tool_call_id="toolcall_secret_target",
        workspace_id="ws_secret_target",
        run_id="run_secret_target",
        agent_instance_id="agent_secret_target",
        tool_name=manifest.name,
        arguments={"destination": secret},
        correlation_id="corr_secret_target",
    )

    with pytest.raises(PolicyDenied, match="credential material"):
        _compile_tool_approval_target(manifest, request)
    with pytest.raises(PolicyDenied, match="credential material"):
        _skill_selector_text(secret, "destination")

    unsafe_label = manifest.model_copy(
        update={
            "consent_projection": manifest.consent_projection.model_copy(
                update={"target_label": secret}
            )
            if manifest.consent_projection is not None
            else None
        }
    )
    safe_request = request.model_copy(
        update={"arguments": {"destination": "https://safe.example.test"}}
    )
    with pytest.raises(PolicyDenied, match="target label.*credential material"):
        _compile_tool_approval_target(unsafe_label, safe_request)

    with pytest.raises(PolicyDenied, match="approval title.*credential material"):
        _require_safe_display_text(secret, label="Tool approval title")


def test_dynamic_tool_without_declared_consent_projection_cannot_use_fallback() -> None:
    manifest = ToolManifest(
        name="approval.no-projection",
        version="1.0.0",
        title="No projection",
        description="Dynamic packages must declare reviewed selectors.",
        source="operator-package",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        execution_backend="in_process",
        side_effect="external_write",
        idempotency="unknown",
        retry_safe=False,
        timeout_seconds=30,
        package_id="toolpkg_unreviewed",
    )
    request = ToolRequest(
        tool_call_id="toolcall_no_projection",
        workspace_id="ws_no_projection",
        run_id="run_no_projection",
        agent_instance_id="agent_no_projection",
        tool_name=manifest.name,
        arguments={"connection_id": "connection_should_not_fallback"},
        correlation_id="corr_no_projection",
    )

    with pytest.raises(PolicyDenied, match="no complete safe consent target"):
        _compile_tool_approval_target(manifest, request)


@pytest.mark.asyncio
async def test_skill_approval_request_and_binding_roll_back_together(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("skill atomic", "/tmp/skill-atomic")
    run = state.store.create_run(
        workspace.id, "skill atomic", "root-architect", "logical/general", 1.0
    )
    repository = state.skill_platform.invocations.repository
    entry = repository.get_catalog_entry("skill_system_test")
    projection = SkillConsentProjection(
        target_type="workspace",
        context="workspace",
        target_label="Active workspace",
        review_summary="Review the bounded active workspace Skill authority.",
    )
    manifest = entry.version.manifest.model_copy(update={"consent_projection": projection})
    compiled = entry.version.compiled.model_copy(update={"manifest": manifest})
    version = entry.version.model_copy(update={"manifest": manifest, "compiled": compiled})
    entry = entry.model_copy(update={"version": version})
    invocation = repository.create_invocation(
        skill_id=entry.definition.id,
        skill_version_id=entry.version.id,
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=None,
        state=SkillInvocationState.VALIDATED,
        arguments={"pattern": "focused"},
        effective_capabilities={},
        approval_id=None,
        correlation_id="corr_skill_atomic",
    )
    original_append = state.journal.append_sync

    def crash_on_requested(event: EventAppend) -> Any:
        if event.event_kind == "approval.requested":
            raise RuntimeError("simulated crash in approval request transaction")
        return original_append(event)

    monkeypatch.setattr(state.journal, "append_sync", crash_on_requested)
    requester = state.skill_platform.invocations.approval_requester
    request_and_bind = requester.request_and_bind
    with pytest.raises(RuntimeError, match="simulated crash"):
        await request_and_bind(
            invocation,
            entry,
            GrantSet(
                tools={"workspace.read", "test.run"},
                max_side_effect="workspace_write",
                readable_paths={"workspace:**"},
                writable_paths={"workspace:**"},
            ),
            "operator_review",
            actor=Actor(type="operator", id="user_local"),
            trusted=True,
            policy_reason="operator review required",
        )

    current = repository.get_invocation(invocation.id)
    assert current.state is SkillInvocationState.VALIDATED
    assert current.approval_id is None
    assert state.store.list_approvals(run_id=run.id) == []


@pytest.mark.asyncio
async def test_running_skill_recovery_quarantines_without_replay(state: Any) -> None:
    workspace = state.store.create_workspace("skill crash", "/tmp/skill-crash")
    run = state.store.create_run(
        workspace.id, "skill crash", "root-architect", "logical/general", 1.0
    )
    repository = state.skill_platform.invocations.repository
    entry = repository.get_catalog_entry("skill_system_test")
    approval_id = "approval_skill_running_crash"
    invocation = repository.create_invocation(
        skill_id=entry.definition.id,
        skill_version_id=entry.version.id,
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=None,
        state=SkillInvocationState.RUNNING,
        arguments={"changed": True},
        effective_capabilities=GrantSet(
            tools={"workspace.read", "test.run"},
            max_side_effect="workspace_write",
            readable_paths={"workspace:**"},
            writable_paths={"workspace:**"},
        ).model_dump(mode="json"),
        approval_id=None,
        correlation_id="corr_skill_running_crash",
    )
    intent = ApprovalIntent(
        producer="skill_platform",
        kind="skill_invocation",
        continuation_kind="skill",
        continuation_id=invocation.id,
        actor_type="operator",
        actor_id="user_local",
        workspace_id=workspace.id,
        run_id=run.id,
        action="skill.execute",
        resource=ApprovalResource(
            type="skill_version",
            id=entry.version.id,
            name=entry.definition.title,
            version=entry.version.semantic_version,
            operation="skill.execute",
            side_effect="workspace_write",
            authority_class="operator_review",
            invocation_id=invocation.id,
            arguments_sha256=approval_request_sha256(invocation.arguments),
            affected_target=ApprovalTarget(
                type="workspace",
                id=workspace.id,
                label="Active workspace",
                selector_sha256=approval_request_sha256({"workspace": workspace.id}),
            ),
            authority=_authority("workspace_write"),
        ),
        request_sha256=approval_request_sha256(
            {"invocation_id": invocation.id, "arguments": invocation.arguments}
        ),
    )
    state.store.create_approval(
        workspace.id,
        run.id,
        "skill_invocation",
        "Resume Skill",
        "Resume one exact Skill invocation.",
        intent.model_dump(mode="json"),
        approval_id=approval_id,
        continuation_kind="skill",
        continuation_id=invocation.id,
    )
    repository.transition_invocation(
        invocation.id,
        from_states={SkillInvocationState.RUNNING},
        to_state=SkillInvocationState.RUNNING,
        approval_id=approval_id,
    )
    state.store.decide_approval(approval_id, True, None, "once")

    failed = await state.skill_platform.resolve_approval(approval_id)
    repeated = await state.skill_platform.resolve_approval(approval_id)

    assert failed.state is SkillInvocationState.FAILED
    assert repeated.state is SkillInvocationState.FAILED
    assert "not replayed" in str(failed.error)
    failure_events = [
        event
        for event in state.store.list_events(run.id, limit=100)
        if event.event_kind == "skill.invocation_failed" and event.aggregate.id == invocation.id
    ]
    assert len(failure_events) == 1
    assert failure_events[0].payload["side_effect_replayed"] is False
