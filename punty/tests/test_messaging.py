import pytest

from punty.agents.builtins import builtins
from punty.domain import AgentMessageCreate
from punty.policy.models import GrantSet


@pytest.mark.asyncio
async def test_durable_agent_message_is_separate_from_events(state) -> None:
    workspace = state.store.create_workspace("test", str(state.settings.workspace_root / "test"))
    run = state.store.create_run(workspace.id, "test", "root-architect", "logical/general", 1.0)
    ceiling = GrantSet(
        tools={t.name for t in state.tool_registry.list()},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=4,
    )
    root = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr",
    )
    worker = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[2],
        parent_agent_instance_id=root.instance.id,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr",
    )
    message = await state.messaging.send(
        AgentMessageCreate(
            run_id=run.id,
            sender_agent_instance_id=root.instance.id,
            recipient_agent_instance_id=worker.instance.id,
            message_type="delegate",
            content="Implement the worker path",
            correlation_id="corr",
        )
    )
    assert message.state.value == "delivered"
    assert state.messaging.mailbox(run.id, worker.instance.id)[0].id == message.id
    kinds = [event.event_kind for event in state.journal.list(run.id, limit=100)]
    assert "agent.message_sent" in kinds and "agent.message_delivered" in kinds
