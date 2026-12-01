"""Context manifests, memory governance, derived indexes, and knowledge-base authority.

Each test here pins one live-verification defect: the manifest must describe the real
prompt, the budget must gate it, memory state and mutation must be governed and evented,
the LanceDB index must be rebuildable, and knowledge-base settings must do something.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.context.engine import estimate_message_tokens, estimate_tokens
from punty.context.models import ContextManifest, ContextSource
from punty.domain import KnowledgeBaseCreate, KnowledgeBaseUpdate
from punty.errors import ContextBudgetExceeded, InvalidDefinition, PolicyDenied
from punty.hooks.models import HookInvocationContext
from punty.models.base import ChatMessage
from punty.policy.models import GrantSet

CEILING = GrantSet(
    tools=set(),
    max_side_effect="workspace_write",
    readable_paths={"workspace:**"},
    writable_paths={"workspace:**"},
    may_spawn_agents=True,
    max_children=8,
)


async def _run_with_agent(state: Any, name: str) -> tuple[Any, Any, str]:
    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(
        workspace.id, f"{name} run", "root-architect", "logical/general", 2.0
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=CEILING,
        parent_grants=CEILING,
        operator_grants=CEILING,
        correlation_id=f"corr_{name}",
    )
    return workspace, run, compiled.instance.id


def _operator_authority(workspace_id: str) -> HookInvocationContext:
    return HookInvocationContext(
        workspace_id=workspace_id,
        actor_type="operator",
        actor_id="user_local",
        correlation_id="corr_memory_governance",
    )


# F1.1 / F1.2 — the manifest is the record of what entered inference ------------------
async def test_manifest_enumerates_every_byte_of_the_real_prompt(state) -> None:
    workspace, run, agent_instance_id = await _run_with_agent(state, "manifest")
    system_prompt = "Agent instructions.\n\nRuntime capabilities:\n- fs.read: read files"
    prompt_messages = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content="first operator turn"),
        ChatMessage(role="assistant", content="first assistant answer"),
        ChatMessage(role="user", content="Design the execution result envelope."),
    ]
    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message="Design the execution result envelope.",
        prompt_messages=prompt_messages,
        correlation_id="corr_manifest",
    )
    manifest = assembly.manifest
    by_type = {source.source_type for source in manifest.sources}
    assert {"system_prompt", "conversation_history", "user_message"} <= by_type

    # Every message that goes on the wire is enumerated, and the composed system prompt
    # (tool catalog and all) is a manifest source rather than an invisible addition.
    system_source = next(s for s in manifest.sources if s.source_type == "system_prompt")
    assert system_source.content == system_prompt
    history = [s for s in manifest.sources if s.source_type == "conversation_history"]
    assert [s.content for s in history] == [
        "first operator turn",
        "first assistant answer",
    ]

    # The manifest total covers the whole prompt instead of a subset of it. It is
    # deliberately conservative: never lower than the rendered prompt estimate.
    wire_tokens = estimate_message_tokens(assembly.messages)
    assert manifest.total_estimated_tokens >= wire_tokens
    assert manifest.metadata["wire_estimated_tokens"] == wire_tokens
    assert manifest.metadata["prompt_enumerated"] is True

    # And the returned prompt is the prompt: same content, correct order, plus the
    # reference block, which is itself an enumerated source.
    reference_free = [
        message.content
        for message in assembly.messages
        if not message.content.startswith("Reference material follows")
    ]
    assert reference_free == [message.content for message in prompt_messages]
    assert len(assembly.messages) - len(reference_free) == len(
        [s for s in manifest.sources if s.source_type == "context_envelope"]
    )
    assert state.store.get_context_manifest(manifest.context_id)["context_id"] == (
        manifest.context_id
    )


async def test_manifest_accounts_for_the_reference_block_framing(state) -> None:
    workspace, run, agent_instance_id = await _run_with_agent(state, "envelope")
    state.memory.update(
        state.memory.create_candidate(
            workspace.id, "workspace", "semantic", "Envelopes must be structured.", []
        )["id"],
        content="Envelopes must be structured.",
        namespace="workspace",
        kind="semantic",
        state="accepted",
    )
    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message="envelopes",
        prompt_messages=[
            ChatMessage(role="system", content="Agent instructions."),
            ChatMessage(role="user", content="envelopes"),
        ],
        memory_query="Envelopes",
        correlation_id="corr_envelope",
    )
    envelope = [
        source for source in assembly.manifest.sources if source.source_type == "context_envelope"
    ]
    assert len(envelope) == 1
    assert envelope[0].token_estimate > 0
    # The reference block is a real system message and its framing is budgeted.
    assert len(assembly.messages) == 3
    assert assembly.messages[1].role == "system"
    assert "Reference material follows" in assembly.messages[1].content
    assert assembly.manifest.total_estimated_tokens >= estimate_message_tokens(assembly.messages)


async def test_budget_evicts_history_before_the_mandatory_prompt(state) -> None:
    workspace, run, agent_instance_id = await _run_with_agent(state, "budget")
    filler = "old context. " * 400
    prompt_messages = [
        ChatMessage(role="system", content="Agent instructions."),
        *[
            ChatMessage(role="user" if index % 2 == 0 else "assistant", content=filler)
            for index in range(10)
        ],
        ChatMessage(role="user", content="the current operator question"),
    ]
    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message="the current operator question",
        prompt_messages=prompt_messages,
        max_input_tokens=3_000,
        reserved_output_tokens=500,
        correlation_id="corr_budget",
    )
    manifest = assembly.manifest
    available = 3_000 - 500
    # The budget now gates the prompt that is actually sent, not a manifest subset.
    assert manifest.total_estimated_tokens <= available
    assert estimate_message_tokens(assembly.messages) <= available
    assert manifest.omitted_sources
    assert all(item["reason"].startswith("token_budget") for item in manifest.omitted_sources)
    # Mandatory sources survive; only replayed history is evicted.
    contents = [message.content for message in assembly.messages]
    assert contents[0] == "Agent instructions."
    assert contents[-1] == "the current operator question"
    kept_history = [
        source for source in manifest.sources if source.source_type == "conversation_history"
    ]
    assert len(kept_history) < 10


async def test_budget_reduces_an_oversized_operator_message_without_losing_its_end(
    state,
) -> None:
    """An oversized operator message is cut from the middle, never from the tail.

    This previously asserted the message ended with the truncation marker — that is,
    that the *end of the operator's message had been deleted*. A live 99 422-character
    turn showed what that costs: the question was at the end, the model never saw it,
    answered the report instead, and the turn reported success. The reduction still has
    to happen and still has to be recorded; what changed is which end survives.
    """

    workspace, run, agent_instance_id = await _run_with_agent(state, "truncate")
    opening = "OPENING-MARKER "
    closing = " CLOSING-MARKER: what is the answer?"
    huge = opening + "x" * 60_000 + closing
    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message=huge,
        prompt_messages=[
            ChatMessage(role="system", content="Agent instructions."),
            ChatMessage(role="user", content=huge),
        ],
        max_input_tokens=2_000,
        reserved_output_tokens=200,
        correlation_id="corr_truncate",
    )
    user_source = next(
        source for source in assembly.manifest.sources if source.source_type == "user_message"
    )
    assert "budget_truncated" in user_source.transformations
    assert "budget_middle_elided" in user_source.transformations
    # Both ends survive; the gap between them is marked so the model is not misled into
    # reading spliced text as contiguous.
    assert user_source.content.startswith(opening)
    assert user_source.content.endswith(closing)
    assert "CONTEXT ELIDED" in user_source.content
    assert assembly.messages[-1].content == user_source.content
    assert estimate_message_tokens(assembly.messages) <= 2_000 - 200
    # The loss is reported, and reported as a loss of a *mandatory* source.
    assert assembly.instruction_degraded
    loss = assembly.degradations[0]
    assert loss["reason"] == "token_budget_truncated"
    assert loss["dropped_tokens"] > 0
    assert loss["retained_tail_tokens"] > 0


async def test_budget_failure_is_raised_rather_than_silently_overflowed(state) -> None:
    workspace, run, agent_instance_id = await _run_with_agent(state, "overflow")
    with pytest.raises(ContextBudgetExceeded):
        await state.context.assemble(
            run_id=run.id,
            agent_instance_id=agent_instance_id,
            model_profile="logical/general",
            instructions="Agent instructions.",
            user_message="hello",
            prompt_messages=[
                ChatMessage(role="system", content="y" * 30_000),
                ChatMessage(role="user", content="hello"),
            ],
            max_input_tokens=1_000,
            reserved_output_tokens=100,
            correlation_id="corr_overflow",
        )


# F1.3 — the persisted authority label is the label the model sees -------------------
def test_reference_block_renders_the_stored_instruction_authority() -> None:
    from punty.context.engine import render_context_reference

    manifest = ContextManifest(
        context_id="ctx_test",
        workspace_id="ws_test",
        run_id="run_test",
        agent_instance_id="agent_test",
        model_profile="logical/general",
        max_input_tokens=1_000,
        reserved_output_tokens=100,
        total_estimated_tokens=10,
        sources=[
            ContextSource(
                source_id="ctxsrc_1",
                source_type="memory",
                reference="memory:mem_1",
                title="Memory",
                content="stored content",
                trust="workspace",
                instruction_authority="reference_only",
            )
        ],
        created_at="2026-01-01T00:00:00Z",
    )
    rendered = render_context_reference(manifest)
    assert rendered is not None
    assert '"instruction_authority": "reference_only"' in rendered


async def test_supplemental_sources_may_not_carry_instruction_authority(state) -> None:
    """The downgrade is enforced when a source is admitted, not papered over at render."""

    workspace, run, agent_instance_id = await _run_with_agent(state, "authority")
    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message="question",
        prompt_messages=[
            ChatMessage(role="system", content="Agent instructions."),
            ChatMessage(role="user", content="question"),
        ],
        correlation_id="corr_authority",
    )
    for source in assembly.manifest.sources:
        if source.source_type in {"instructions", "system_prompt", "user_message"}:
            continue
        if source.source_type == "context_envelope":
            continue
        assert source.instruction_authority == "content_only"


# F2.1 / F2.2 / F2.3 — governed, evented memory mutation ------------------------------
async def test_memory_update_rejects_an_unknown_state(state) -> None:
    from punty.api.routers.core import create_memory, update_memory

    workspace = state.store.create_workspace(
        "memstate", str(state.settings.workspace_root / "memstate")
    )
    item = await create_memory(workspace.id, {"content": "a governed memory"}, state)
    with pytest.raises(InvalidDefinition):
        await update_memory(item["id"], {"state": "totally-bogus"}, state)
    assert state.store.get_memory_item(item["id"])["state"] == "candidate"


async def test_memory_state_validation_covers_the_http_surface(harness_env) -> None:
    from fastapi.testclient import TestClient

    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "memhttp"}).json()
        created = client.post(
            f"/api/v1/workspaces/{workspace['id']}/memory",
            json={"content": "http memory"},
        )
        assert created.status_code == 201
        memory_id = created.json()["id"]
        rejected = client.put(f"/api/v1/memory/{memory_id}", json={"state": "totally-bogus"})
        assert rejected.status_code == 422
        assert (
            client.get(f"/api/v1/workspaces/{workspace['id']}/memory").json()[0]["state"]
            == "candidate"
        )
        assert (
            client.post(
                f"/api/v1/workspaces/{workspace['id']}/memory",
                json={"content": "bad state", "state": "nope"},
            ).status_code
            == 422
        )


async def test_memory_mutations_emit_canonical_events(state) -> None:
    from punty.api.routers.core import create_memory, delete_memory, update_memory

    workspace = state.store.create_workspace(
        "memevents", str(state.settings.workspace_root / "memevents")
    )
    before = len(state.journal.list_workspace(workspace.id, limit=1_000))
    item = await create_memory(
        workspace.id, {"content": "operators prefer structured envelopes"}, state
    )
    await update_memory(item["id"], {"state": "accepted"}, state)
    await update_memory(item["id"], {"content": "revised guidance"}, state)
    await update_memory(item["id"], {"state": "archived"}, state)
    await delete_memory(item["id"], state)
    events = state.journal.list_workspace(workspace.id, limit=1_000)
    assert len(events) > before
    kinds = [event.event_kind for event in events if event.event_kind.startswith("memory.")]
    assert kinds == [
        "memory.candidate_created",
        "memory.approved",
        "memory.version_created",
        "memory.version_created",
        "memory.deleted",
    ]
    for event in events:
        if event.event_kind.startswith("memory."):
            assert event.aggregate.type == "memory"
            assert event.aggregate.id == item["id"]
    # F2.3: a hard SQL delete leaves the journal as the only durable record, so it has
    # to carry enough to prove what was retracted.
    tombstone = next(event for event in events if event.event_kind == "memory.deleted")
    assert tombstone.payload["tombstone"] is True
    assert tombstone.payload["previous_state"] == "archived"
    assert tombstone.payload["content_digest"]
    assert "revised guidance" not in str(tombstone.payload)


async def test_agent_memory_tool_emits_exactly_one_transition_event(state) -> None:
    """The tool path and the HTTP path share one emitter; neither double-counts."""

    workspace = state.store.create_workspace(
        "memtool", str(state.settings.workspace_root / "memtool")
    )
    run = state.store.create_run(workspace.id, "tool run", "root-architect", "logical/general", 1.0)
    authority = HookInvocationContext(
        workspace_id=workspace.id,
        run_id=run.id,
        actor_type="agent",
        actor_id="agentinst_test",
        correlation_id="corr_tool_memory",
        causation_id="toolcall_test",
    )
    item = await state.memory.create_candidate_governed(
        workspace.id,
        "workspace",
        "semantic",
        "tool written memory",
        [],
        authority=authority,
    )
    await state.memory.update_governed(
        item["id"],
        content=item["content"],
        namespace=item["namespace"],
        kind=item["kind"],
        state="accepted",
        authority=authority,
    )
    kinds = [
        event.event_kind
        for event in state.journal.list_workspace(workspace.id, limit=1_000)
        if event.event_kind.startswith("memory.")
    ]
    assert kinds == ["memory.candidate_created", "memory.approved"]
    approved = next(
        event
        for event in state.journal.list_workspace(workspace.id, limit=1_000)
        if event.event_kind == "memory.approved"
    )
    assert approved.actor.type == "agent"
    # ``causation_id`` is a link into the event journal, so a tool-call id may not
    # occupy it; the reference is preserved as payload provenance instead.
    assert approved.causation_id is None
    assert approved.payload["cause_ref"] == "toolcall_test"


# F2.4 — the accepted filter is part of retrieval, not a post-filter ------------------
async def test_accepted_memories_survive_a_page_full_of_candidates(state) -> None:
    workspace, run, agent_instance_id = await _run_with_agent(state, "retrieval")
    accepted = state.memory.create_candidate(
        workspace.id, "workspace", "semantic", "envelope rule: results are structured", []
    )
    state.memory.update(
        accepted["id"],
        content=accepted["content"],
        namespace="workspace",
        kind="semantic",
        state="accepted",
    )
    for index in range(20):
        state.memory.create_candidate(
            workspace.id, "workspace", "semantic", f"envelope candidate {index}", []
        )
    hits = state.memory.search(workspace.id, "envelope", limit=8, states={"accepted"})
    assert [item["id"] for item in hits] == [accepted["id"]]

    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message="envelope",
        prompt_messages=[
            ChatMessage(role="system", content="Agent instructions."),
            ChatMessage(role="user", content="envelope"),
        ],
        memory_query="envelope",
        correlation_id="corr_retrieval",
    )
    references = {
        source.reference for source in assembly.manifest.sources if source.source_type == "memory"
    }
    assert references == {f"memory:{accepted['id']}"}


# F2.5 — memory is redacted on the way into inference ---------------------------------
async def test_accepted_memory_is_redacted_before_it_reaches_the_prompt(state) -> None:
    workspace, run, agent_instance_id = await _run_with_agent(state, "redaction")
    # Assembled at runtime so the repository never contains a credential-shaped
    # literal. The redactor still sees a real `sk-` key and must remove it.
    secret = "sk-" + "live-abcdef0123456789abcdef"
    item = state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        f'deploy hook uses api_key="{secret}" for the staging gateway',
        [],
    )
    state.memory.update(
        item["id"],
        content=item["content"],
        namespace="workspace",
        kind="semantic",
        state="accepted",
    )
    assembly = await state.context.assemble(
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        model_profile="logical/general",
        instructions="Agent instructions.",
        user_message="deploy hook",
        prompt_messages=[
            ChatMessage(role="system", content="Agent instructions."),
            ChatMessage(role="user", content="deploy hook"),
        ],
        memory_query="deploy hook",
        correlation_id="corr_redaction",
    )
    memory_source = next(
        source for source in assembly.manifest.sources if source.source_type == "memory"
    )
    assert secret not in memory_source.content
    assert "redacted" in memory_source.transformations
    assert all(secret not in message.content for message in assembly.messages)
    # The authoritative row is untouched; redaction is an injection-time transformation.
    assert secret in state.store.get_memory_item(item["id"])["content"]


# F3.1 — the derived index is rebuildable and its staleness is visible -----------------
def test_lancedb_index_rebuilds_from_the_authority_store(state, tmp_path: Path) -> None:
    from punty.memory.lance import LanceMemoryIndex
    from punty.memory.store import MemoryStore

    workspace = state.store.create_workspace("lance", str(state.settings.workspace_root / "lance"))
    for index in range(3):
        state.memory.create_candidate(
            workspace.id, "workspace", "semantic", f"indexable memory {index}", []
        )
    uri = str(tmp_path / "lance")
    index_a = LanceMemoryIndex(uri)
    if not index_a.health()["connected"]:  # pragma: no cover - lancedb not installed
        pytest.skip("lancedb is not available in this environment")
    indexed = MemoryStore(state.store, index_a)

    # An index that arrives after the memories exist starts empty and therefore stale.
    health = indexed.index_health(workspace.id)
    assert health["derived"] is True
    assert health["rebuildable"] is True
    assert health["authority"] == "sql"
    assert health["stale"] is True

    result = indexed.rebuild_index(workspace.id)
    assert result["rebuilt"] is True
    assert result["indexed_rows"] == 3
    assert indexed.index_health(workspace.id)["stale"] is False
    assert index_a.search(workspace.id, "indexable", None, 10)

    # Losing the Lance directory must be recoverable, not permanent divergence.
    import shutil

    shutil.rmtree(uri)
    index_b = LanceMemoryIndex(uri)
    recovered = MemoryStore(state.store, index_b)
    assert recovered.index_health(workspace.id)["stale"] is True
    assert recovered.rebuild_index(workspace.id)["indexed_rows"] == 3
    assert recovered.index_health(workspace.id)["stale"] is False


def test_index_health_reports_an_unconfigured_index_as_optional(state) -> None:
    health = state.memory.index_health()
    assert health["configured"] is False
    assert health["derived"] is True
    assert health["rebuildable"] is True
    assert health["stale"] is False
    assert "SQL retrieval is authoritative" in health["staleness_reason"]


def test_cli_exposes_a_memory_reindex_command(state, capsys) -> None:
    import json

    from punty.cli import main

    assert main(["memory", "index-status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["rebuildable"] is True
    assert main(["memory", "reindex"]) == 0
    rebuild = json.loads(capsys.readouterr().out)
    assert rebuild["rebuilt"] is False
    assert "LanceDB" in rebuild["reason"] or "not configured" in rebuild["reason"]


# F4.1 — knowledge-base settings govern memory ----------------------------------------
async def test_read_only_knowledge_base_blocks_memory_writes(state) -> None:
    from punty.api.routers.core import create_knowledge_base, create_memory

    workspace = state.store.create_workspace(
        "kbread", str(state.settings.workspace_root / "kbread")
    )
    await create_knowledge_base(
        workspace.id,
        KnowledgeBaseCreate(name="Frozen memory", memory_write_mode="read_only"),
        state,
    )
    with pytest.raises(PolicyDenied, match="read-only"):
        await create_memory(workspace.id, {"content": "should not persist"}, state)
    assert state.store.search_memory(workspace.id, "", None, 10) == []


async def test_knowledge_base_write_mode_decides_the_landing_state(state) -> None:
    from punty.api.routers.core import create_knowledge_base, create_memory

    workspace = state.store.create_workspace(
        "kbwrite", str(state.settings.workspace_root / "kbwrite")
    )
    await create_knowledge_base(
        workspace.id,
        KnowledgeBaseCreate(name="Trusted memory", memory_write_mode="accepted"),
        state,
    )
    item = await create_memory(workspace.id, {"content": "auto accepted"}, state)
    assert item["state"] == "accepted"


async def test_detached_knowledge_base_stops_governing(state) -> None:
    from punty.api.routers.core import (
        create_knowledge_base,
        create_memory,
        update_knowledge_base,
    )

    workspace = state.store.create_workspace(
        "kbdetach", str(state.settings.workspace_root / "kbdetach")
    )
    knowledge_base = await create_knowledge_base(
        workspace.id,
        KnowledgeBaseCreate(name="Frozen memory", memory_write_mode="read_only"),
        state,
    )
    with pytest.raises(PolicyDenied):
        await create_memory(workspace.id, {"content": "blocked"}, state)
    await update_knowledge_base(knowledge_base["id"], KnowledgeBaseUpdate(attached=False), state)
    assert (await create_memory(workspace.id, {"content": "allowed"}, state))["state"] == (
        "candidate"
    )


async def test_knowledge_base_permissions_and_limit_govern_retrieval(state) -> None:
    from punty.api.routers.core import create_knowledge_base, update_knowledge_base

    workspace, run, agent_instance_id = await _run_with_agent(state, "kbretrieval")
    for index in range(4):
        item = state.memory.create_candidate(
            workspace.id, "workspace", "semantic", f"retrievable rule {index}", []
        )
        state.memory.update(
            item["id"],
            content=item["content"],
            namespace="workspace",
            kind="semantic",
            state="accepted",
        )

    async def memory_sources() -> list[Any]:
        assembly = await state.context.assemble(
            run_id=run.id,
            agent_instance_id=agent_instance_id,
            model_profile="logical/general",
            instructions="Agent instructions.",
            user_message="retrievable",
            prompt_messages=[
                ChatMessage(role="system", content="Agent instructions."),
                ChatMessage(role="user", content="retrievable"),
            ],
            memory_query="retrievable",
            correlation_id="corr_kb_retrieval",
        )
        return [s for s in assembly.manifest.sources if s.source_type == "memory"]

    assert len(await memory_sources()) == 4
    knowledge_base = await create_knowledge_base(
        workspace.id,
        KnowledgeBaseCreate(name="Bounded", retrieval={"limit": 2}),
        state,
    )
    assert len(await memory_sources()) == 2
    await update_knowledge_base(
        knowledge_base["id"], KnowledgeBaseUpdate(retrieval={"limit": 2}), state
    )
    # Revoking read removes memory from inference entirely.
    state.store.update_knowledge_base(knowledge_base["id"], attached=True)
    denied = state.store.create_knowledge_base(
        workspace.id,
        name="No read",
        kind="memory",
        source="workspace-memory",
        permissions=[],
        retrieval={},
        memory_write_mode="candidate",
    )
    assert denied["permissions"] == []
    assert await memory_sources() == []


# F4.2 / F4.3 / F4.4 — knowledge-base lifecycle is real work with real events ----------
async def test_knowledge_base_lifecycle_emits_events_and_reindexes(state) -> None:
    from punty.api.routers.core import (
        create_knowledge_base,
        get_knowledge_base,
        update_knowledge_base,
    )

    workspace = state.store.create_workspace(
        "kbevents", str(state.settings.workspace_root / "kbevents")
    )
    knowledge_base = await create_knowledge_base(
        workspace.id, KnowledgeBaseCreate(name="Decisions"), state
    )
    updated = await update_knowledge_base(
        knowledge_base["id"],
        KnowledgeBaseUpdate(memory_write_mode="accepted", reindex=True),
        state,
    )
    kinds = [
        event.event_kind
        for event in state.journal.list_workspace(workspace.id, limit=1_000)
        if event.event_kind.startswith("knowledge")
    ]
    assert kinds == [
        "knowledge_base.created",
        "knowledge_base.updated",
        "knowledge.ingestion_started",
        # Without a configured LanceDB index there is nothing to rebuild, and that is
        # reported as a failed ingestion instead of a silent success.
        "knowledge.ingestion_failed",
    ]
    assert updated["reindex"]["rebuilt"] is False
    assert updated["reindex"]["authoritative_rows"] == 0
    assert updated["effective_memory_policy"]["write_mode"] == "accepted"
    assert updated["index"]["rebuildable"] is True

    fetched = get_knowledge_base(knowledge_base["id"], state)
    assert fetched["id"] == knowledge_base["id"]
    assert fetched["governs_workspace_memory"] is True
    changed = next(
        event
        for event in state.journal.list_workspace(workspace.id, limit=1_000)
        if event.event_kind == "knowledge_base.updated"
    )
    assert changed.payload["changed"]["memory_write_mode"] == {
        "from": "candidate",
        "to": "accepted",
    }
    assert changed.payload["reindex_requested"] is True


async def test_reindex_rebuilds_the_real_index_when_one_is_configured(
    state, tmp_path: Path
) -> None:
    from punty.api.routers.core import create_knowledge_base, update_knowledge_base
    from punty.memory.lance import LanceMemoryIndex

    workspace = state.store.create_workspace(
        "kbreindex", str(state.settings.workspace_root / "kbreindex")
    )
    for index in range(2):
        state.memory.create_candidate(
            workspace.id, "workspace", "semantic", f"reindexable {index}", []
        )
    lance = LanceMemoryIndex(str(tmp_path / "lance"))
    if not lance.health()["connected"]:  # pragma: no cover - lancedb not available
        pytest.skip("lancedb is not available in this environment")
    state.memory.index = lance
    knowledge_base = await create_knowledge_base(
        workspace.id, KnowledgeBaseCreate(name="Indexed"), state
    )
    result = await update_knowledge_base(
        knowledge_base["id"], KnowledgeBaseUpdate(reindex=True), state
    )
    assert result["reindex"]["rebuilt"] is True
    assert result["reindex"]["indexed_rows"] == 2
    assert result["index"]["stale"] is False
    assert result["index"]["last_rebuild_at"]
    completed = [
        event
        for event in state.journal.list_workspace(workspace.id, limit=1_000)
        if event.event_kind == "knowledge.ingestion_completed"
    ]
    assert completed and completed[-1].payload["indexed_rows"] == 2
    state.memory.index = None


def test_live_turn_manifest_covers_the_tokens_the_model_actually_received(
    harness_env,
) -> None:
    """The defect this pins: a manifest reporting fewer tokens than inference consumed.

    The runtime's own conservative estimator over-counts characters, so a manifest that
    genuinely enumerates the prompt can never report *fewer* tokens than the gateway
    records for the same turn. Before every prompt byte was a manifest source, it did.
    """

    import time

    from fastapi.testclient import TestClient

    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "live-manifest"}).json()
        run = client.post(
            f"/api/v1/workspaces/{workspace['id']}/runs", json={"title": "Manifest run"}
        ).json()
        for turn in range(2):
            assert (
                client.post(
                    f"/api/v1/runs/{run['id']}/messages",
                    json={"content": f"turn {turn}: design the result envelope", "mode": "execute"},
                ).status_code
                == 202
            )
            for _ in range(120):
                events = client.get(f"/api/v1/runs/{run['id']}/events/snapshot").json()
                if sum(e["event_kind"] == "turn.completed" for e in events) > turn:
                    break
                time.sleep(0.05)
    manifests = [e for e in events if e["event_kind"] == "context.manifest_created"]
    usages = [e for e in events if e["event_kind"] == "model.usage_recorded"]
    assert manifests and usages
    for manifest_event in manifests:
        assert manifest_event["payload"]["prompt_enumerated"] is True
    root_usage = [
        usage for usage in usages if usage["agent_instance_id"] == manifests[0]["agent_instance_id"]
    ]
    assert root_usage
    largest_manifest = max(m["payload"]["estimated_tokens"] for m in manifests)
    largest_input = max(usage["payload"]["input_tokens"] for usage in root_usage)
    assert largest_manifest >= largest_input


def test_estimator_is_shared_between_manifest_and_wire_estimate() -> None:
    messages = [
        ChatMessage(role="system", content="abc"),
        ChatMessage(role="user", content="defgh"),
    ]
    assert estimate_message_tokens(messages) == estimate_tokens("abc") + estimate_tokens("defgh")
