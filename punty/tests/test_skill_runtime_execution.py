from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from punty.agents.builtins import builtins
from punty.agents.factory import AgentFactory
from punty.agents.registry import AgentRegistry
from punty.api.routers.skills import _cached, _remember
from punty.domain import AgentState, ReasoningEffort
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.hooks.models import HookManifest
from punty.models.base import (
    ChatMessage,
    ModelCatalogEntry,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelUsage,
)
from punty.models.providers.fake import FakeModelProvider
from punty.policy.models import GrantSet
from punty.runtime import RuntimeAdapter, RuntimeExecutionScope
from punty.skills.compiler import SkillCompiler
from punty.skills.execution import RuntimeSkillExecutor
from punty.skills.models import (
    CompiledSkill,
    SkillApiInvokeRequest,
    SkillCreateRequest,
    SkillExecutionContext,
    SkillExecutionMode,
    SkillExecutionResult,
    SkillInvocationState,
    SkillPackagePayload,
    SkillReference,
    SkillResolveRequest,
    SkillScope,
)


def _package(
    *,
    mode: SkillExecutionMode = SkillExecutionMode.INLINE,
    reference: str | None = None,
) -> SkillPackagePayload:
    execution: dict[str, Any] = {"mode": mode.value}
    if mode is SkillExecutionMode.DELEGATE:
        execution["agent_profile_ref"] = reference or "agent://reviewer"
    if mode is SkillExecutionMode.WORKFLOW:
        execution["workflow_ref"] = reference or "workflow://focused"
    return SkillPackagePayload(
        manifest={
            "schema_version": 1,
            "name": f"bounded-{mode.value}",
            "title": f"Bounded {mode.value}",
            "description": "Exercise the live bounded Skill execution contract.",
            "version": "1.0.0",
            "command": f"bounded-{mode.value}",
            "scope": "system",
            "owner": "punty",
            "status": "enabled",
            "execution": execution,
            "instructions": {
                "entrypoint": "instructions.md",
                "modules": ["evidence.md"],
            },
            "capability_policy": {
                "required": ["workspace.read"],
                "maximum_side_effect": "read_only",
                "readable_paths": ["workspace:**"],
                "approval_class": "none",
            },
            "allowed_models": ["fake/demo-reasoning"],
            "arguments_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
            "result_schema": {
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
            "limits": {
                "max_cost_usd": 1.0,
                "max_seconds": 30,
                "max_tool_calls": 3,
            },
            "provenance": {"source": "builtin"},
        },
        files={
            "instructions.md": "Review only the supplied path.",
            "evidence.md": "Retain canonical evidence references.",
        },
    )


def _compiled(
    *,
    mode: SkillExecutionMode = SkillExecutionMode.INLINE,
    reference: str | None = None,
) -> CompiledSkill:
    return SkillCompiler().compile_payload(
        _package(mode=mode, reference=reference),
        source_scope=SkillScope.SYSTEM,
        workspace_trusted=False,
    )


def _authority(state: Any) -> tuple[str, str, str]:
    workspace = state.store.create_workspace("Skills runtime", "/tmp/skills-runtime")
    run = state.store.create_run(workspace.id, "Skills runtime", "root", "logical/general", 1.0)
    definition = state.store.upsert_agent_definition(
        {
            "name": "skill-invoker",
            "title": "Skill invoker",
            "description": "Runtime authority fixture",
            "source": "test",
            "version": "1.0.0",
        },
        "skill-runtime-invoker",
    )
    agent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        "skill-invoker",
        "Skill invoker",
        "logical/general",
        {"workspace.read"},
    )
    return workspace.id, run.id, agent.id


class RecordingRuntime:
    def __init__(self, state: Any, response: str = '{"ok":true}') -> None:
        self.state = state
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def submit_message(
        self,
        run_id: str,
        content: str,
        mode: str = "execute",
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> None:
        del (
            run_id,
            content,
            mode,
            model_profile_override,
            addressed_agent_id,
            reasoning_effort,
        )

    async def process_message(
        self,
        run_id: str,
        content: str,
        mode: str,
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None:
        del model_profile_override, reasoning_effort
        assert continuation_id is not None
        assert execution_scope is not None
        self.calls.append(
            {
                "run_id": run_id,
                "content": content,
                "mode": mode,
                "addressed_agent_id": addressed_agent_id,
                "scope": execution_scope,
            }
        )
        run = self.state.store.get_run(run_id)
        actor_id = addressed_agent_id or "skill_runtime"
        actor_type = "agent" if addressed_agent_id else "system"
        await self.state.journal.append(
            EventAppend(
                event_kind="agent.message_sent",
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=continuation_id,
                agent_instance_id=addressed_agent_id,
                aggregate=AggregateRef(type="agent_message", id="msg_skill_result"),
                actor=Actor(type=actor_type, id=actor_id),  # type: ignore[arg-type]
                payload={"message_type": "inform", "content": self.response},
                correlation_id="corr_skill_runtime",
            )
        )
        await self.state.journal.append(
            EventAppend(
                event_kind="turn.completed",
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=continuation_id,
                agent_instance_id=addressed_agent_id,
                aggregate=AggregateRef(type="turn", id=continuation_id),
                actor=Actor(type=actor_type, id=actor_id),  # type: ignore[arg-type]
                payload={"status": "executed"},
                correlation_id="corr_skill_runtime",
            )
        )

    def validate_reasoning_effort(
        self,
        run_id: str,
        effort: ReasoningEffort | None,
        addressed_agent_id: str | None = None,
    ) -> None:
        del run_id, effort, addressed_agent_id

    def submit_approval_result(self, approval_id: str) -> None:
        del approval_id

    async def resume_after_approval(self, approval_id: str) -> None:
        del approval_id


def _context(
    workspace_id: str,
    run_id: str,
    agent_id: str,
    *,
    mode: SkillExecutionMode = SkillExecutionMode.INLINE,
    reference: str | None = None,
) -> SkillExecutionContext:
    return SkillExecutionContext(
        invocation_id=f"inv_{mode.value}",
        workspace_id=workspace_id,
        run_id=run_id,
        agent_instance_id=agent_id,
        compiled=_compiled(mode=mode, reference=reference),
        arguments={"path": "src"},
        effective_grants=GrantSet(
            tools={"workspace.read"},
            readable_paths={"workspace:**"},
        ),
        correlation_id="corr_skill_runtime",
    )


@pytest.mark.asyncio
async def test_inline_skill_turn_receives_only_immutable_invocation_ceilings(
    state: Any,
) -> None:
    workspace_id, run_id, agent_id = _authority(state)
    runtime = RecordingRuntime(state)
    executor = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, runtime),
        factory=state.agent_factory,
        agents=state.agent_registry,
    )

    result = await executor.execute_inline(_context(workspace_id, run_id, agent_id))

    assert result.value == {"ok": True}
    assert len(result.evidence_refs) == 2
    call = runtime.calls[0]
    scope = cast(RuntimeExecutionScope, call["scope"])
    assert scope.grant_ceiling.tools == {"workspace.read"}
    assert scope.model_allowlist == {"fake/demo-reasoning"}
    assert scope.max_tool_calls == 3
    assert scope.max_cost_usd == 1.0
    assert scope.isolated_history is True
    assert "Reference module evidence.md" in scope.instruction_overlay
    assert 'Arguments JSON:\n{"path":"src"}' in str(call["content"])


@pytest.mark.asyncio
async def test_runtime_skill_result_rejects_prose_instead_of_guessing_json(
    state: Any,
) -> None:
    workspace_id, run_id, agent_id = _authority(state)
    runtime = RecordingRuntime(state, 'Result: {"ok": true}')
    executor = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, runtime),
        factory=state.agent_factory,
        agents=state.agent_registry,
    )

    with pytest.raises(InvalidDefinition, match="exactly one JSON object"):
        await executor.execute_inline(_context(workspace_id, run_id, agent_id))


@pytest.mark.asyncio
async def test_workflow_skill_dispatches_only_an_exact_registered_port(state: Any) -> None:
    workspace_id, run_id, agent_id = _authority(state)
    called: list[str] = []

    async def workflow(context: SkillExecutionContext) -> SkillExecutionResult:
        called.append(context.invocation_id)
        return SkillExecutionResult(value={"ok": True})

    executor = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, RecordingRuntime(state)),
        factory=state.agent_factory,
        agents=state.agent_registry,
        workflows={"workflow://focused": workflow},
    )
    context = _context(
        workspace_id,
        run_id,
        agent_id,
        mode=SkillExecutionMode.WORKFLOW,
        reference="workflow://focused",
    )

    assert (await executor.execute_workflow(context)).value == {"ok": True}
    assert called == ["inv_workflow"]

    unavailable = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, RecordingRuntime(state)),
        factory=state.agent_factory,
        agents=state.agent_registry,
    )
    with pytest.raises(PolicyDenied, match="not registered"):
        await unavailable.execute_workflow(context)


def test_model_gateway_enforces_exact_skill_model_allowlist(state: Any) -> None:
    workspace_id, run_id, agent_id = _authority(state)
    request = ModelRequest(
        request_id="modelreq_skill_allowlist",
        workspace_id=workspace_id,
        run_id=run_id,
        agent_instance_id=agent_id,
        profile="logical/general",
        messages=[ChatMessage(role="user", content="bounded")],
        requirements=ModelRequirements(
            model_allow={"fake/demo-reasoning"},
            min_context_tokens=8_000,
        ),
    )
    assert [entry.model for entry, _reasons in state.models.candidates(request)] == [
        "demo-reasoning"
    ]
    denied = request.model_copy(
        update={
            "requirements": request.requirements.model_copy(update={"model_allow": {"other/model"}})
        }
    )
    assert state.models.candidates(denied) == []


class DelegateFactory:
    def __init__(self, child: Any) -> None:
        self.child = child
        self.kwargs: dict[str, Any] = {}

    async def instantiate(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        return SimpleNamespace(instance=self.child)


class DelegateAgents:
    def __init__(self, definition: dict[str, Any]) -> None:
        self.definition = definition

    def by_name(self, name: str) -> dict[str, Any]:
        assert name == "reviewer"
        return self.definition

    def get(self, definition_id: str) -> dict[str, Any]:
        assert definition_id == self.definition["id"]
        return self.definition


@pytest.mark.asyncio
async def test_delegate_skill_instantiates_real_child_under_skill_ceiling(
    state: Any,
) -> None:
    workspace_id, run_id, parent_id = _authority(state)
    definition = state.store.upsert_agent_definition(
        {
            "name": "reviewer",
            "title": "Reviewer",
            "description": "Delegate fixture",
            "source": "test",
            "version": "1.0.0",
        },
        "skill-runtime-reviewer",
    )
    child = state.store.create_agent_instance(
        run_id,
        definition["id"],
        "reviewer",
        "Reviewer",
        "logical/general",
        {"workspace.read"},
        parent_agent_instance_id=parent_id,
    )
    factory = DelegateFactory(child)
    runtime = RecordingRuntime(state)
    executor = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, runtime),
        factory=cast(AgentFactory, factory),
        agents=cast(AgentRegistry, DelegateAgents(definition)),
    )
    context = _context(
        workspace_id,
        run_id,
        parent_id,
        mode=SkillExecutionMode.DELEGATE,
    )

    result = await executor.execute_delegate(context)

    assert result.value == {"ok": True}
    assert runtime.calls[0]["addressed_agent_id"] == child.id
    assert factory.kwargs["parent_agent_instance_id"] == parent_id
    assert factory.kwargs["workspace_grants"] == context.effective_grants
    assert factory.kwargs["parent_grants"] == context.effective_grants
    assert factory.kwargs["operator_grants"] == context.effective_grants
    assert state.store.get_agent_instance(child.id).state is AgentState.COMPLETED


@pytest.mark.asyncio
async def test_delegate_skill_rejects_invalid_hook_bindings_before_child_or_worktree(
    state: Any,
) -> None:
    workspace_id, run_id, parent_id = _authority(state)
    other_workspace = state.store.create_workspace(
        "Other skill Hook workspace",
        "/tmp/other-skill-hook-workspace",
    )
    disabled = HookManifest.model_validate(
        {
            "hook_id": "hook_skill_disabled_preflight",
            "name": "skill-disabled-preflight",
            "title": "Disabled Skill Hook",
            "version": "1.0.0",
            "lifecycle_point": "tool.before_execute",
            "kind": "validator",
            "scope": "system",
            "status": "disabled",
            "execution": {"mode": "builtin", "handler_ref": "tests.disabled"},
            "failure_policy": "fail_closed",
        }
    )
    cross_workspace = HookManifest.model_validate(
        {
            "hook_id": "hook_skill_cross_workspace_preflight",
            "name": "skill-cross-workspace-preflight",
            "title": "Cross-workspace Skill Hook",
            "version": "1.0.0",
            "lifecycle_point": "tool.before_execute",
            "kind": "validator",
            "scope": "workspace",
            "status": "enabled",
            "execution": {"mode": "sandboxed", "handler_ref": "hooks/check.py"},
            "failure_policy": "fail_closed",
        }
    )
    state.hooks.repository.create(disabled, "disabled-preflight")
    state.hooks.repository.create(
        cross_workspace,
        "cross-workspace-preflight",
        workspace_id=other_workspace.id,
    )
    factory = DelegateFactory(SimpleNamespace())
    executor = RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, RecordingRuntime(state)),
        factory=cast(AgentFactory, factory),
        agents=cast(AgentRegistry, DelegateAgents({})),
        hooks=state.hooks,
    )
    base = _context(
        workspace_id,
        run_id,
        parent_id,
        mode=SkillExecutionMode.DELEGATE,
    )
    before = len(state.store.list_agent_instances(run_id))

    for hook_id in (disabled.hook_id, cross_workspace.hook_id):
        compiled = base.compiled.model_copy(
            update={
                "manifest": base.compiled.manifest.model_copy(update={"hook_bindings": [hook_id]})
            }
        )
        with pytest.raises(PolicyDenied):
            await executor.execute_delegate(base.model_copy(update={"compiled": compiled}))

    assert factory.kwargs == {}
    assert len(state.store.list_agent_instances(run_id)) == before


class StructuredFakeProvider(FakeModelProvider):
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content='{"ok":true}',
            usage=ModelUsage(total_tokens=7, estimated_cost_usd=0.0),
        )


@pytest.mark.asyncio
async def test_live_skill_platform_executes_inline_through_scoped_demo_runtime(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("Live Skills runtime", "/tmp/live-skills-runtime")
    run = state.store.create_run(
        workspace.id, "Live Skills runtime", "root-architect", "logical/general", 1.0
    )
    workspace_id, run_id = workspace.id, run.id
    root_definition = state.agent_registry.register(
        next(item for item in builtins() if item["name"] == "root-architect")
    )
    root = state.store.create_agent_instance(
        run_id,
        root_definition["id"],
        "root",
        "Primary Agent",
        "logical/general",
        {"workspace.read"},
    )
    provider = StructuredFakeProvider()
    state.models.register_provider(provider)
    entry = await state.skill_platform.create_skill(
        SkillCreateRequest(workspace_id=workspace_id, package=_package())
    )

    invocation = await state.skill_platform.invoke(
        SkillApiInvokeRequest(
            workspace_id=workspace_id,
            run_id=run_id,
            agent_instance_id=root.id,
            skill_ref=SkillReference(skill_id=entry.definition.id),
            arguments={"path": "src"},
        )
    )

    assert invocation.state is SkillInvocationState.COMPLETED
    assert invocation.result is not None
    assert invocation.result["value"] == {"ok": True}
    request = provider.requests[-1]
    assert request.requirements.model_allow == {"fake/demo-reasoning"}
    assert request.requirements.max_cost_usd == 1.0
    assert request.response_schema == entry.version.compiled.result_schema
    assert request.metadata["authority_kind"] == "skill"
    assert request.metadata["authority_id"] == invocation.id
    assert len([message for message in request.messages if message.role == "user"]) == 1
    assert [tool["function"]["name"] for tool in request.tools] == ["workspace.read"]


def test_skill_command_reservation_is_atomic_typed_and_fail_safe(state: Any) -> None:
    workspace = state.store.create_workspace("Skill commands", "/tmp/skill-command-envelope")
    request = SkillResolveRequest(
        workspace_id=workspace.id,
        command_text="/bounded-inline src",
        correlation_id="corr_skill_command",
        causation_id="evt_skill_command",
    )
    scope = f"skill.resolve:{workspace.id}"
    key = "skill-command-key"

    assert _cached(state.skill_platform, scope, key, request) is None
    reservation = state.store.get_idempotent_response(scope, key)
    assert reservation is not None
    assert reservation["_command_state"] == "pending"
    command = reservation["command"]
    assert command["command_type"] == "skill.resolve"
    assert command["workspace_id"] == workspace.id
    assert command["actor"] == {"type": "operator", "id": "user_local"}
    assert command["correlation_id"] == "corr_skill_command"
    assert command["causation_id"] == "evt_skill_command"
    with pytest.raises(Conflict, match="already in progress or indeterminate"):
        _cached(state.skill_platform, scope, key, request)

    response = {"command": "bounded-inline", "arguments": {"path": "src"}}
    assert _remember(state.skill_platform, scope, key, request, response) == response
    assert _cached(state.skill_platform, scope, key, request) == response
    changed = request.model_copy(update={"command_text": "/bounded-inline tests"})
    with pytest.raises(Conflict, match="different Skills command"):
        _cached(state.skill_platform, scope, key, changed)
