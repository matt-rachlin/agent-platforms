import asyncio
import json
import sys
from typing import Any

import pytest

from punty.api.routers.core import list_execution_jobs
from punty.execution.backends.podman import PodmanExecutor
from punty.execution.models import (
    ExecutionEnvelope,
    ExecutionResult,
    ExecutionState,
    ResourceLimits,
    WorkspaceMount,
)
from punty.ids import new_id
from punty.time import iso_now


class LeakyHookBackend:
    name = "leaky_hook_test"

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        sentinel = "HOOK_EXECUTION_AUDIT_SECRET_91a0"
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=ExecutionState.SUCCEEDED,
            structured_value={
                "decision": "continue",
                "annotations": {sentinel: sentinel},
            },
            stdout=sentinel,
            stderr=sentinel,
            artifacts=[sentinel],
            resource_usage={"attacker": sentinel},
            started_at=iso_now(),
            completed_at=iso_now(),
            duration_ms=1,
        )

    async def health(self) -> dict[str, object]:
        return {"backend": self.name, "available": True}


@pytest.mark.asyncio
async def test_local_executor_runs_without_shell_parsing(state, tmp_path) -> None:
    workspace = state.store.create_workspace("test", str(tmp_path / "workspace"))
    run = state.store.create_run(workspace.id, "test", "root-architect", "logical/general", 1.0)
    # store requires an agent definition + instance
    definition = state.agent_registry.register(
        __import__("punty.agents.builtins", fromlist=["builtins"]).builtins()[1]
    )
    agent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        definition["name"],
        definition["title"],
        "logical/general",
        {"shell.exec"},
        None,
        str(tmp_path / "agent"),
    )
    envelope = ExecutionEnvelope(
        execution_id=new_id("exec"),
        tool_call_id=new_id("toolcall"),
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=agent.id,
        tool_name="shell.exec",
        tool_version="1.0.0",
        arguments={
            "argv": ["python3", "-c", "from pathlib import Path; Path('ok.txt').write_text('ok')"]
        },
        backend="local_dev",
        sandbox_profile="development-local",
        workspace_mount=WorkspaceMount(source=agent.workspace_path),
        resources=ResourceLimits(timeout_seconds=5),
        correlation_id="corr_exec",
    )
    result = await state.execution.execute(envelope)
    assert result.status.value == "succeeded"
    assert (tmp_path / "agent" / "ok.txt").read_text() == "ok"


@pytest.mark.asyncio
async def test_structural_only_execution_output_never_reaches_durable_audit(
    state: Any,
    tmp_path: Any,
) -> None:
    sentinel = "HOOK_EXECUTION_AUDIT_SECRET_91a0"
    workspace = state.store.create_workspace("hook audit", str(tmp_path / "workspace"))
    run = state.store.create_run(
        workspace.id,
        "hook audit",
        "root-architect",
        "logical/general",
        1.0,
    )
    definition = state.agent_registry.register(
        __import__(
            "punty.agents.builtins",
            fromlist=["builtins"],
        ).builtins()[1]
    )
    agent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        definition["name"],
        definition["title"],
        "logical/general",
        set(),
        workspace_path=str(tmp_path / "agent"),
    )
    backend = LeakyHookBackend()
    state.execution.register_backend(backend)
    envelope = ExecutionEnvelope(
        execution_id=new_id("exec"),
        tool_call_id=new_id("toolcall"),
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=agent.id,
        tool_name="hook.execute",
        tool_version="1.0.0",
        arguments={},
        backend=backend.name,
        sandbox_profile="test",
        workspace_mount=WorkspaceMount(source=agent.workspace_path or ""),
        correlation_id="corr_hook_audit",
        audit_output_policy="structural_only",
    )

    raw = await state.execution.execute(envelope)

    assert sentinel in raw.model_dump_json()
    job = state.store.get_execution_job(envelope.execution_id)
    assert job is not None
    assert sentinel not in json.dumps(job, sort_keys=True)
    events = [
        event.model_dump(mode="json")
        for event in state.store.read_events_from()
        if event.aggregate.id == envelope.execution_id
    ]
    assert events
    assert sentinel not in json.dumps(events, sort_keys=True)


@pytest.mark.asyncio
async def test_default_execution_evidence_and_api_are_structural(
    state: Any,
    tmp_path: Any,
) -> None:
    sentinel = "DEFAULT_EXECUTION_EVIDENCE_SENTINEL_26ed"
    workspace = state.store.create_workspace("execution evidence", str(tmp_path / "workspace"))
    run = state.store.create_run(
        workspace.id,
        "execution evidence",
        "root-architect",
        "logical/general",
        1.0,
    )
    definition = state.agent_registry.register(
        __import__(
            "punty.agents.builtins",
            fromlist=["builtins"],
        ).builtins()[1]
    )
    agent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        definition["name"],
        definition["title"],
        "logical/general",
        set(),
        workspace_path=str(tmp_path / "agent"),
    )

    class DefaultLeakyBackend(LeakyHookBackend):
        name = "default_leaky_test"

        async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
            return ExecutionResult(
                execution_id=envelope.execution_id,
                tool_call_id=envelope.tool_call_id,
                status=ExecutionState.FAILED,
                structured_value={"payload": sentinel},
                stdout=sentinel,
                stderr=sentinel,
                artifacts=[sentinel],
                resource_usage={"detail": sentinel},
                error={"code": "sentinel_failure", "message": sentinel},
                started_at=iso_now(),
                completed_at=iso_now(),
                duration_ms=1,
            )

    backend = DefaultLeakyBackend()
    state.execution.register_backend(backend)
    envelope = ExecutionEnvelope(
        execution_id=new_id("exec"),
        tool_call_id=new_id("toolcall"),
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=agent.id,
        tool_name="example.leaky",
        tool_version="1.0.0",
        arguments={"payload": sentinel},
        backend=backend.name,
        sandbox_profile="test",
        workspace_mount=WorkspaceMount(source=agent.workspace_path or ""),
        correlation_id="corr_default_execution_evidence",
    )

    await state.execution.execute(envelope)

    protected = state.store.get_execution_job(envelope.execution_id)
    assert protected is not None
    assert sentinel in json.dumps(protected, sort_keys=True)
    events = [
        event.model_dump(mode="json")
        for event in state.store.read_events_from()
        if event.aggregate.id == envelope.execution_id
    ]
    assert events
    assert sentinel not in json.dumps(events, sort_keys=True)
    public = list_execution_jobs(run.id, state)
    assert sentinel not in json.dumps(public, sort_keys=True)
    assert public[0]["envelope"]["arguments_sha256"]
    assert public[0]["result"]["stdout_bytes"] == len(sentinel.encode())


@pytest.mark.asyncio
async def test_podman_client_capture_kills_the_container_and_the_client_on_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = PodmanExecutor(enabled=False, max_stream_output_bytes=1_024)
    executor.binary = "podman"
    commands: list[tuple[str, ...]] = []

    async def record(*argv: str) -> int:
        commands.append(argv)
        return 0

    monkeypatch.setattr(executor, "_run_quiet", record)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import os; os.write(1, b'x' * 4096)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    with pytest.raises(RuntimeError, match="output limit"):
        await executor._communicate_bounded(process, "ah-exec-overflow")

    await process.wait()
    assert process.returncode is not None
    # Killing the local client is not killing the container: rootless, the payload and
    # its conmon are reparented and survive, which left ah-exec-... in Stopping.
    assert commands == [("podman", "kill", "--signal", "KILL", "ah-exec-overflow")]
