"""Shared construction helpers for model gateway tests.

Not a test module: pytest only collects ``test_*.py``.
"""

from __future__ import annotations

from typing import Any

from punty.ids import new_id
from punty.models.base import ChatMessage, ModelRequest, ModelRequirements
from punty.policy.models import GrantSet


async def make_run_and_agent(state: Any, name: str = "models") -> tuple[Any, str]:
    """Create a workspace, run, and one agent instance to attribute usage to."""
    from punty.agents.builtins import builtins

    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(workspace.id, name, "root-architect", "logical/general", 5.0)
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
        correlation_id=new_id("corr"),
    )
    return run, compiled.instance.id


def make_request(
    run: Any,
    agent_instance_id: str,
    *,
    profile: str = "logical/general",
    prompt: str = "Reply in one short sentence.",
    requirements: ModelRequirements | None = None,
    metadata: dict[str, Any] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> ModelRequest:
    return ModelRequest(
        request_id=new_id("modelreq"),
        workspace_id=run.workspace_id,
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        profile=profile,
        messages=[ChatMessage(role="user", content=prompt)],
        requirements=requirements or ModelRequirements(min_context_tokens=8_000),
        response_schema=response_schema,
        metadata=metadata or {},
    )


def events_of_kind(state: Any, run_id: str, kind: str) -> list[dict[str, Any]]:
    return [event for event in read_events(state, run_id) if event["event_kind"] == kind]


def read_events(state: Any, run_id: str) -> list[dict[str, Any]]:
    import json

    with state.store.transaction() as conn:
        rows = conn.execute(
            "SELECT event_kind, payload_json, agent_instance_id, correlation_id "
            "FROM events WHERE run_id=? ORDER BY sequence",
            (run_id,),
        ).fetchall()
    return [
        {
            "event_kind": row["event_kind"],
            "payload": json.loads(row["payload_json"]),
            "agent_instance_id": row["agent_instance_id"],
            "correlation_id": row["correlation_id"],
        }
        for row in rows
    ]
