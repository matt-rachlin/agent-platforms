from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from punty.errors import InvalidDefinition, PolicyDenied
from punty.hooks.executors import BrokeredHookRunner
from punty.hooks.models import HookManifest
from punty.hooks.pinning import pin_workspace_handler
from punty.hooks.sandbox_runner import _handler_path, run
from punty.tools.models import ToolRequest, WorkspacePlatformToolRequest


class RecordingPlatformBroker:
    def __init__(self) -> None:
        self.requests: list[ToolRequest] = []
        self.workspace_requests: list[WorkspacePlatformToolRequest] = []

    async def invoke_platform_tool(self, request: ToolRequest) -> dict[str, Any]:
        self.requests.append(request)
        return self._outcome()

    async def invoke_workspace_platform_tool(
        self,
        request: WorkspacePlatformToolRequest,
    ) -> dict[str, Any]:
        self.workspace_requests.append(request)
        return self._outcome()

    @staticmethod
    def _outcome() -> dict[str, Any]:
        return {
            "decision": {"allowed": True, "requires_approval": False},
            "result": {
                "status": "succeeded",
                "structured_value": {"decision": "continue"},
            },
        }


@pytest.mark.asyncio
async def test_brokered_hook_runner_uses_the_internal_tool_port() -> None:
    broker = RecordingPlatformBroker()
    runner = BrokeredHookRunner(broker)
    request = {
        "handler_ref": "hooks/check.py",
        "hook": {"hook_id": "hook_check", "handler_sha256": "a" * 64},
        "context": {
            "workspace_id": "workspace_test",
            "run_id": "run_test",
            "agent_instance_id": "agentinst_test",
            "correlation_id": "corr_test",
            "effective_capabilities": ["filesystem.read"],
        },
        "policy": {
            "required_capabilities": [],
            "declared_secret_ref_count": 0,
            "timeout_ms": 2_000,
        },
    }

    result = await runner.invoke(request)

    assert result == {"decision": "continue"}
    assert len(broker.requests) == 1
    tool_request = broker.requests[0]
    assert tool_request.tool_name == "hook.execute"
    assert tool_request.arguments == request
    assert tool_request.workspace_id == "workspace_test"
    assert tool_request.run_id == "run_test"
    assert tool_request.agent_instance_id == "agentinst_test"


@pytest.mark.asyncio
async def test_brokered_hook_runner_uses_workspace_service_authority_without_an_agent() -> None:
    broker = RecordingPlatformBroker()
    runner = BrokeredHookRunner(broker)

    result = await runner.invoke(
        {
            "handler_ref": "hooks/check.py",
            "hook": {},
            "context": {
                "workspace_id": "workspace_test",
                "correlation_id": "corr_test",
            },
            "policy": {},
        }
    )

    assert result == {"decision": "continue"}
    assert broker.requests == []
    assert len(broker.workspace_requests) == 1
    request = broker.workspace_requests[0]
    assert request.workspace_id == "workspace_test"
    assert request.actor_id == "hook_service"


@pytest.mark.asyncio
async def test_brokered_hook_runner_rejects_partial_agent_authority() -> None:
    runner = BrokeredHookRunner(RecordingPlatformBroker())

    with pytest.raises(PolicyDenied, match="agent/run pair or workspace"):
        await runner.invoke(
            {
                "handler_ref": "hooks/check.py",
                "hook": {},
                "context": {
                    "workspace_id": "workspace_test",
                    "run_id": "run_test",
                    "correlation_id": "corr_test",
                },
                "policy": {},
            }
        )


@pytest.mark.asyncio
async def test_sandbox_runner_loads_only_a_regular_relative_handler(
    tmp_path: Path,
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    handler = hooks / "check.py"
    handler.write_text(
        "def handle(request):\n"
        "    return {'decision': 'continue', "
        "'annotations': {'hook': request['hook']['hook_id']}}\n",
        encoding="utf-8",
    )
    digest = hashlib.sha256(handler.read_bytes()).hexdigest()

    result = await run(
        {
            "handler_ref": "hooks/check.py",
            "hook": {"hook_id": "hook_safe", "handler_sha256": digest},
        },
        root=tmp_path,
    )

    assert result["decision"] == "continue"
    assert result["annotations"] == {"hook": "hook_safe"}
    with pytest.raises(ValueError, match="safe relative path"):
        _handler_path(tmp_path, "../outside.py")
    with pytest.raises(ValueError, match="regular file"):
        _handler_path(tmp_path, "hooks")


def test_sandbox_runner_rejects_symlink_indirection(tmp_path: Path) -> None:
    target = tmp_path / "target.py"
    target.write_text(
        "def handle(_request):\n    return {'decision': 'continue'}\n",
        encoding="utf-8",
    )
    link = tmp_path / "linked.py"
    try:
        link.symlink_to(target)
    except OSError as exc:  # pragma: no cover - platform capability guard
        pytest.skip(f"symlink creation is unavailable: {exc}")

    with pytest.raises(ValueError, match="symbolic links"):
        _handler_path(tmp_path, os.fspath(link.relative_to(tmp_path)))


def _workspace_manifest(handler_ref: str) -> HookManifest:
    return HookManifest.model_validate(
        {
            "hook_id": "hook_pinned",
            "name": "pinned",
            "title": "Pinned Hook",
            "version": "1.0.0",
            "lifecycle_point": "model.before_call",
            "kind": "validator",
            "scope": "workspace",
            "status": "enabled",
            "execution": {
                "mode": "sandboxed",
                "handler_ref": handler_ref,
            },
            "failure_policy": "fail_closed",
            "input_schema": {"type": "object"},
            "output_schema": {"type": "object"},
        }
    )


@pytest.mark.asyncio
async def test_git_pinned_handler_fails_closed_after_source_changes(
    state: Any,
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    handler = root / "hooks" / "check.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "def handle(_request):\n    return {'decision': 'continue'}\n",
        encoding="utf-8",
    )
    for arguments in (
        ["init", "-b", "main"],
        ["config", "user.email", "hooks@example.invalid"],
        ["config", "user.name", "Hook Tests"],
        ["add", "hooks/check.py"],
        ["commit", "-m", "add pinned hook"],
    ):
        subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            text=True,
        )
    workspace = state.store.create_workspace("pinned hook", str(root))
    pinned = pin_workspace_handler(
        state.store,
        _workspace_manifest("hooks/check.py"),
        workspace.id,
    )
    assert pinned.execution.handler_sha256 is not None
    assert pinned.execution.handler_git_blob is not None
    assert pinned.execution.handler_git_commit is not None

    handler.write_text(
        "def handle(_request):\n    return {'decision': 'deny'}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="immutable version pin"):
        await run(
            {
                "handler_ref": "hooks/check.py",
                "hook": {
                    "handler_sha256": pinned.execution.handler_sha256,
                },
            },
            root=root,
        )


@pytest.mark.parametrize("included_config", [False, True], ids=["direct", "included"])
def test_git_pinning_never_executes_repository_fsmonitor_helpers(
    state: Any,
    tmp_path: Path,
    *,
    included_config: bool,
) -> None:
    root = tmp_path / "workspace"
    handler = root / "hooks" / "check.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "def handle(_request):\n    return {'decision': 'continue'}\n",
        encoding="utf-8",
    )
    for arguments in (
        ["init", "-b", "main"],
        ["config", "user.email", "hooks@example.invalid"],
        ["config", "user.name", "Hook Tests"],
        ["add", "hooks/check.py"],
        ["commit", "-m", "add pinned hook"],
    ):
        subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            text=True,
        )

    marker = tmp_path / "fsmonitor-executed"
    helper = tmp_path / "hostile-fsmonitor"
    helper.write_text(
        f"#!/bin/sh\nprintf executed > {marker}\nexit 1\n",
        encoding="utf-8",
    )
    helper.chmod(0o700)
    if included_config:
        hostile_config = tmp_path / "hostile.gitconfig"
        hostile_config.write_text(
            f"[core]\n\tfsmonitor = {helper}\n",
            encoding="utf-8",
        )
        config_key = "include.path"
        config_value = hostile_config
    else:
        config_key = "core.fsmonitor"
        config_value = helper
    subprocess.run(
        ["git", "-C", str(root), "config", config_key, str(config_value)],
        check=True,
        capture_output=True,
        text=True,
    )

    workspace = state.store.create_workspace("hostile pin config", str(root))
    with pytest.raises(InvalidDefinition, match="Unable to verify.*source pin"):
        pin_workspace_handler(
            state.store,
            _workspace_manifest("hooks/check.py"),
            workspace.id,
        )
    assert not marker.exists()


def test_worker_uses_a_fixed_stdlib_only_isolated_hook_runner(tmp_path: Path) -> None:
    runner = Path("src/punty/hooks/sandbox_runner.py").resolve()
    shadow = tmp_path / "punty" / "hooks"
    shadow.mkdir(parents=True)
    (shadow / "sandbox_runner.py").write_text(
        "raise RuntimeError('workspace shadow executed')\n",
        encoding="utf-8",
    )

    completed = subprocess.run(
        [sys.executable, "-I", "-S", str(runner), "--self-test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    assert completed.stdout.strip() == "hook-runner-ready"
    containerfile = Path("deploy/containers/Containerfile.worker").read_text(encoding="utf-8")
    assert "COPY src/punty/hooks/sandbox_runner.py" in containerfile
    assert "python3 -I -S /opt/punty-runner/hook_runner.py" in containerfile
