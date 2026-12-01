from punty.events.models import Actor, AggregateRef, EventEnvelope
from punty.runtime.conversation import conversation_messages


def _event(sequence: int, kind: str, actor_type: str, actor_id: str, content: str) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"event_{sequence}",
        event_kind=kind,
        event_version=1,
        sequence=sequence,
        global_sequence=sequence,
        occurred_at="2026-01-01T00:00:00Z",
        workspace_id="ws_test",
        run_id="run_test",
        turn_id=f"turn_{sequence}",
        task_id=None,
        agent_instance_id=None,
        aggregate=AggregateRef(type="turn", id=f"turn_{sequence}"),
        actor=Actor(type=actor_type, id=actor_id),
        correlation_id="corr_test",
        causation_id=None,
        payload={"content": content},
        metadata={},
        previous_hash=None,
        event_hash=f"hash_{sequence}",
    )


def test_conversation_reconstructs_prior_turns_and_ignores_child_agents() -> None:
    messages = conversation_messages(
        [
            _event(1, "turn.started", "operator", "user_local", "HELLO, CAN YOU READ ME?"),
            _event(2, "agent.message_sent", "agent", "root", "Yes, I can read you."),
            _event(3, "agent.message_sent", "agent", "child", "internal task result"),
            _event(4, "turn.started", "operator", "user_local", "What was my first message?"),
        ],
        system_prompt="Be helpful.",
        root_agent_id="root",
    )
    assert [(message.role, message.content) for message in messages] == [
        ("system", "Be helpful."),
        ("user", "HELLO, CAN YOU READ ME?"),
        ("assistant", "Yes, I can read you."),
        ("user", "What was my first message?"),
    ]
