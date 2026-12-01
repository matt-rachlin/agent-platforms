from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from punty.domain import ApprovalIntent, WorkspaceState, WorkspaceTrustState
from punty.errors import Conflict, PolicyDenied
from punty.execution.models import ExecutionResult, ExecutionState
from punty.policy.models import GrantSet
from punty.skills.builtins import install_builtin_skills
from punty.skills.evaluation import (
    BrokeredSkillEvaluator,
    SkillEvaluationSuite,
    SkillEvaluationSuiteRegistry,
)
from punty.skills.execution import RuntimeSkillExecutor
from punty.skills.models import (
    SkillApiInvokeRequest,
    SkillCreateRequest,
    SkillEvaluationContext,
    SkillExecutionContext,
    SkillExecutionResult,
    SkillInvocationState,
    SkillPackagePayload,
    SkillReference,
    SkillResolveRequest,
)
from punty.skills.workflows import (
    BrokeredFocusedTestWorkflow,
    SkillWorkflowRegistry,
)


def _execution_result(
    *,
    status: ExecutionState = ExecutionState.SUCCEEDED,
    exit_code: int = 0,
) -> dict[str, Any]:
    return ExecutionResult(
        execution_id="exec_skill_test",
        tool_call_id="placeholder",
        status=status,
        exit_code=exit_code,
        stdout="..                                                                       [100%]\n2 passed in 0.05s",
        stderr="",
        started_at="2026-08-11T00:00:00Z",
        completed_at="2026-08-11T00:00:01Z",
        duration_ms=1000,
    ).model_dump(mode="json")


class RecordingBroker:
    def __init__(self, store: Any, result: dict[str, Any] | None = None) -> None:
        self.store = store
        self.registry = SimpleNamespace(
            get=lambda _name: SimpleNamespace(
                enabled=True,
                execution_backend="in_process",
            )
        )
        self.execution = SimpleNamespace(backends={})
        self.sandbox_backend = "podman"
        self.result = result or _execution_result()
        self.calls: list[tuple[Any, GrantSet]] = []

    async def invoke(self, request: Any, grants: GrantSet) -> dict[str, Any]:
        self.calls.append((request, grants))
        payload = dict(self.result)
        payload["tool_call_id"] = request.tool_call_id
        return {
            "decision": {
                "allowed": True,
                "requires_approval": False,
                "reason": "recording Tool Broker allowed exact fixture",
            },
            "result": payload,
        }


def _authority(state: Any) -> tuple[str, str, str]:
    workspace = state.store.create_workspace(
        "Brokered Skills",
        "/tmp/brokered-skills",
    )
    run = state.store.create_run(
        workspace.id,
        "Brokered Skills",
        "root",
        "logical/general",
        1.0,
    )
    definition = state.store.upsert_agent_definition(
        {
            "name": "brokered-skill-agent",
            "title": "Brokered Skill Agent",
            "description": "Exact authority fixture",
            "source": "test",
            "version": "1.0.0",
            "capabilities": {
                "tools": ["workspace.read", "test.run"],
                "maximum_side_effect": "workspace_write",
            },
            "workspace": {"network_profile": "deny"},
            "delegation": {"may_spawn": False, "max_children": 0},
        },
        "brokered-skill-agent-v1",
    )
    agent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        "brokered-skill-agent",
        "Brokered Skill Agent",
        "logical/general",
        {"workspace.read", "test.run"},
    )
    return workspace.id, run.id, agent.id


def _context(state: Any, *, invocation_id: str = "skillinv_brokered") -> SkillExecutionContext:
    workspace_id, run_id, agent_id = _authority(state)
    entry = state.skill_platform.registry.get("skill_system_test")
    return SkillExecutionContext(
        invocation_id=invocation_id,
        workspace_id=workspace_id,
        run_id=run_id,
        agent_instance_id=agent_id,
        compiled=entry.version.compiled,
        arguments={"changed": True, "pattern": "authority"},
        effective_grants=GrantSet(
            tools={"workspace.read", "test.run"},
            max_side_effect="workspace_write",
            readable_paths={"workspace:**"},
            writable_paths={"workspace:**"},
        ),
        correlation_id=f"corr_{invocation_id}",
    )


@pytest.mark.asyncio
async def test_brokered_workflow_is_exact_idempotent_and_persists_no_raw_output(
    state: Any,
) -> None:
    broker = RecordingBroker(state.store)
    workflow = BrokeredFocusedTestWorkflow(broker)
    context = _context(state)

    first = await workflow(context)
    second = await workflow(context)

    assert first == second
    assert first.value == {
        "status": "passed",
        "test_count": 2,
        "evidence_refs": [
            f"tool_call:{broker.calls[0][0].tool_call_id}",
            "execution:exec_skill_test",
        ],
    }
    assert len(broker.calls) == 1
    request, grants = broker.calls[0]
    assert request.tool_name == "test.run"
    assert request.arguments == {
        "max_failures": 1,
        "timeout_seconds": 300,
        "keyword": "authority",
    }
    assert grants == context.effective_grants
    reservation = state.store.get_idempotent_response(
        "skill.workflow:workflow://focused-test",
        context.invocation_id,
    )
    assert reservation is not None
    assert "stdout" not in str(reservation)
    assert "arguments" not in reservation["command"]

    changed = context.model_copy(update={"arguments": {"pattern": "different"}})
    with pytest.raises(Conflict, match="different input"):
        await workflow(changed)


@pytest.mark.asyncio
async def test_brokered_evaluation_accepts_only_declared_suite_and_reuses_evidence(
    state: Any,
) -> None:
    broker = RecordingBroker(state.store)
    suites = SkillEvaluationSuiteRegistry(
        [
            SkillEvaluationSuite(
                reference="eval://test-skill-v2",
                tool_name="test.run",
                arguments={"max_failures": 1, "timeout_seconds": 300},
            ),
            SkillEvaluationSuite(
                reference="eval://undeclared",
                tool_name="test.run",
                arguments={},
            ),
        ]
    )
    evaluator = BrokeredSkillEvaluator(broker, suites)
    entry = state.skill_platform.registry.get("skill_system_test")
    context = _context(state, invocation_id="skillinv_eval")
    authority = SkillEvaluationContext(
        workspace_id=context.workspace_id,
        run_id=context.run_id,
        agent_instance_id=context.agent_instance_id,
        correlation_id="corr_brokered_evaluation",
        effective_grants=context.effective_grants,
    )

    first = await evaluator(entry, None, authority)
    second = await evaluator(entry, "eval://test-skill-v2", authority)

    assert first == second
    assert first.status.value == "passed"
    assert first.result["test_count"] == 2
    assert first.evidence_refs[1] == "execution:exec_skill_test"
    assert len(broker.calls) == 1
    assert "stdout" not in first.result
    with pytest.raises(PolicyDenied, match="not declared"):
        await evaluator(
            entry,
            "eval://undeclared",
            authority.model_copy(update={"correlation_id": "corr_undeclared_evaluation"}),
        )
    assert len(broker.calls) == 1


@pytest.mark.asyncio
async def test_builtin_test_skill_is_versioned_and_truthfully_unavailable_without_sandbox(
    state: Any,
) -> None:
    workspace_id, _run_id, _agent_id = _authority(state)
    entry = state.skill_platform.registry.get("skill_system_test")

    assert entry.definition.id == "skill_system_test"
    assert entry.version.semantic_version == "2.0.1"
    assert entry.version.manifest.execution.workflow_ref == "workflow://focused-test"
    install_builtin_skills(
        state.skill_platform.registry.repository,
        state.skill_platform.registry.compiler,
    )
    assert len(state.skill_platform.registry.repository.list_versions("skill_system_test")) == 1

    summary = next(
        item
        for item in state.skill_platform.list_skills(workspace_id, None, None)
        if item.definition.id == "skill_system_test"
    )
    assert summary.available is False
    assert "test.run" in str(summary.unavailable_reason)
    resolution = await state.skill_platform.resolve(
        SkillResolveRequest(workspace_id=workspace_id, command_text="/test --changed")
    )
    assert resolution.selected is not None
    assert resolution.selected.entry.version.id == entry.version.id
    assert "test.run" in " ".join(resolution.unavailable_reasons)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state_value", "trust_value", "message"),
    [
        (WorkspaceState.ARCHIVED, WorkspaceTrustState.TRUSTED, "archived"),
        (WorkspaceState.ACTIVE, WorkspaceTrustState.BLOCKED, "current workspace trust"),
    ],
)
async def test_archived_or_revoked_workspace_keeps_only_metadata_catalog(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
    state_value: WorkspaceState,
    trust_value: WorkspaceTrustState,
    message: str,
) -> None:
    workspace_id, _run_id, _agent_id = _authority(state)
    if state_value is WorkspaceState.ARCHIVED:
        state.store.update_workspace(workspace_id, state=state_value)
    if trust_value is WorkspaceTrustState.BLOCKED:
        state.store.update_workspace_trust(
            workspace_id,
            trust_value,
            {"reason": "operator revoked Skills authority"},
        )

    def forbid_compiled_catalog(**_kwargs: Any) -> Any:
        raise AssertionError("revoked catalog loaded compiled Skill content")

    monkeypatch.setattr(
        state.skill_platform.registry.repository,
        "list_catalog",
        forbid_compiled_catalog,
    )

    summaries = state.skill_platform.list_skills(workspace_id, None, None)
    builtin = next(item for item in summaries if item.definition.id == "skill_system_test")
    assert builtin.available is False
    assert message in str(builtin.unavailable_reason)
    with pytest.raises(PolicyDenied, match=message):
        await state.skill_platform.resolve(
            SkillResolveRequest(workspace_id=workspace_id, command_text="/test")
        )
    with pytest.raises(PolicyDenied, match=message):
        state.skill_platform.get_skill("skill_system_test", workspace_id, None)
    with pytest.raises(PolicyDenied, match=message):
        await state.skill_platform.create_skill(
            SkillCreateRequest(
                workspace_id=workspace_id,
                package=SkillPackagePayload(
                    manifest=dict(
                        state.skill_platform.registry.get(
                            "skill_system_test"
                        ).version.manifest.model_dump(mode="json"),
                        skill_id="skill_other_test",
                        name="other-test",
                        command="other-test",
                        version="1.0.0",
                    ),
                    files={"instructions.md": "inert"},
                ),
            )
        )


@pytest.mark.asyncio
async def test_workflow_rechecks_trust_after_context_was_built(state: Any) -> None:
    called: list[str] = []

    async def handler(context: SkillExecutionContext) -> SkillExecutionResult:
        called.append(context.invocation_id)
        return SkillExecutionResult(
            value={"status": "passed", "test_count": 0, "evidence_refs": []}
        )

    registry = SkillWorkflowRegistry()
    registry.register("workflow://focused-test", handler)
    executor = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=state.runtime,
        factory=state.agent_factory,
        agents=state.agent_registry,
        workflows=registry,
    )
    context = _context(state, invocation_id="skillinv_revoked_workflow")
    state.store.update_workspace_trust(
        context.workspace_id,
        WorkspaceTrustState.BLOCKED,
        {"reason": "revoked before workflow dispatch"},
    )

    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await executor.execute_workflow(context)
    assert called == []


@pytest.mark.asyncio
async def test_skill_approval_resume_rechecks_current_workspace_authority(
    state: Any,
) -> None:
    workspace_id, run_id, agent_id = _authority(state)
    package = SkillPackagePayload(
        manifest={
            "schema_version": 1,
            "skill_id": "skill_resume_authority",
            "name": "resume-authority",
            "title": "Resume authority",
            "description": "Prove approval cannot outlive workspace trust.",
            "version": "1.0.0",
            "command": "resume-authority",
            "scope": "system",
            "owner": "punty",
            "status": "enabled",
            "execution": {"mode": "inline"},
            "instructions": {"entrypoint": "instructions.md"},
            "capability_policy": {
                "required": ["workspace.read"],
                "maximum_side_effect": "read_only",
                "allow_network": False,
                "readable_paths": ["workspace:**"],
                "approval_class": "operator-review",
            },
            "arguments_schema": {"type": "object", "additionalProperties": False},
            "result_schema": {
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
            "provenance": {"source": "test"},
        },
        files={"instructions.md": "Return a bounded structured result."},
    )
    entry = await state.skill_platform.create_skill(
        SkillCreateRequest(workspace_id=workspace_id, package=package)
    )
    invocation = await state.skill_platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace_id,
            run_id=run_id,
            agent_instance_id=agent_id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    assert invocation.state is SkillInvocationState.APPROVAL_REQUIRED
    assert invocation.approval_id is not None
    approval = state.store.get_approval(invocation.approval_id)
    assert "arguments" not in approval.details
    intent = ApprovalIntent.model_validate(approval.details)
    assert intent.producer == "skill_platform"
    assert intent.continuation_kind == "skill"
    assert intent.continuation_id == invocation.id
    assert intent.resource.invocation_id == invocation.id
    assert intent.resource.arguments_sha256 is not None
    assert intent.resource.authority is not None
    assert intent.resource.authority.max_side_effect == "read_only"
    state.store.update_workspace_trust(
        workspace_id,
        WorkspaceTrustState.BLOCKED,
        {"reason": "revoked while Skill approval was pending"},
    )
    state.store.decide_approval(
        invocation.approval_id,
        True,
        "approved after revocation",
        "once",
    )

    dispatched = await state.control.dispatch_approval_continuation(invocation.approval_id)
    terminal = state.skill_platform.invocations.repository.get_invocation(invocation.id)

    assert dispatched.continuation_dispatch_state == "dispatched"
    assert terminal.state is SkillInvocationState.DENIED
    assert terminal.error == "Skill approval continuation is no longer authorized"
    assert not any(
        event.event_kind == "skill.invocation_started" and event.aggregate.id == invocation.id
        for event in state.store.list_events(run_id, limit=1_000)
    )
