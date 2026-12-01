import pytest

from punty.agents.builtins import builtins
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.runtime.tool_loop import eligible_tool_manifests
from punty.tools.models import ToolRequest


@pytest.mark.asyncio
async def test_native_workspace_tool_passes_through_broker(state) -> None:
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
    agent = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[2],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr",
    )
    result = await state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent.instance.id,
            tool_name="workspace.write",
            arguments={"path": "hello.txt", "content": "hello"},
            correlation_id="corr",
        ),
        agent.grants,
    )
    assert result["result"]["status"] == "succeeded"
    assert (
        state.workspace.read_text(
            __import__("pathlib").Path(agent.instance.workspace_path), "hello.txt"
        )
        == "hello"
    )
    jobs = state.store.list_execution_jobs(run.id)
    assert jobs[0]["backend"] == "native" and jobs[0]["state"] == "succeeded"


@pytest.mark.asyncio
async def test_agent_managed_task_updates_durable_board_and_canonical_events(state) -> None:
    workspace = state.store.create_workspace(
        "task-test", str(state.settings.workspace_root / "task-test")
    )
    run = state.store.create_run(
        workspace.id, "task-test", "root-architect", "logical/general", 1.0
    )
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list()},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=4,
    )
    agent = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_task",
    )

    created = await state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent.instance.id,
            tool_name="task.manage",
            arguments={
                "action": "create",
                "title": "Inspect evidence",
                "description": "Keep the live task board current.",
            },
            correlation_id="corr_task",
        ),
        agent.grants,
    )
    task_id = created["result"]["structured_value"]["id"]
    await state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent.instance.id,
            tool_name="task.manage",
            arguments={"action": "update_state", "task_id": task_id, "state": "running"},
            correlation_id="corr_task",
        ),
        agent.grants,
    )

    assert state.store.get_task(task_id).state.value == "running"
    kinds = [event.event_kind for event in state.journal.list(run.id)]
    assert "task.created" in kinds
    assert "task.started" in kinds


@pytest.mark.asyncio
async def test_task_tools_are_mode_aware_and_cannot_cross_run_boundaries(state) -> None:
    workspace = state.store.create_workspace(
        "task-boundary", str(state.settings.workspace_root / "task-boundary")
    )
    other_workspace = state.store.create_workspace(
        "other-task-boundary", str(state.settings.workspace_root / "other-task-boundary")
    )
    run = state.store.create_run(
        workspace.id, "task-boundary", "root-architect", "logical/general", 1.0
    )
    other_run = state.store.create_run(
        other_workspace.id, "other-task-boundary", "root-architect", "logical/general", 1.0
    )
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list()},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=4,
    )
    agent = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_task_boundary",
    )
    foreign_task = state.store.create_task(other_run.id, "Foreign task", "", 1)

    planning_tools = eligible_tool_manifests(
        state.tool_registry.list(), agent.grants.tools, read_only=True
    )
    planning_names = {manifest.name for manifest in planning_tools}
    assert "task.list" in planning_names
    assert "task.manage" not in planning_names

    refused = await state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent.instance.id,
            tool_name="task.manage",
            arguments={
                "action": "update_state",
                "task_id": foreign_task.id,
                "state": "completed",
            },
            correlation_id="corr_task_boundary",
        ),
        agent.grants,
    )
    assert refused["result"]["status"] == "failed"
    assert refused["result"]["error"]["code"] == "PolicyDenied"
    assert state.store.get_task(foreign_task.id).state.value == "queued"


def test_builtin_agents_receive_task_board_and_shared_workspace_grants() -> None:
    root, interface, worker, reviewer = builtins()
    for definition in (root, interface, worker, reviewer):
        assert "task.list" in definition["capabilities"]["tools"]
        assert "workspace.shared_list" in definition["capabilities"]["tools"]
        assert "workspace.shared_read" in definition["capabilities"]["tools"]
    for definition in (root, interface, worker):
        assert "task.manage" in definition["capabilities"]["tools"]
        assert "workspace.promote" not in definition["capabilities"]["tools"]
    assert "task.manage" not in reviewer["capabilities"]["tools"]
    assert "workspace.promote" not in reviewer["capabilities"]["tools"]
