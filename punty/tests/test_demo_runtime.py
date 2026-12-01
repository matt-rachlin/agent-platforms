import asyncio

import pytest

from punty.agents.builtins import builtins
from punty.domain import MessageCreate, RunCreate, WorkspaceCreate
from punty.ids import new_id
from punty.tools.models import (
    ToolAuthority,
    ToolConnectionCreate,
    ToolManifest,
    ToolPackageCreate,
    ToolRequest,
)


@pytest.mark.asyncio
async def test_seed_demo_execute_turn_does_not_materialize_unrelated_team(state) -> None:
    seeded = await state.control.seed_demo()
    run_id = seeded["run"].id
    for _ in range(60):
        events = state.journal.list(run_id)
        if any(event.event_kind == "turn.completed" for event in events):
            break
        await asyncio.sleep(0.05)

    assert any(
        event.event_kind == "turn.completed" and event.payload["status"] == "executed"
        for event in events
    )
    assert state.store.list_tasks(run_id) == []
    assert state.store.list_agent_instances(run_id)
    assert state.store.list_team_instances(run_id) == []
    assert state.store.list_approvals(run_id=run_id) == []
    assert state.journal.verify_chain(run_id) == (True, None)


@pytest.mark.asyncio
async def test_discuss_mode_answers_without_materializing_execution_fixture(state) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="discussion"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Discussion"))

    await state.control.send_message(
        run.id, MessageCreate(content="Reply conversationally", mode="discuss")
    )
    for _ in range(60):
        events = state.journal.list(run.id)
        if any(event.event_kind == "turn.completed" for event in events):
            break
        await asyncio.sleep(0.05)

    assert any(event.event_kind == "agent.message_sent" for event in events)
    assert any(
        event.event_kind == "turn.completed" and event.payload["status"] == "discussed"
        for event in events
    )
    assert state.store.list_tasks(run.id) == []
    assert state.store.list_approvals(run_id=run.id) == []


@pytest.mark.asyncio
async def test_demo_runtime_uses_live_ceiling_for_post_startup_connector(state) -> None:
    async def handler(**_: object) -> dict[str, bool]:
        return {"ok": True}

    state.tool_platform.register_handler("runtime.live", handler)
    connection = state.tool_platform.create_connection(
        ToolConnectionCreate(
            name="Runtime live connection",
            provider="runtime-test",
            transport="native",
            authorities={ToolAuthority.READ},
        )
    )
    tool = ToolManifest(
        name="runtime.live_read",
        version="1.0.0",
        title="Runtime live read",
        description="Verify runtime authority added after application startup.",
        source="test",
        input_schema={
            "type": "object",
            "required": ["connection_id"],
            "properties": {"connection_id": {"type": "string"}},
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
            "additionalProperties": False,
        },
        execution_backend="connector",
        side_effect="external_read",
        idempotency="idempotent",
        retry_safe=True,
        timeout_seconds=10,
        network_scope={"profile": "allowlisted"},
        adapter="runtime.live",
        required_authority=ToolAuthority.READ,
        metadata={"connection_required": True},
    )
    state.tool_platform.create_package(
        ToolPackageCreate(name="runtime-live", version="1.0.0", manifests=[tool])
    )
    definition = state.agent_registry.register(
        {
            **builtins()[0],
            "name": "runtime-live-agent",
            "title": "Runtime live agent",
            "capabilities": {
                **builtins()[0]["capabilities"],
                "tools": [tool.name],
                "connection_ids": [connection.id],
                "maximum_side_effect": "external_read",
            },
            "workspace": {
                **builtins()[0]["workspace"],
                "network_profile": "connection_allowlist",
            },
            "delegation": {**builtins()[0]["delegation"], "may_spawn": False},
        }
    )
    workspace = await state.control.create_workspace(WorkspaceCreate(name="runtime-live"))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Runtime live", root_agent_definition_id=definition["id"]),
    )
    compiled = await state.runtime._ensure_root(run.id, "corr_runtime_live")

    assert state.runtime._root_grants is state.policy.global_ceiling
    assert tool.name in compiled.grants.tools
    assert connection.id in compiled.grants.connection_ids
    result = await state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            tool_name=tool.name,
            arguments={"connection_id": connection.id},
            correlation_id="corr_runtime_live_tool",
        ),
        compiled.grants,
    )
    assert result["result"]["structured_value"] == {"ok": True}
