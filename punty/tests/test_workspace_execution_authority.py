from __future__ import annotations

import pytest

from punty.agents.builtins import builtins
from punty.api.routers.core import (
    download_artifact,
    list_artifacts,
    preview_artifact,
)
from punty.domain import (
    MessageCreate,
    RunCreate,
    WorkspaceCreate,
    WorkspaceTrustDecision,
)
from punty.errors import PolicyDenied
from punty.hooks.models import HookInvocationContext
from punty.models.base import ChatMessage, ModelRequest
from punty.policy.models import GrantSet
from punty.tools.models import ToolRequest
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitWorktreeAllocateRequest,
)


@pytest.mark.asyncio
async def test_revocation_stops_every_existing_execution_authority(state) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="revocation-boundary"))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Revocation boundary", root_agent="worker-engineer"),
    )
    definition = next(item for item in builtins() if item["name"] == "worker-engineer")
    ceiling = GrantSet(
        tools={item.name for item in state.tool_registry.list() if item.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=4,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_before_revocation",
    )
    repository = state.git.records.get_workspace_repository(workspace.id)
    assert repository is not None
    state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        "content that must become inert",
        ["operator:test"],
    )
    artifact = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=run.id,
        name="inert.txt",
        media_type="text/plain",
        content=b"artifact that must become inert",
    )
    runtime_approval = state.store.create_approval(
        workspace.id,
        run.id,
        "runtime-test",
        "Resume the existing runtime",
        "Resume one exact interrupted run after operator review.",
        {
            "actor_type": "operator",
            "actor_id": "user_local",
            "action": "runtime.resume",
            "resource": f"run:{run.id}",
            "approval_scope": "once",
            "approval_duration": "single_runtime_continuation",
        },
        continuation_kind="runtime",
        continuation_id=f"runtime:{run.id}",
    )
    agent_ids = [item.id for item in state.store.list_agent_instances(run.id)]
    worktree_ids = [item.id for item in state.git.list_worktrees(repository.id)]

    await state.control.decide_workspace_trust(
        workspace.id,
        WorkspaceTrustDecision(
            decision="block",
            reason="operator revoked project execution authority",
        ),
    )
    state.store.decide_approval(runtime_approval.id, True, "approved", "once")
    event_sequence = state.store.latest_event_sequence(run.id)

    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.control.send_message(
            run.id,
            MessageCreate(content="must not be queued", mode="execute"),
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.runtime.process_message(run.id, "must not start", "execute")
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.runtime.resume_after_approval(runtime_approval.id)
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.context.build(
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            model_profile="logical/general",
            instructions="must not be rendered",
            user_message="must not be rendered",
            correlation_id="corr_revoked_context",
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.memory.search_governed(
            workspace.id,
            "inert",
            authority=HookInvocationContext(
                workspace_id=workspace.id,
                actor_type="operator",
                actor_id="user_local",
                correlation_id="corr_revoked_memory",
            ),
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        list_artifacts(workspace.id, app=state)
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        download_artifact(artifact.id, app=state)
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        preview_artifact(artifact.id, app=state)
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        state.git.list_worktrees(repository.id)
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.models.invoke(
            ModelRequest(
                request_id="modelreq_revoked",
                workspace_id=workspace.id,
                run_id=run.id,
                agent_instance_id=compiled.instance.id,
                profile="logical/general",
                messages=[ChatMessage(role="user", content="must not reach a provider")],
            ),
            "corr_revoked_model",
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.tool_broker.authorize(
            ToolRequest(
                tool_call_id="toolcall_revoked",
                workspace_id=workspace.id,
                run_id=run.id,
                agent_instance_id=compiled.instance.id,
                tool_name="workspace.list",
                arguments={"path": "."},
                correlation_id="corr_revoked_tool",
            ),
            compiled.grants,
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        await state.agent_factory.instantiate(
            run_id=run.id,
            definition=definition,
            parent_agent_instance_id=compiled.instance.id,
            workspace_grants=ceiling,
            parent_grants=compiled.grants,
            operator_grants=ceiling,
            correlation_id="corr_revoked_agent",
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        state.git.allocate_worktree(
            repository.id,
            GitWorktreeAllocateRequest(
                run_id=run.id,
                agent_instance_id=compiled.instance.id,
                idempotency_key="revoked-worktree-allocation",
            ),
            actor=GitActor(
                role=GitActorRole.SYSTEM,
                actor_id="revocation-test",
                run_id=run.id,
                agent_instance_id=compiled.instance.id,
            ),
        )
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        state.git.status(repository.id)
    with pytest.raises(PolicyDenied, match="current workspace trust"):
        state.git.list_remotes(repository.id)

    assert state.store.latest_event_sequence(run.id) == event_sequence
    assert [item.id for item in state.store.list_agent_instances(run.id)] == agent_ids
    assert [item.id for item in state.git.records.list_worktrees(repository.id)] == worktree_ids
