from __future__ import annotations

import pytest

from punty.agents.builtins import builtins
from punty.policy.models import GrantSet


@pytest.mark.asyncio
async def test_context_manifest_preserves_authority_and_memory_sources(state) -> None:
    workspace = state.store.create_workspace(
        "context", str(state.settings.workspace_root / "context")
    )
    run = state.store.create_run(
        workspace.id, "context run", "root-architect", "logical/reasoning-large", 2.0
    )
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list()},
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
        correlation_id="corr_context_agent",
    )
    memory = state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        "Execution jobs must preserve a structured result envelope.",
        ["artifact:architecture"],
    )
    state.memory.update(
        memory["id"],
        content=memory["content"],
        namespace=memory["namespace"],
        kind=memory["kind"],
        state="accepted",
    )
    candidate = state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        "Candidate result envelope instructions must not enter inference context.",
        ["operator:unreviewed"],
    )
    archived = state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        "Archived result envelope guidance must not enter inference context.",
        ["operator:archived"],
    )
    state.memory.update(
        archived["id"],
        content=archived["content"],
        namespace=archived["namespace"],
        kind=archived["kind"],
        state="archived",
    )
    manifest = await state.context.build(
        run_id=run.id,
        agent_instance_id=compiled.instance.id,
        model_profile="logical/reasoning-large",
        instructions="Preserve authority and evidence boundaries.",
        user_message="Design the execution result envelope.",
        memory_query="result envelope",
        correlation_id="corr_context",
    )
    assert manifest.sources[0].instruction_authority == "agent_instruction"
    assert manifest.sources[1].instruction_authority == "operator_instruction"
    assert any(source.reference == f"memory:{memory['id']}" for source in manifest.sources)
    assert all(source.reference != f"memory:{candidate['id']}" for source in manifest.sources)
    assert all(source.reference != f"memory:{archived['id']}" for source in manifest.sources)
    assert manifest.total_estimated_tokens > 0
    assert (
        state.store.get_context_manifest(manifest.context_id)["context_id"] == manifest.context_id
    )
    assert state.store.list_context_manifests(run.id)[0]["context_id"] == manifest.context_id
    assert any(
        event.event_kind == "context.manifest_created" for event in state.journal.list(run.id)
    )


def test_artifact_store_is_content_addressed_and_deduplicated(state) -> None:
    workspace = state.store.create_workspace(
        "artifacts", str(state.settings.workspace_root / "artifacts")
    )
    run = state.store.create_run(
        workspace.id, "artifact run", "root-architect", "logical/general", 1.0
    )
    content = b"deterministic architecture evidence\n"
    first = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=run.id,
        name="evidence.txt",
        media_type="text/plain",
        content=content,
        metadata={"kind": "test-evidence"},
    )
    second = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=run.id,
        name="evidence.txt",
        media_type="text/plain",
        content=content,
        metadata={"kind": "test-evidence"},
    )
    assert first.id != second.id
    assert first.sha256 == second.sha256
    assert first.storage_path == second.storage_path
    assert state.artifacts.read_bytes(first) == content
