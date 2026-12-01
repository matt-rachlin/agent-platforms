from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from punty.api.app import create_app
from punty.api.routers.core import decide_approval
from punty.app_state import AppState
from punty.domain import (
    AgentState,
    ApprovalAuthoritySummary,
    ApprovalDecision,
    ApprovalIntent,
    ApprovalResource,
    ApprovalState,
    RunState,
    WorkspaceState,
    WorkspaceTrustState,
    approval_request_sha256,
)
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.policy.models import GrantSet
from punty.skills.capabilities import authorize_skill
from punty.skills.compiler import SkillCompiler
from punty.skills.evaluation import SkillEvaluationService
from punty.skills.eventing import SkillEventEmitter
from punty.skills.invocation import (
    DelegateSkillAdapter,
    InlineSkillAdapter,
    SkillInvocationService,
    WorkflowSkillAdapter,
)
from punty.skills.models import (
    SkillApiInvokeRequest,
    SkillCreateRequest,
    SkillEvaluationResult,
    SkillEvaluationStatus,
    SkillExecutionMode,
    SkillExecutionResult,
    SkillInvocationState,
    SkillPackagePayload,
    SkillReference,
    SkillResolveContext,
    SkillScope,
    SkillTestRequest,
    SkillVersionCreateRequest,
)
from punty.skills.platform import SkillPlatform
from punty.skills.registry import SkillRegistry
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver

SENTINEL = "SKILL_QA_SECRET_7bb4341f"


def _package(
    *,
    version: str = "1.0.0",
    scope: SkillScope = SkillScope.SYSTEM,
    owner: str = "punty",
    approval_class: str = "none",
    required: list[str] | None = None,
    instructions: str = "version one instructions",
) -> SkillPackagePayload:
    return SkillPackagePayload(
        manifest={
            "schema_version": 1,
            "name": "authority-review",
            "title": "Authority review",
            "description": "Exercise the Skills authority boundary.",
            "version": version,
            "command": "authority-review",
            "aliases": ["authority-check"],
            "namespace": scope.value,
            "scope": scope.value,
            "owner": owner,
            "status": "enabled",
            "execution": {"mode": "inline"},
            "instructions": {"entrypoint": "instructions.md"},
            "capability_policy": {
                "required": required or ["workspace.read"],
                "maximum_side_effect": "read_only",
                "allow_network": False,
                "readable_paths": ["workspace:**"],
                "approval_class": approval_class,
            },
            "arguments_schema": {"type": "object", "additionalProperties": True},
            "result_schema": {
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
            "provenance": {"source": "authority-qa"},
        },
        files={"instructions.md": instructions},
    )


class _ApprovalRequester:
    def __init__(self, store: Any) -> None:
        self.store = store

    async def request(
        self,
        invocation: Any,
        entry: Any,
        effective_grants: GrantSet,
        approval_class: str,
    ) -> str:
        intent = ApprovalIntent(
            producer="skill_platform",
            kind="skill_invocation",
            continuation_kind="skill",
            continuation_id=invocation.id,
            actor_type="operator",
            actor_id="user_local",
            workspace_id=invocation.workspace_id,
            run_id=invocation.run_id,
            agent_instance_id=invocation.agent_instance_id,
            action="skill.invoke",
            resource=ApprovalResource(
                type="skill_version",
                id=entry.version.id,
                name=f"/{entry.version.command}",
                version=entry.version.semantic_version,
                operation="skill.invoke",
                side_effect="read_only",
                authority_class=approval_class,
                invocation_id=invocation.id,
                arguments_sha256=approval_request_sha256(invocation.arguments),
                authority=ApprovalAuthoritySummary(
                    tools=tuple(sorted(effective_grants.tools)),
                    max_side_effect="read_only",
                    allow_network=effective_grants.allow_network,
                    readable_scopes=tuple(sorted(effective_grants.readable_paths)),
                    writable_scopes=tuple(sorted(effective_grants.writable_paths)),
                    connection_refs=tuple(sorted(effective_grants.connection_ids)),
                    network_scope="allowed" if effective_grants.allow_network else "deny",
                ),
            ),
            request_sha256=approval_request_sha256({"skill_invocation_id": invocation.id}),
        )
        return str(
            self.store.create_approval(
                invocation.workspace_id,
                invocation.run_id,
                "skill_invocation",
                "Approve Skill invocation",
                "Review the exact immutable Skill version.",
                intent.model_dump(mode="json"),
                continuation_kind="skill",
                continuation_id=invocation.id,
            ).id
        )


def _grants(*tools: str) -> GrantSet:
    return GrantSet(tools=set(tools), readable_paths={"workspace:**"})


def _platform(
    state: Any,
    handler: Callable[[Any], SkillExecutionResult | Awaitable[SkillExecutionResult]],
    *,
    approvals: bool = False,
) -> SkillPlatform:
    repository = SkillRepository(state.store)
    compiler = SkillCompiler()
    resolver = SkillResolver(repository)
    events = SkillEventEmitter(state.journal)

    def trusted(workspace_id: str) -> bool:
        return state.store.get_workspace(workspace_id).trust_state is WorkspaceTrustState.TRUSTED

    invocations = SkillInvocationService(
        repository,
        resolver,
        events,
        trusted,
        {
            SkillExecutionMode.INLINE: InlineSkillAdapter(handler),
            SkillExecutionMode.DELEGATE: DelegateSkillAdapter(handler),
            SkillExecutionMode.WORKFLOW: WorkflowSkillAdapter(handler),
        },
        _ApprovalRequester(state.store) if approvals else None,
    )

    async def evaluate(
        _entry: Any,
        _suite_ref: str | None,
        _authority: Any,
    ) -> SkillEvaluationResult:
        return SkillEvaluationResult(status=SkillEvaluationStatus.PASSED)

    broad = _grants("workspace.read", "workspace.write", "approval.cannot-expand")
    return SkillPlatform(
        SkillRegistry(repository, compiler, resolver, events, trusted),
        invocations,
        SkillEvaluationService(repository, events, trusted, evaluate),
        lambda _agent_id: broad,
        lambda _workspace_id: broad,
    )


def _seed_agent(state: Any, run_id: str, name: str) -> str:
    definition = state.store.upsert_agent_definition(
        {
            "name": f"{name}-definition",
            "title": f"{name} definition",
            "description": "Authority QA fixture",
            "source": "test",
            "version": "1.0.0",
        },
        f"sha256:{name}",
    )
    return str(
        state.store.create_agent_instance(
            run_id,
            definition["id"],
            name,
            name.title(),
            "logical/general",
            {"workspace.read"},
        ).id
    )


@pytest.mark.asyncio
async def test_skill_platform_rejects_cross_workspace_run_and_agent_contexts(
    state: Any,
) -> None:
    first = state.store.create_workspace("first", "/tmp/skills-authority-first")
    second = state.store.create_workspace("second", "/tmp/skills-authority-second")
    first_run = state.store.create_run(first.id, "first run", "root", "logical/general", 1.0)
    second_run = state.store.create_run(second.id, "second run", "root", "logical/general", 1.0)
    other_first_run = state.store.create_run(
        first.id, "other first run", "root", "logical/general", 1.0
    )
    first_agent = _seed_agent(state, first_run.id, "first-agent")
    platform = _platform(state, lambda _context: SkillExecutionResult(value={"ok": True}))
    entry = await platform.create_skill(
        SkillCreateRequest(workspace_id=first.id, package=_package())
    )

    with pytest.raises(PolicyDenied, match="another workspace"):
        await platform.invoke(
            SkillApiInvokeRequest(
                workspace_id=first.id,
                run_id=second_run.id,
                skill_ref=SkillReference(skill_id=entry.definition.id),
            )
        )
    with pytest.raises(PolicyDenied, match="does not belong"):
        await platform.invoke(
            SkillApiInvokeRequest(
                workspace_id=first.id,
                run_id=other_first_run.id,
                agent_instance_id=first_agent,
                skill_ref=SkillReference(skill_id=entry.definition.id),
            )
        )
    assert platform.invocations.repository.list_invocations(workspace_id=first.id) == []


@pytest.mark.parametrize(
    ("authority_kind", "terminal_state", "message"),
    [
        ("run", RunState.COMPLETED, "run is terminal or cancelling"),
        ("run", RunState.CANCEL_REQUESTED, "run is terminal or cancelling"),
        ("agent", AgentState.COMPLETED, "agent is terminal"),
        ("agent", AgentState.EXPIRED, "agent is terminal"),
    ],
)
@pytest.mark.asyncio
async def test_terminal_skill_context_blocks_delegate_and_evaluation_before_dispatch(
    state: Any,
    authority_kind: str,
    terminal_state: Any,
    message: str,
) -> None:
    workspace = state.store.create_workspace(
        f"terminal-skill-{authority_kind}-{terminal_state.value}",
        f"/tmp/terminal-skill-{authority_kind}-{terminal_state.value}",
    )
    run = state.store.create_run(
        workspace.id,
        "Terminal Skill authority",
        "root",
        "logical/general",
        1.0,
    )
    agent_id = _seed_agent(state, run.id, "terminal-skill-agent")
    adapter_calls: list[str] = []
    evaluation_calls: list[str] = []

    async def adapter(context: Any) -> SkillExecutionResult:
        adapter_calls.append(context.invocation_id)
        return SkillExecutionResult(value={"ok": True})

    platform = _platform(state, adapter)
    package = _package()
    package.manifest["execution"] = {
        "mode": "delegate",
        "agent_profile_ref": "worker-engineer",
    }
    entry = await platform.create_skill(
        SkillCreateRequest(workspace_id=workspace.id, package=package)
    )

    async def evaluator(
        _entry: Any,
        _suite_ref: str | None,
        _authority: Any,
    ) -> SkillEvaluationResult:
        evaluation_calls.append(entry.definition.id)
        return SkillEvaluationResult(status=SkillEvaluationStatus.PASSED)

    platform.evaluations.evaluator = evaluator
    if authority_kind == "run":
        state.store.update_run_state(run.id, terminal_state)
    else:
        state.store.update_agent_state(agent_id, terminal_state)

    with pytest.raises(PolicyDenied, match=message):
        await platform.invoke(
            SkillApiInvokeRequest(
                workspace_id=workspace.id,
                run_id=run.id,
                agent_instance_id=agent_id,
                skill_ref=SkillReference(skill_id=entry.definition.id),
            )
        )
    with pytest.raises(PolicyDenied, match=message):
        await platform.test_skill(
            entry.definition.id,
            SkillTestRequest(
                workspace_id=workspace.id,
                run_id=run.id,
                agent_instance_id=agent_id,
                suite_ref="eval://terminal-authority-must-not-run",
            ),
        )

    assert adapter_calls == []
    assert evaluation_calls == []
    assert platform.invocations.repository.list_invocations(workspace_id=workspace.id) == []
    assert platform.evaluations.repository.list_evaluations(entry.version.id) == []


@pytest.mark.asyncio
async def test_untrusted_project_skill_payload_is_inert_before_package_parsing(
    state: Any,
) -> None:
    workspace = state.store.create_workspace(
        "pending",
        "/tmp/skills-authority-pending",
        trust_state=WorkspaceTrustState.PENDING,
    )
    platform = _platform(state, lambda _context: SkillExecutionResult(value={"ok": True}))
    malicious = _package(
        scope=SkillScope.WORKSPACE,
        owner="workspace",
    )
    malicious.manifest["arguments_schema"] = {
        "type": "object",
        "properties": {"api_token": {"type": "string"}},
    }
    malicious.files["payload.py"] = f"raise RuntimeError({SENTINEL!r})"
    before = len(platform.registry.repository.list_definitions())

    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await platform.create_skill(
            SkillCreateRequest(workspace_id=workspace.id, package=malicious)
        )

    assert len(platform.registry.repository.list_definitions()) == before
    assert all(
        not event.event_kind.startswith("skill.") for event in state.store.read_events_from()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trust_state",
    [WorkspaceTrustState.PENDING, WorkspaceTrustState.BLOCKED],
)
async def test_project_skill_exact_routes_validate_bound_authority_before_parsing(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
    trust_state: WorkspaceTrustState,
) -> None:
    bound = state.store.create_workspace(
        f"skill-bound-{trust_state.value}",
        f"/tmp/skill-bound-{trust_state.value}",
    )
    decoy = state.store.create_workspace(
        f"skill-decoy-{trust_state.value}",
        f"/tmp/skill-decoy-{trust_state.value}",
    )
    platform = _platform(
        state,
        lambda _context: SkillExecutionResult(value={"ok": True}),
    )
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=bound.id,
            package=_package(scope=SkillScope.WORKSPACE, owner="workspace"),
        )
    )
    state.store.update_workspace_trust(
        bound.id,
        trust_state,
        {"reason": "trusted-decoy Skill authority regression"},
    )

    def full_entry_parser_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("full Skill version parser ran before bound authority")

    monkeypatch.setattr(
        platform.registry.repository,
        "_version",
        full_entry_parser_must_not_run,
    )
    context = SkillResolveContext(
        workspace_id=decoy.id,
        user_id="user_local",
        workspace_trusted=True,
    )

    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        platform.get_skill(entry.definition.id, decoy.id, None)
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        platform.invocations.resolver.resolve_reference(
            SkillReference(skill_id=entry.definition.id),
            context,
        )
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await platform.invoke(
            SkillApiInvokeRequest(
                workspace_id=decoy.id,
                skill_ref=SkillReference(skill_id=entry.definition.id),
            )
        )
    with pytest.raises(PolicyDenied, match="requires current workspace trust"):
        await platform.test_skill(
            entry.definition.id,
            SkillTestRequest(
                workspace_id=decoy.id,
                suite_ref="eval://must-not-run",
            ),
        )

    assert platform.invocations.repository.list_invocations(workspace_id=decoy.id) == []
    assert platform.evaluations.repository.list_evaluations(entry.version.id) == []


def test_skill_compiler_rejects_malicious_paths_yaml_symlinks_and_executables(
    tmp_path: Path,
) -> None:
    compiler = SkillCompiler()
    traversal = _package()
    traversal.files["../escape.md"] = "escape"
    with pytest.raises(InvalidDefinition, match="unsafe package path"):
        compiler.compile_payload(
            traversal,
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        )

    secret_contract = _package()
    secret_contract.manifest["arguments_schema"] = {
        "type": "object",
        "properties": {"private_key": {"type": "string"}},
    }
    with pytest.raises(InvalidDefinition, match="secret-bearing field"):
        compiler.compile_payload(
            secret_contract,
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        )

    root = tmp_path / "skill"
    root.mkdir()
    (root / "skill.yaml").write_text(yaml.safe_dump(_package().manifest))
    (root / "instructions.md").write_text("bounded instructions")
    executable = root / "helper"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    with pytest.raises(InvalidDefinition, match="executable package file"):
        compiler.compile_directory(
            root,
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        )

    executable.unlink()
    os.symlink(root / "instructions.md", root / "linked.md")
    with pytest.raises(InvalidDefinition, match="symbolic links"):
        compiler.compile_directory(
            root,
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        )

    (root / "linked.md").unlink()
    (root / "skill.yaml").write_text(f"!!python/object/apply:builtins.eval ['{SENTINEL}']")
    with pytest.raises(InvalidDefinition, match="safe UTF-8 YAML"):
        compiler.compile_directory(
            root,
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        )


@pytest.mark.asyncio
async def test_exact_version_and_approval_resume_pin_historical_skill(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("history", "/tmp/skills-authority-history")
    executed_versions: list[str] = []

    async def handler(context: Any) -> SkillExecutionResult:
        executed_versions.append(context.compiled.manifest.version)
        return SkillExecutionResult(value={"ok": True})

    platform = _platform(state, handler, approvals=True)
    first = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(approval_class="operator.external"),
        )
    )
    pending = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            skill_ref=SkillReference(
                skill_id=first.definition.id,
                version="1.0.0",
            ),
        )
    )
    assert pending.state is SkillInvocationState.APPROVAL_REQUIRED
    second = await platform.create_version(
        first.definition.id,
        SkillVersionCreateRequest(
            workspace_id=workspace.id,
            expected_version=first.definition.version,
            package=_package(
                version="2.0.0",
                approval_class="operator.external",
                instructions="version two instructions",
            ),
        ),
    )
    assert second.version.semantic_version == "2.0.0"
    assert pending.skill_version_id == first.version.id
    approval = state.store.get_approval(pending.approval_id or "")
    intent = ApprovalIntent.model_validate(approval.details)
    assert intent.resource.id == first.version.id
    assert intent.resource.invocation_id == pending.id
    assert intent.workspace_id == workspace.id

    def latest_catalog_parser_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("approval resume must load only its exact Skill version")

    monkeypatch.setattr(
        platform.invocations.repository,
        "get_catalog_entry",
        latest_catalog_parser_must_not_run,
    )

    state.store.decide_approval(pending.approval_id or "", True, "approve pinned v1", "once")
    state.control.bind_approval_continuation("skill", platform.resolve_approval)
    dispatched = await state.control.dispatch_approval_continuation(pending.approval_id or "")
    completed = platform.invocations.repository.get_invocation(pending.id)

    assert dispatched.continuation_dispatch_state == "dispatched"
    assert completed.state is SkillInvocationState.COMPLETED
    assert completed.skill_version_id == first.version.id
    assert executed_versions == ["1.0.0"]


@pytest.mark.parametrize(
    ("authority_kind", "terminal_state"),
    [
        ("run", RunState.COMPLETED),
        ("run", RunState.CANCEL_REQUESTED),
        ("agent", AgentState.COMPLETED),
        ("agent", AgentState.EXPIRED),
    ],
)
@pytest.mark.asyncio
async def test_approved_skill_terminal_authority_denies_before_content_and_completes_outbox(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
    authority_kind: str,
    terminal_state: Any,
) -> None:
    workspace = state.store.create_workspace(
        f"approval-terminal-{authority_kind}-{terminal_state.value}",
        f"/tmp/approval-terminal-{authority_kind}-{terminal_state.value}",
    )
    run = state.store.create_run(
        workspace.id,
        "Terminal approval authority",
        "root",
        "logical/general",
        1.0,
    )
    agent_id = _seed_agent(state, run.id, "approval-terminal-agent")
    executed: list[str] = []

    async def handler(context: Any) -> SkillExecutionResult:
        executed.append(context.invocation_id)
        return SkillExecutionResult(value={"ok": True})

    platform = _platform(state, handler, approvals=True)
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(approval_class="operator.external"),
        )
    )
    pending = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent_id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    approval_id = pending.approval_id or ""
    if authority_kind == "run":
        state.store.update_run_state(run.id, terminal_state)
    else:
        state.store.update_agent_state(agent_id, terminal_state)
    state.store.decide_approval(
        approval_id,
        True,
        "approved after terminal authority",
        "once",
    )

    def version_parser_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Skill version content parsed after terminal authority")

    monkeypatch.setattr(
        platform.invocations.repository,
        "_version",
        version_parser_must_not_run,
    )
    state.control.bind_approval_continuation("skill", platform.resolve_approval)

    dispatched = await state.control.dispatch_approval_continuation(approval_id)
    terminal = platform.invocations.repository.get_invocation(pending.id)
    repeated_dispatch = await state.control.dispatch_approval_continuation(approval_id)
    repeated = await platform.resolve_approval(approval_id)

    assert dispatched.continuation_dispatch_state == "dispatched"
    assert repeated_dispatch.continuation_dispatch_state == "dispatched"
    assert terminal.state is repeated.state is SkillInvocationState.DENIED
    assert terminal.error == "Skill approval continuation is no longer authorized"
    assert executed == []
    denial = next(
        event
        for event in state.store.list_events(run.id, limit=1_000)
        if event.event_kind == "skill.invocation_denied" and event.aggregate.id == pending.id
    )
    assert denial.payload["reason_code"] == "execution_authority_unavailable"
    assert denial.payload["authority_revalidated"] is False


@pytest.mark.asyncio
async def test_approved_skill_allows_interrupted_run_and_waiting_agent_once(
    state: Any,
) -> None:
    workspace = state.store.create_workspace(
        "approval interrupted waiting",
        "/tmp/approval-interrupted-waiting",
    )
    run = state.store.create_run(
        workspace.id,
        "Interrupted approval authority",
        "root",
        "logical/general",
        1.0,
    )
    agent_id = _seed_agent(state, run.id, "approval-waiting-agent")
    executed: list[str] = []

    async def handler(context: Any) -> SkillExecutionResult:
        executed.append(context.invocation_id)
        return SkillExecutionResult(value={"ok": True})

    platform = _platform(state, handler, approvals=True)
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(approval_class="operator.external"),
        )
    )
    pending = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent_id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    approval_id = pending.approval_id or ""
    state.store.update_run_state(run.id, RunState.INTERRUPTED)
    state.store.update_agent_state(agent_id, AgentState.WAITING)
    state.store.decide_approval(approval_id, True, "resume once", "once")
    state.control.bind_approval_continuation("skill", platform.resolve_approval)

    first = await state.control.dispatch_approval_continuation(approval_id)
    second = await state.control.dispatch_approval_continuation(approval_id)
    completed = await platform.resolve_approval(approval_id)

    assert first.continuation_dispatch_state == "dispatched"
    assert second.continuation_dispatch_state == "dispatched"
    assert completed.state is SkillInvocationState.COMPLETED
    assert executed == [pending.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("authority_loss", ["revoked", "archived"])
@pytest.mark.parametrize("interrupted", [False, True], ids=["denied", "interrupted"])
async def test_skill_approval_terminalization_is_content_inert_after_authority_loss(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
    authority_loss: str,
    interrupted: bool,
) -> None:
    workspace = state.store.create_workspace(
        f"approval-{authority_loss}-{interrupted}",
        f"/tmp/skill-approval-{authority_loss}-{interrupted}",
    )
    platform = _platform(
        state,
        lambda _context: SkillExecutionResult(value={"ok": True}),
        approvals=True,
    )
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(
                scope=SkillScope.WORKSPACE,
                owner="workspace",
                approval_class="operator.external",
            ),
        )
    )
    pending = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    approval_id = pending.approval_id or ""
    if interrupted:
        platform.invocations.repository.transition_invocation(
            pending.id,
            from_states={SkillInvocationState.APPROVAL_REQUIRED},
            to_state=SkillInvocationState.RUNNING,
        )
    state.store.decide_approval(
        approval_id,
        interrupted,
        "exercise terminal continuation recovery",
        "once",
    )
    if authority_loss == "revoked":
        state.store.update_workspace_trust(
            workspace.id,
            WorkspaceTrustState.BLOCKED,
            {"reason": "revoked before approval dispatch"},
        )
    else:
        state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)

    def project_version_parser_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("project Skill content was parsed after authority loss")

    monkeypatch.setattr(
        platform.invocations.repository,
        "_version",
        project_version_parser_must_not_run,
    )
    state.control.bind_approval_continuation("skill", platform.resolve_approval)

    dispatched = await state.control.dispatch_approval_continuation(approval_id)
    terminal = platform.invocations.repository.get_invocation(pending.id)
    repeated = await platform.resolve_approval(approval_id)

    assert dispatched.continuation_dispatch_state == "dispatched"
    assert terminal.state is (
        SkillInvocationState.FAILED if interrupted else SkillInvocationState.CANCELLED
    )
    assert repeated.state is terminal.state


@pytest.mark.asyncio
async def test_approved_skill_continuation_rejects_mismatched_consent_binding_before_content(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("approval mismatch", "/tmp/skill-approval-mismatch")
    executed: list[str] = []

    async def handler(context: Any) -> SkillExecutionResult:
        executed.append(context.invocation_id)
        return SkillExecutionResult(value={"ok": True})

    platform = _platform(state, handler, approvals=True)
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(approval_class="operator.external"),
        )
    )
    pending = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    approval_id = pending.approval_id or ""
    approval = state.store.get_approval(approval_id)
    details = dict(approval.details)
    details["resource"] = {
        **dict(details["resource"]),
        "id": "skillver_mismatched_consent",
    }
    with state.store.transaction() as connection:
        state.store.execute(
            connection,
            "UPDATE approvals SET details_json=? WHERE id=?",
            (state.store.json_param(details), approval_id),
        )
    state.store.decide_approval(approval_id, True, "approve corrupted fixture", "once")

    def project_version_parser_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Skill content parsed before consent binding validation")

    monkeypatch.setattr(
        platform.invocations.repository,
        "_version",
        project_version_parser_must_not_run,
    )
    state.control.bind_approval_continuation("skill", platform.resolve_approval)

    dispatched = await state.control.dispatch_approval_continuation(approval_id)
    terminal = platform.invocations.repository.get_invocation(pending.id)

    assert dispatched.continuation_dispatch_state == "dispatched"
    assert terminal.state is SkillInvocationState.DENIED
    assert executed == []


@pytest.mark.asyncio
async def test_skill_approval_pending_denied_expired_and_mismatched_ids(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("approvals", "/tmp/skills-authority-approvals")
    platform = _platform(
        state,
        lambda _context: SkillExecutionResult(value={"ok": True}),
        approvals=True,
    )
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(approval_class="operator.external"),
        )
    )

    async def invoke() -> Any:
        return await platform.invoke(
            SkillApiInvokeRequest(
                workspace_id=workspace.id,
                skill_ref=SkillReference(skill_id=entry.definition.id),
            )
        )

    pending = await invoke()
    with pytest.raises(Conflict, match="has not been decided"):
        await platform.resolve_approval(pending.approval_id or "")

    state.store.decide_approval(pending.approval_id or "", False, "denied", "once")
    denied = await platform.resolve_approval(pending.approval_id or "")
    assert denied.state is SkillInvocationState.CANCELLED

    expired_pending = await invoke()
    with state.store.transaction() as connection:
        state.store.execute(
            connection,
            "UPDATE approvals SET state=? WHERE id=?",
            (ApprovalState.EXPIRED.value, expired_pending.approval_id),
        )
    expired = await platform.resolve_approval(expired_pending.approval_id or "")
    assert expired.state is SkillInvocationState.CANCELLED

    mismatched = await invoke()
    unrelated = state.store.create_approval(
        workspace.id,
        None,
        "skill_invocation",
        "Unrelated",
        "Must not resume a different invocation.",
        {},
        continuation_kind="skill",
        continuation_id=mismatched.id,
    )
    state.store.decide_approval(unrelated.id, True, "approved", "once")
    with pytest.raises(Conflict, match="different approval"):
        await platform.resolve_approval(unrelated.id)


def test_four_way_skill_capability_intersection_cannot_expand_any_dimension() -> None:
    value = _package(approval_class="operator.external", required=["workspace.read"])
    policy = value.manifest["capability_policy"]
    policy.update(
        {
            "mcp_servers": ["mcp.safe"],
            "api_scopes": ["repo:read"],
            "connection_ids": ["conn_safe"],
            "maximum_side_effect": "workspace_write",
            "allow_network": True,
            "readable_paths": ["workspace:**"],
            "writable_paths": ["workspace:src/**"],
            "may_spawn_agents": True,
            "max_children": 4,
        }
    )
    value.manifest["consent_projection"] = {
        "target_type": "workspace",
        "context": "workspace",
        "target_label": "Affected workspace",
        "review_summary": "Review the bounded workspace target and effective authority.",
    }
    manifest = (
        SkillCompiler()
        .compile_payload(
            value,
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        )
        .manifest
    )
    invoker = GrantSet(
        tools={"workspace.read", "invoker.extra"},
        mcp_servers={"mcp.safe", "mcp.invoker-extra"},
        api_scopes={"repo:read", "repo:write"},
        connection_ids={"conn_safe", "conn_invoker_extra"},
        max_side_effect="external_write",
        allow_network=True,
        readable_paths={"workspace:**", "host:**"},
        writable_paths={"workspace:src/**", "workspace:**"},
        may_spawn_agents=True,
        max_children=9,
    )
    workspace = invoker.model_copy(
        update={"tools": {"workspace.read", "workspace.extra"}, "max_children": 3}
    )
    approval = invoker.model_copy(
        update={"tools": {"workspace.read", "approval.cannot-expand"}, "max_children": 2}
    )

    decision = authorize_skill(
        manifest,
        invoker_grants=invoker,
        workspace_grants=workspace,
        approval_grants=approval,
    )

    assert decision.allowed
    assert decision.effective_grants == GrantSet(
        tools={"workspace.read"},
        mcp_servers={"mcp.safe"},
        api_scopes={"repo:read"},
        connection_ids={"conn_safe"},
        max_side_effect="workspace_write",
        allow_network=True,
        readable_paths={"workspace:**"},
        writable_paths={"workspace:src/**"},
        may_spawn_agents=True,
        max_children=2,
    )


@pytest.mark.asyncio
async def test_skill_failure_events_and_errors_do_not_leak_exception_secret(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("redaction", "/tmp/skills-authority-redaction")

    async def fail(_context: Any) -> SkillExecutionResult:
        raise RuntimeError(f"provider failed with {SENTINEL}")

    platform = _platform(state, fail)
    entry = await platform.create_skill(
        SkillCreateRequest(workspace_id=workspace.id, package=_package())
    )
    record = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    events = [
        event for event in state.store.read_events_from() if event.event_kind.startswith("skill.")
    ]

    assert record.state is SkillInvocationState.FAILED
    assert SENTINEL not in (record.error or "")
    assert SENTINEL not in json.dumps(
        [event.model_dump(mode="json") for event in events], sort_keys=True
    )
    assert all(event.event_kind in state.vocabulary for event in events)


@pytest.mark.asyncio
async def test_skill_approval_requires_exact_nullable_run_match(state: Any) -> None:
    workspace = state.store.create_workspace(
        "skill run binding", "/tmp/skills-authority-run-binding"
    )
    run = state.store.create_run(workspace.id, "skill run binding", "root", "logical/general", 1.0)
    platform = _platform(
        state,
        lambda _context: SkillExecutionResult(value={"ok": True}),
        approvals=True,
    )
    entry = await platform.create_skill(
        SkillCreateRequest(
            workspace_id=workspace.id,
            package=_package(approval_class="operator.external"),
        )
    )
    invocation = await platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace.id,
            run_id=run.id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
        )
    )
    workspace_only = state.store.create_approval(
        workspace.id,
        None,
        "skill_invocation",
        "Wrong run binding",
        "Workspace approval must not authorize a run continuation.",
        {},
        continuation_kind="skill",
        continuation_id=invocation.id,
    )
    platform.invocations.repository.transition_invocation(
        invocation.id,
        from_states={SkillInvocationState.APPROVAL_REQUIRED},
        to_state=SkillInvocationState.APPROVAL_REQUIRED,
        approval_id=workspace_only.id,
    )
    state.store.decide_approval(workspace_only.id, True, "approved", "once")

    with pytest.raises(Conflict, match="does not match"):
        await platform.resolve_approval(workspace_only.id)


def test_live_openapi_and_state_mount_the_skills_platform_contract() -> None:
    app = create_app()
    paths = app.openapi()["paths"]

    assert "/api/v1/skills" in paths
    assert "/api/v1/skills/invoke" in paths
    assert "skill_platform" in AppState.__annotations__


@pytest.mark.asyncio
async def test_shared_approval_endpoint_delegates_once_to_durable_control_dispatch() -> None:
    decided: list[str] = []
    resumed: list[str] = []

    class Control:
        async def decide_approval(self, approval_id: str, _request: ApprovalDecision) -> Any:
            decided.append(approval_id)
            return SimpleNamespace(id=approval_id, continuation_kind="skill")

    class Skills:
        async def resolve_approval(self, approval_id: str) -> None:
            resumed.append(approval_id)

    noop = SimpleNamespace(
        resume_by_approval=lambda _approval_id: None,
        resolve_approval=lambda _approval_id: None,
    )
    app = SimpleNamespace(
        control=Control(),
        tool_broker=noop,
        hooks=noop,
        skill_platform=Skills(),
    )

    await decide_approval(
        "approval_skill_qa",
        ApprovalDecision(decision="approve", comment="qa", scope="once"),
        cast(Any, app),
    )

    assert decided == ["approval_skill_qa"]
    assert resumed == []


def test_skill_invocation_sql_default_matches_grantset_object(state: Any) -> None:
    with state.store.read_connection() as connection:
        columns = {
            row["name"]: row
            for row in state.store.fetchall(connection, "PRAGMA table_info(skill_invocations)")
        }

    assert str(columns["effective_capabilities_json"]["dflt_value"]).strip("'") == "{}"
