from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from punty.agents.builtins import builtins
from punty.domain import WorkspaceState
from punty.errors import PolicyDenied
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.tools.models import ToolRequest
from punty.workspace.manager import WorkspaceManager


async def _tool_context(state: Any, shared_root: Path) -> tuple[Any, Any, GrantSet]:
    state.workspace.allowed_roots = tuple(
        dict.fromkeys((*state.workspace.allowed_roots, shared_root.resolve()))
    )
    shared_root.mkdir(parents=True)
    workspace = state.store.create_workspace("shared", str(shared_root))
    run = state.store.create_run(
        workspace.id, "shared tools", "shared-tools-test", "logical/general", 1.0
    )
    tool_names = {
        "workspace.shared_list",
        "workspace.shared_read",
        "task.manage",
    }
    definition = deepcopy(builtins()[0])
    definition.update({"id": None, "name": "shared-tools-test", "title": "Shared tools test"})
    definition["capabilities"]["tools"] = sorted(tool_names)
    ceiling = GrantSet(
        tools=tool_names,
        max_side_effect="workspace_write",
        readable_paths={"workspace:**", "shared_workspace:**"},
        writable_paths={"workspace:**", "shared_workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_shared",
    )
    return workspace, compiled, compiled.grants


async def _invoke(
    state: Any,
    workspace: Any,
    compiled: Any,
    grants: GrantSet,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    return await state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=compiled.instance.run_id,
            agent_instance_id=compiled.instance.id,
            tool_name=tool_name,
            arguments=arguments,
            correlation_id="corr_shared",
        ),
        grants,
    )


@pytest.mark.asyncio
async def test_shared_list_and_read_use_managed_workspace_not_agent_mount(
    state: Any, tmp_path: Path
) -> None:
    shared_root = tmp_path / "shared"
    workspace, compiled, grants = await _tool_context(state, shared_root)
    state.workspace.write_text(shared_root, "research/notes.txt", "shared evidence")
    isolated_root = Path(compiled.instance.workspace_path)
    state.workspace.write_text(isolated_root, "private.txt", "isolated draft")

    listed = await _invoke(
        state, workspace, compiled, grants, "workspace.shared_list", {"path": "."}
    )
    items = listed["result"]["structured_value"]["items"]
    assert any(item["path"] == "research/notes.txt" for item in items)
    assert not any(item["path"] == "private.txt" for item in items)

    read = await _invoke(
        state,
        workspace,
        compiled,
        grants,
        "workspace.shared_read",
        {"path": "research/notes.txt"},
    )
    assert read["result"]["structured_value"] == {
        "path": "research/notes.txt",
        "content": "shared evidence",
    }


@pytest.mark.asyncio
async def test_agent_promotion_cannot_bypass_git_integration_or_mutate_metadata(
    state: Any, tmp_path: Path
) -> None:
    shared_root = tmp_path / "shared"
    workspace, compiled, grants = await _tool_context(state, shared_root)
    isolated_root = Path(compiled.instance.workspace_path)
    state.workspace.write_text(isolated_root, "draft/report.txt", "agent draft")
    protected = shared_root / "tracked.txt"
    protected.write_text("operator content", encoding="utf-8")
    git_config = shared_root / ".git" / "config"
    config_before = git_config.read_bytes()
    main_ref = shared_root / ".git" / "refs" / "heads" / "main"
    ref_before = main_ref.read_bytes() if main_ref.exists() else None

    for target_path in ("tracked.txt", ".git/config", ".git/refs/heads/main"):
        with pytest.raises(PolicyDenied, match="workspace.promote.*disabled"):
            await _invoke(
                state,
                workspace,
                compiled,
                grants,
                "workspace.promote",
                {
                    "source_path": "draft/report.txt",
                    "target_path": target_path,
                    "overwrite": True,
                },
            )

    assert protected.read_text(encoding="utf-8") == "operator content"
    assert git_config.read_bytes() == config_before
    assert (main_ref.read_bytes() if main_ref.exists() else None) == ref_before


@pytest.mark.asyncio
async def test_shared_read_never_exposes_git_config_or_worktree_pointer(
    state: Any, tmp_path: Path
) -> None:
    shared_root = tmp_path / "shared"
    workspace, compiled, grants = await _tool_context(state, shared_root)
    sentinel = "GIT_REMOTE_CREDENTIAL_SENTINEL"
    config = shared_root / ".git" / "config"
    config.write_text(
        config.read_text(encoding="utf-8")
        + f'\n[remote "private"]\n\turl = https://user:{sentinel}@example.invalid/repo\n',
        encoding="utf-8",
    )

    refused = await _invoke(
        state,
        workspace,
        compiled,
        grants,
        "workspace.shared_read",
        {"path": ".git/config"},
    )

    assert refused["result"]["status"] == "failed"
    assert refused["result"]["error"]["code"] == "PolicyDenied"
    assert sentinel not in str(refused)


@pytest.mark.asyncio
async def test_workspace_file_authority_reserves_every_git_metadata_component(
    state: Any, tmp_path: Path
) -> None:
    root = tmp_path / "reserved-metadata"
    source_root = tmp_path / "reserved-source"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("credential sentinel", encoding="utf-8")
    source_root.mkdir()
    (source_root / "safe.txt").write_text("safe", encoding="utf-8")
    state.workspace.allowed_roots = tuple(
        dict.fromkeys((*state.workspace.allowed_roots, root.resolve(), source_root.resolve()))
    )

    with pytest.raises(PolicyDenied, match="reserved to GitWorkspaceService"):
        state.workspace.list_files(root, ".git")
    with pytest.raises(PolicyDenied, match="reserved to GitWorkspaceService"):
        state.workspace.read_text(root, ".git/config")
    with pytest.raises(PolicyDenied, match="reserved to GitWorkspaceService"):
        state.workspace.write_text(root, ".git/config", "replacement")
    with pytest.raises(PolicyDenied, match="reserved to GitWorkspaceService"):
        state.workspace.delete_file(root, ".git/config")
    with pytest.raises(PolicyDenied, match="reserved to GitWorkspaceService"):
        state.workspace.promote_file(
            source_root,
            "safe.txt",
            root,
            ".git/refs/heads/main",
            overwrite=True,
        )

    async def content() -> AsyncIterator[bytes]:
        yield b"replacement"

    with pytest.raises(PolicyDenied, match="reserved to GitWorkspaceService"):
        await state.workspace.write_stream_atomic(
            root,
            ".GIT/config",
            content(),
            overwrite=True,
            max_bytes=100,
        )
    assert (root / ".git" / "config").read_text(encoding="utf-8") == "credential sentinel"


@pytest.mark.asyncio
async def test_archived_workspace_rejects_agent_reads_and_promotion(
    state: Any, tmp_path: Path
) -> None:
    shared_root = tmp_path / "shared"
    workspace, compiled, grants = await _tool_context(state, shared_root)
    isolated_root = Path(compiled.instance.workspace_path)
    state.workspace.write_text(shared_root, "existing.txt", "retained")
    state.workspace.write_text(isolated_root, "draft.txt", "new")
    state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)

    with pytest.raises(PolicyDenied, match="archived workspaces"):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "workspace.shared_read",
            {"path": "existing.txt"},
        )
    with pytest.raises(PolicyDenied, match="archived workspaces"):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "workspace.promote",
            {
                "source_path": "draft.txt",
                "target_path": "draft.txt",
                "overwrite": False,
            },
        )
    assert (shared_root / "existing.txt").read_text(encoding="utf-8") == "retained"
    assert not (shared_root / "draft.txt").exists()


@pytest.mark.asyncio
async def test_promote_rejects_traversal_symlinks_and_oversized_sources(
    state: Any, tmp_path: Path
) -> None:
    shared_root = tmp_path / "shared"
    workspace, compiled, grants = await _tool_context(state, shared_root)
    isolated_root = Path(compiled.instance.workspace_path)
    state.workspace.write_text(isolated_root, "safe.txt", "safe")

    with pytest.raises(PolicyDenied, match="workspace.promote.*disabled"):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "workspace.promote",
            {
                "source_path": "safe.txt",
                "target_path": "../escape.txt",
                "overwrite": False,
            },
        )
    assert not (shared_root.parent / "escape.txt").exists()

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside")
    (isolated_root / "linked.txt").symlink_to(outside_file)
    with pytest.raises(PolicyDenied, match="workspace.promote.*disabled"):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "workspace.promote",
            {
                "source_path": "linked.txt",
                "target_path": "linked.txt",
                "overwrite": False,
            },
        )

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (shared_root / "linked-dir").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(PolicyDenied, match="workspace.promote.*disabled"):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "workspace.promote",
            {
                "source_path": "safe.txt",
                "target_path": "linked-dir/escape.txt",
                "overwrite": False,
            },
        )
    assert not (outside_dir / "escape.txt").exists()

    oversized = isolated_root / "oversized.bin"
    oversized.write_bytes(b"x" * (WorkspaceManager.MAX_PROMOTION_BYTES + 1))
    with pytest.raises(PolicyDenied, match="workspace.promote.*disabled"):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "workspace.promote",
            {
                "source_path": "oversized.bin",
                "target_path": "oversized.bin",
                "overwrite": False,
            },
        )


@pytest.mark.asyncio
async def test_shared_read_rejects_symlink_escape(state: Any, tmp_path: Path) -> None:
    shared_root = tmp_path / "shared"
    workspace, compiled, grants = await _tool_context(state, shared_root)
    outside = tmp_path / "secret.txt"
    outside.write_text("must not leak")
    (shared_root / "escape.txt").symlink_to(outside)

    listed = await _invoke(
        state, workspace, compiled, grants, "workspace.shared_list", {"path": "."}
    )
    linked = next(
        item
        for item in listed["result"]["structured_value"]["items"]
        if item["path"] == "escape.txt"
    )
    assert linked["kind"] == "symlink" and linked["size_bytes"] == 0

    result = await _invoke(
        state,
        workspace,
        compiled,
        grants,
        "workspace.shared_read",
        {"path": "escape.txt"},
    )
    assert result["result"]["status"] == "failed"
    assert result["result"]["error"]["code"] == "PolicyDenied"


@pytest.mark.asyncio
async def test_task_manage_schema_rejects_unknown_actions_before_execution(
    state: Any, tmp_path: Path
) -> None:
    workspace, compiled, grants = await _tool_context(state, tmp_path / "shared")
    with pytest.raises(jsonschema.ValidationError):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "task.manage",
            {"action": "delete_everything", "arbitrary": True},
        )

    with pytest.raises(jsonschema.ValidationError):
        await _invoke(
            state,
            workspace,
            compiled,
            grants,
            "task.manage",
            {"action": "create", "description": "missing title"},
        )
