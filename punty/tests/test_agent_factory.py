import subprocess
from pathlib import Path

import pytest

from punty.agents.builtins import builtins
from punty.errors import PolicyDenied
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.tools.models import ToolRequest


@pytest.mark.asyncio
async def test_factory_creates_bounded_dynamic_agent(state) -> None:
    workspace = state.store.create_workspace("test", str(state.settings.workspace_root / "test"))
    run = state.store.create_run(workspace.id, "test", "root-architect", "logical/general", 2.0)
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list()},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=4,
    )
    definition = next(item for item in builtins() if item["name"] == "worker-engineer")
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_factory",
    )
    assert compiled.instance.name == "worker-engineer"
    assert "shell.exec" not in compiled.grants.tools
    assert compiled.definition["workspace"]["mode"] == "isolated_copy"
    assert compiled.grants.allow_network is False
    assert Path(compiled.instance.workspace_path).is_dir()


def test_workspace_authority_allows_only_the_governed_worktree_root(state) -> None:
    worktree = state.settings.git_worktree_root / "workspace" / "agent"

    assert state.workspace.authorize_workspace_root(worktree) == worktree.resolve()
    assert state.settings.data_dir.resolve() not in state.workspace.allowed_roots


@pytest.mark.asyncio
async def test_factory_materializes_independent_git_workspace_for_agent_tools(
    state,
) -> None:
    source = state.settings.workspace_root / "operator-repository"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "--", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "Harness Test"], check=True)
    subprocess.run(
        ["git", "-C", str(source), "config", "user.email", "harness@example.invalid"],
        check=True,
    )
    (source / "app.py").write_text("def original():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source), "add", "--", "app.py"], check=True)
    subprocess.run(
        ["git", "-C", str(source), "commit", "--no-verify", "-q", "-m", "initial"],
        check=True,
    )
    source_head = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    workspace = state.store.create_workspace("repository", str(source))
    run = state.store.create_run(
        workspace.id, "repository tools", "worker-engineer", "logical/general", 2.0
    )
    task = state.store.create_task(run.id, "Implement change", "Update app.py", 1)
    definition = next(item for item in builtins() if item["name"] == "worker-engineer")
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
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
        correlation_id="corr_materialized_repository",
        task_id=task.id,
    )
    isolated = Path(compiled.instance.workspace_path)
    assert isolated != source
    assert (isolated / ".git").is_file()
    assert compiled.instance.worktree_id is not None
    worktree = state.git.get_worktree(compiled.instance.worktree_id)
    assert worktree.task_id == task.id
    assert worktree.writable is True
    assert (isolated / "app.py").read_text(encoding="utf-8") == ("def original():\n    return 1\n")

    async def invoke(name: str, arguments: dict[str, object]) -> dict[str, object]:
        return await state.tool_broker.invoke(
            ToolRequest(
                tool_call_id=new_id("toolcall"),
                workspace_id=workspace.id,
                run_id=run.id,
                agent_instance_id=compiled.instance.id,
                tool_name=name,
                arguments=arguments,
                correlation_id="corr_materialized_repository",
            ),
            compiled.grants,
        )

    status = await invoke("git.status", {})
    assert status["result"]["status"] == "succeeded"  # type: ignore[index]
    search = await invoke("code.search", {"query": "original", "path": "."})
    matches = search["result"]["structured_value"]["result"]["matches"]  # type: ignore[index]
    assert matches[0]["path"] == "app.py"

    (isolated / "app.py").write_text("def changed():\n    return 2\n", encoding="utf-8")
    staged = await invoke("git.stage", {"paths": ["app.py"]})
    assert staged["result"]["status"] == "succeeded"  # type: ignore[index]
    committed = await invoke("git.commit", {"message": "isolated change"})
    assert committed["result"]["status"] == "succeeded"  # type: ignore[index]
    trailers = committed["result"]["structured_value"]["result"]["trailers"]  # type: ignore[index]
    assert trailers["Punty-Task"] == task.id
    assert (source / "app.py").read_text(encoding="utf-8") == ("def original():\n    return 1\n")
    current_source_head = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert current_source_head == source_head


@pytest.mark.asyncio
async def test_factory_refuses_persisted_workspace_outside_operator_allowlist(state) -> None:
    workspace = state.store.create_workspace("forged", "/etc")
    run = state.store.create_run(
        workspace.id, "forged root", "worker-engineer", "logical/general", 2.0
    )
    definition = next(item for item in builtins() if item["name"] == "worker-engineer")
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
    )
    with pytest.raises(PolicyDenied, match="PUNTY_WORKSPACE_ALLOWED_ROOTS"):
        await state.agent_factory.instantiate(
            run_id=run.id,
            definition=definition,
            parent_agent_instance_id=None,
            workspace_grants=ceiling,
            parent_grants=ceiling,
            operator_grants=ceiling,
            correlation_id="corr_refused_workspace",
        )


@pytest.mark.asyncio
async def test_read_only_reviewer_gets_read_only_linked_worktree(state) -> None:
    workspace = state.store.create_workspace(
        "review", str(state.settings.workspace_root / "review")
    )
    run = state.store.create_run(
        workspace.id, "review", "security-reviewer", "logical/general", 2.0
    )
    ceiling = GrantSet(
        tools={tool.name for tool in state.tool_registry.list() if tool.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
    )
    definition = next(item for item in builtins() if item["name"] == "security-reviewer")

    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_read_only_reviewer",
    )

    assert compiled.grants.writable_paths == set()
    assert compiled.instance.worktree_id is not None
    assert state.git.get_worktree(compiled.instance.worktree_id).writable is False
    request = ToolRequest(
        tool_call_id=new_id("toolcall"),
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=compiled.instance.id,
        tool_name="git.status",
        arguments={},
        correlation_id="corr_read_only_reviewer",
    )
    envelope, decision = await state.tool_broker.authorize(request, compiled.grants)
    assert decision["allowed"] is True
    assert envelope is not None
    assert envelope.workspace_mount.access == "read_only"
    assert envelope.workspace_mount.worktree_id == compiled.instance.worktree_id
