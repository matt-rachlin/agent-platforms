"""Evidence that a pinned project Hook can actually execute, and fail legibly.

The subsystem previously could not run at all: handlers are pinned against the
workspace repository HEAD but were executed with the agent's linked worktree as the
sandbox root, where the pinned blob does not exist. The workspace-scoped adapter never
started its container either, because the sandbox masked ``.git`` with ``/dev/null``,
which the OCI runtime refuses over a real ``.git`` directory (podman exit 126).

``test_pinned_workspace_hook_executes_in_the_real_podman_sandbox`` runs a *real*
container through the real broker/execution path and skips cleanly when no worker image
carrying ``/opt/punty-runner/hook_runner.py`` is available. Every other test
here runs everywhere.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.domain import RunCreate, WorkspaceCreate
from punty.errors import InvalidDefinition
from punty.execution.backends.base import ExecutionBackend
from punty.execution.models import ExecutionEnvelope, ExecutionResult, ExecutionState
from punty.hooks.errors import SandboxedHookExecutionFailed
from punty.hooks.executors import BrokeredHookRunner
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.policy.models import GrantSet
from punty.time import iso_now
from punty.tools.models import ToolRequest, WorkspacePlatformToolRequest
from tests.sandbox_helpers import pinned_image_reference

PODMAN = shutil.which("podman")
HOOK_RUNNER = "/opt/punty-runner/hook_runner.py"
HANDLER_SOURCE = (
    "def handle(request):\n"
    "    return {\n"
    "        'decision': 'continue',\n"
    "        'annotations': {\n"
    "            'pinned_handler_executed': True,\n"
    "            'hook_id': request['hook']['hook_id'],\n"
    "        },\n"
    "    }\n"
)


@lru_cache(maxsize=1)
def hook_runner_image() -> str | None:
    """Return the first worker image that actually carries the Hook runner."""

    if PODMAN is None:
        return None
    candidates = [
        os.getenv("PUNTY_HOOK_RUNNER_TEST_IMAGE"),
        os.getenv("PUNTY_PODMAN_TEST_IMAGE"),
        "localhost/punty-worker:deploy",
        "localhost/punty-worker:dev",
    ]
    for image in [candidate for candidate in candidates if candidate]:
        try:
            probe = subprocess.run(
                [
                    PODMAN,
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network=none",
                    image,
                    "python3",
                    "-I",
                    "-S",
                    HOOK_RUNNER,
                    "--self-test",
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - host guard
            continue
        if probe.returncode == 0 and probe.stdout.strip() == "hook-runner-ready":
            return pinned_image_reference(image, PODMAN)
    return None


requires_hook_runner_image = pytest.mark.skipif(
    hook_runner_image() is None,
    reason=(
        "rootless podman with a worker image carrying "
        f"{HOOK_RUNNER} is required for sandboxed Hook evidence"
    ),
)


class RecordingSandbox(ExecutionBackend):
    """Stands in for the podman backend so envelope wiring is testable offline."""

    name = "podman"

    def __init__(self, *, status: ExecutionState = ExecutionState.SUCCEEDED) -> None:
        self.envelopes: list[ExecutionEnvelope] = []
        self.status = status

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        self.envelopes.append(envelope)
        succeeded = self.status is ExecutionState.SUCCEEDED
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=self.status,
            exit_code=0 if succeeded else 1,
            structured_value={"decision": "continue"} if succeeded else None,
            stdout="",
            stderr=""
            if succeeded
            else "ValueError: Hook handler_ref 'hooks/check.py' does not exist",
            started_at=iso_now(),
            completed_at=iso_now(),
            duration_ms=1,
            error=None if succeeded else {"code": "hook_runner_failed", "message": "exit 1"},
        )

    async def health(self) -> dict[str, object]:
        return {"backend": self.name, "enabled": True}


def _manifest(
    hook_id: str,
    lifecycle_point: str,
    handler_ref: str = "hooks/check.py",
    *,
    kind: str = "validator",
    failure_policy: str = "fail_open",
) -> dict[str, Any]:
    return {
        "hook_id": hook_id,
        "name": hook_id.removeprefix("hook_").replace("_", "-"),
        "title": hook_id,
        "version": "1.0.0",
        "lifecycle_point": lifecycle_point,
        "kind": kind,
        "scope": "workspace",
        "status": "enabled",
        "execution": {
            "mode": "sandboxed",
            "handler_ref": handler_ref,
            # A real container start is far slower than the 2 s manifest default.
            "timeout_ms": 240_000,
        },
        "failure_policy": failure_policy,
    }


def _git(root: Path, *arguments: str) -> None:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:  # pragma: no cover - fixture guard
        raise AssertionError(f"git {arguments}: {completed.stderr}")


def commit_handler(root: Path, source: str = HANDLER_SOURCE) -> None:
    """Commit one handler into the workspace repository HEAD, exactly as pinning wants."""

    handler = root / "hooks" / "check.py"
    handler.parent.mkdir(parents=True, exist_ok=True)
    handler.write_text(source, encoding="utf-8")
    if not (root / ".git").exists():
        _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "hooks@example.invalid")
    _git(root, "config", "user.name", "Hook Tests")
    _git(root, "add", "hooks/check.py")
    _git(root, "commit", "-m", "add pinned hook handler")


@pytest.fixture()
def sandbox_state(harness_env: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Application state whose sandbox backend is the real (or recorded) podman port."""

    from punty.api.app import build_state
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "true")
    image = hook_runner_image()
    if image is not None:
        monkeypatch.setenv("PUNTY_PODMAN_IMAGE", image)
    get_settings.cache_clear()
    state = build_state()
    return state


async def _instantiate_agent(state: Any, run_id: str) -> Any:
    """Instantiate a root agent, which allocates its own linked Git worktree."""

    definition = next(item for item in builtins() if item["name"] == "worker-engineer")
    ceiling = GrantSet(
        tools={item.name for item in state.tool_registry.list() if item.enabled},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
    )
    return await state.agent_factory.instantiate(
        run_id=run_id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_hook_sandbox",
    )


@pytest.mark.asyncio
async def test_run_scoped_hook_executes_against_the_pinned_workspace_root(
    sandbox_state: Any,
) -> None:
    """The sandbox root must be the root the handler was pinned against."""

    state = sandbox_state
    recorder = RecordingSandbox()
    state.execution.register_backend(recorder)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-mount-root"))
    root = Path(workspace.root_path)
    commit_handler(root)
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Hook mount root", root_agent="worker-engineer"),
    )
    compiled = await _instantiate_agent(state, run.id)
    agent = compiled.instance
    assert agent.worktree_id is not None
    assert agent.workspace_path is not None
    assert Path(agent.workspace_path) != root

    record = await state.hooks.register(
        _manifest("hook_mount_root", "model.before_call"),
        workspace_id=workspace.id,
    )
    assert record.manifest.execution.handler_sha256 is not None

    outcome = await state.hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_CALL,
        HookInvocationContext(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent.id,
            correlation_id="corr_hook_mount_root",
            payload={"model": "fake/echo"},
        ),
    )

    invocations = state.hooks.repository.list_invocations(workspace_id=workspace.id)
    assert [(item.state, item.error) for item in invocations] == [("completed", None)]
    assert outcome.decision == "continue"
    assert len(recorder.envelopes) == 1
    envelope = recorder.envelopes[0]
    assert envelope.tool_name == "hook.execute"
    # The pinned blob only exists at the workspace root, never in the agent worktree.
    assert envelope.workspace_mount.source == workspace.root_path
    assert envelope.workspace_mount.worktree_id is None
    assert envelope.workspace_mount.access == "read_only"
    assert envelope.run_id == run.id
    assert envelope.agent_instance_id == agent.id


@pytest.mark.asyncio
async def test_sandboxed_hook_failure_is_typed_and_keeps_bounded_diagnostics(
    sandbox_state: Any,
) -> None:
    """A failed sandbox must produce an RFC 7807 problem and a diagnosable record."""

    state = sandbox_state
    state.execution.register_backend(RecordingSandbox(status=ExecutionState.FAILED))
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-diagnostics"))
    commit_handler(Path(workspace.root_path))
    record = await state.hooks.register(
        _manifest("hook_diagnostics", "model.before_call"),
        workspace_id=workspace.id,
    )

    with pytest.raises(SandboxedHookExecutionFailed) as failure:
        await state.hooks.simulate_record(
            record,
            HookInvocationContext(
                workspace_id=workspace.id,
                correlation_id="corr_hook_diagnostics",
                payload={"model": "fake/echo"},
            ),
        )

    problem = failure.value
    assert problem.code == "hook_execution_failed"
    assert problem.status_code == 502
    assert "exit_code=1" in problem.detail
    diagnostics = (problem.extra or {})["diagnostics"]
    assert diagnostics["error_code"] == "hook_runner_failed"
    assert "does not exist" in diagnostics["stderr_excerpt"]
    assert diagnostics["diagnostics_present"] is True

    # The same diagnostics must survive a dispatched invocation as durable evidence.
    outcome = await state.hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_CALL,
        HookInvocationContext(
            workspace_id=workspace.id,
            correlation_id="corr_hook_diagnostics_dispatch",
            payload={"model": "fake/echo"},
        ),
    )
    assert outcome.decision == "continue"  # fail_open
    invocation = state.hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    assert invocation.state == "failed"
    assert invocation.error is not None
    assert "SandboxedHookExecutionFailed" in invocation.error
    assert "does not exist" in invocation.error
    assert len(invocation.error) < 8_000
    failed_events = state.store.list_workspace_events(
        workspace.id,
        limit=500,
        kinds={"hook.invocation_failed"},
    )
    assert failed_events
    payload = failed_events[-1].payload
    # Untrusted Hook output stays out of the canonical journal: structure only.
    assert payload["exit_code"] == 1
    assert payload["error_code"] == "hook_runner_failed"
    assert payload["diagnostics_present"] is True
    assert "does not exist" not in str(payload)


@pytest.mark.asyncio
@requires_hook_runner_image
async def test_pinned_workspace_hook_executes_in_the_real_podman_sandbox(
    sandbox_state: Any,
) -> None:
    """End-to-end: a real container runs the exact pinned handler, both scopes."""

    state = sandbox_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-live-sandbox"))
    root = Path(workspace.root_path)
    commit_handler(root)
    record = await state.hooks.register(
        _manifest("hook_live_sandbox", "model.before_call"),
        workspace_id=workspace.id,
    )
    assert record.manifest.execution.handler_git_commit is not None

    # 1. Workspace-scoped: no run/agent authority exists (operator test/simulate path).
    workspace_result = await state.hooks.simulate_record(
        record,
        HookInvocationContext(
            workspace_id=workspace.id,
            correlation_id="corr_hook_live_workspace",
            payload={"model": "fake/echo"},
        ),
    )
    assert workspace_result.decision == "continue"
    assert workspace_result.annotations == {
        "pinned_handler_executed": True,
        "hook_id": "hook_live_sandbox",
    }

    # 2. Run-scoped: dispatched inside a live run with a linked agent worktree.
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Hook live sandbox", root_agent="worker-engineer"),
    )
    compiled = await _instantiate_agent(state, run.id)
    outcome = await state.hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_CALL,
        HookInvocationContext(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            correlation_id="corr_hook_live_run",
            payload={"model": "fake/echo"},
        ),
    )
    assert outcome.decision == "continue"
    assert outcome.results
    assert outcome.results[-1].annotations == {
        "pinned_handler_executed": True,
        "hook_id": "hook_live_sandbox",
    }
    invocations = state.hooks.repository.list_invocations(workspace_id=workspace.id)
    assert [item.state for item in invocations] == ["completed"]

    # Both scopes must have gone through the real hardened sandbox, not a fallback.
    started = state.store.list_workspace_events(
        workspace.id, limit=500, kinds={"execution.started"}
    )
    assert len(started) == 2
    assert {event.payload["backend"] for event in started} == {"podman"}
    assert {event.payload["sandbox_profile"] for event in started} == {"fedora-agent-v1"}
    completed = state.store.list_workspace_events(
        workspace.id, limit=500, kinds={"execution.completed"}
    )
    assert [event.payload["exit_code"] for event in completed] == [0, 0]


def test_missing_or_unreadable_handlers_are_not_reported_as_symlink_violations(
    tmp_path: Path,
) -> None:
    """ENOENT/EACCES must name themselves; only ELOOP is a symlink violation."""

    from punty.hooks.sandbox_runner import read_handler_source

    (tmp_path / "hooks").mkdir()
    with pytest.raises(ValueError) as absent:
        read_handler_source(tmp_path, "hooks/check.py")
    assert "does not exist" in str(absent.value)
    assert "symbolic links" not in str(absent.value)

    with pytest.raises(ValueError) as absent_directory:
        read_handler_source(tmp_path, "missing/check.py")
    assert "does not exist" in str(absent_directory.value)

    handler = tmp_path / "hooks" / "check.py"
    handler.write_text("def handle(request):\n    return {}\n", encoding="utf-8")
    not_a_directory = tmp_path / "hooks" / "check.py" / "nested.py"
    with pytest.raises(ValueError) as not_directory:
        read_handler_source(tmp_path, str(not_a_directory.relative_to(tmp_path)))
    assert "not a directory" in str(not_directory.value)

    if os.geteuid() != 0:
        handler.chmod(0o000)
        try:
            with pytest.raises(ValueError) as unreadable:
                read_handler_source(tmp_path, "hooks/check.py")
        finally:
            handler.chmod(0o600)
        assert "not readable" in str(unreadable.value)

    link = tmp_path / "hooks" / "linked.py"
    link.symlink_to(handler)
    with pytest.raises(ValueError, match="symbolic links"):
        read_handler_source(tmp_path, "hooks/linked.py")


@pytest.mark.asyncio
@requires_hook_runner_image
async def test_real_sandbox_reports_a_removed_handler_with_bounded_diagnostics(
    sandbox_state: Any,
) -> None:
    """A handler removed after pinning must fail with a legible, bounded cause."""

    state = sandbox_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-live-missing"))
    root = Path(workspace.root_path)
    commit_handler(root)
    record = await state.hooks.register(
        _manifest("hook_live_missing", "model.before_call"),
        workspace_id=workspace.id,
    )
    (root / "hooks" / "check.py").unlink()

    with pytest.raises(SandboxedHookExecutionFailed) as failure:
        await state.hooks.simulate_record(
            record,
            HookInvocationContext(
                workspace_id=workspace.id,
                correlation_id="corr_hook_live_missing",
                payload={"model": "fake/echo"},
            ),
        )

    diagnostics = (failure.value.extra or {})["diagnostics"]
    assert diagnostics["stderr_bytes"] > 0
    assert diagnostics["exit_code"] not in (0, None)


class _FailedResultBroker:
    """Broker double returning one failed sandbox result with diagnosable output."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result

    async def invoke_platform_tool(self, request: ToolRequest) -> dict[str, Any]:
        del request
        return {"decision": {"allowed": True}, "result": self.result}

    async def invoke_workspace_platform_tool(
        self,
        request: WorkspacePlatformToolRequest,
    ) -> dict[str, Any]:
        del request
        return {"decision": {"allowed": True}, "result": self.result}


@pytest.mark.asyncio
async def test_brokered_runner_redacts_and_bounds_its_diagnostics() -> None:
    runner = BrokeredHookRunner(
        _FailedResultBroker(
            {
                "status": "failed",
                "exit_code": 126,
                "stdout": "",
                "stderr": "authorization: Bearer abcdefghijklmnop\n" + ("x" * 10_000),
                "error": {"code": "mount_source_denied", "message": "workspace mount denied"},
            }
        )
    )

    with pytest.raises(SandboxedHookExecutionFailed) as failure:
        await runner.invoke(
            {
                "handler_ref": "hooks/check.py",
                "hook": {},
                "context": {"workspace_id": "workspace_test", "correlation_id": "corr_test"},
                "policy": {},
            }
        )

    diagnostics = (failure.value.extra or {})["diagnostics"]
    assert diagnostics["exit_code"] == 126
    assert diagnostics["error_code"] == "mount_source_denied"
    assert diagnostics["stderr_bytes"] > 10_000
    assert len(diagnostics["stderr_excerpt"].encode("utf-8")) <= 2_100
    assert "abcdefghijklmnop" not in diagnostics["stderr_excerpt"]


def test_failed_hook_test_route_returns_a_typed_problem_document(
    harness_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator test route must answer with RFC 7807, never a bare 500."""

    from fastapi.testclient import TestClient

    from punty.api.app import create_app
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "true")
    # The backend is replaced with a stub below, but enabling the executor makes
    # startup run the sandbox preflight, which requires a digest-pinned image that
    # is present locally. Supply the real one rather than weakening the check.
    image = hook_runner_image()
    if image is None:
        pytest.skip("a local worker image is required to start the sandboxed executor")
    monkeypatch.setenv("PUNTY_PODMAN_IMAGE", image)
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        app.state.harness.execution.register_backend(RecordingSandbox(status=ExecutionState.FAILED))
        workspace = client.post("/api/v1/workspaces", json={"name": "hook-problem"}).json()
        commit_handler(Path(workspace["root_path"]))
        created = client.post(
            f"/api/v1/hooks?workspace_id={workspace['id']}",
            json=_manifest("hook_problem_document", "model.before_call"),
            headers={"Idempotency-Key": "hook-problem-create"},
        )
        assert created.status_code == 201, created.text

        response = client.post(
            f"/api/v1/hooks/{created.json()['id']}/test",
            json={"workspace_id": workspace["id"], "correlation_id": "corr_hook_problem"},
            headers={"Idempotency-Key": "hook-problem-test"},
        )

    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/problem+json")
    problem = response.json()
    assert problem["code"] == "hook_execution_failed"
    assert problem["title"] == "Hook execution failed"
    assert problem["instance"].endswith("/test")
    diagnostics = problem["extra"]["diagnostics"]
    assert diagnostics["error_code"] == "hook_runner_failed"
    assert "does not exist" in diagnostics["stderr_excerpt"]


def test_git_metadata_mask_matches_the_host_node_type(tmp_path: Path) -> None:
    """A primary repository needs a directory mask; a worktree pointer needs a file."""

    from punty.execution.backends.podman import PodmanExecutor

    primary = tmp_path / "primary"
    (primary / ".git").mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: /elsewhere/.git/worktrees/agent\n", encoding="utf-8")

    # notmpcopyup is load-bearing: podman's default tmpcopyup copies the underlying
    # .git into the tmpfs, which made the "mask" a faithful readable replica.
    assert PodmanExecutor._git_metadata_mask(primary, "/workspace") == [
        "--tmpfs",
        "/workspace/.git:ro,nosuid,nodev,noexec,size=1m,notmpcopyup",
    ]
    assert PodmanExecutor._git_metadata_mask(linked, "/workspace") == [
        "--mount",
        "type=bind,source=/dev/null,destination=/workspace/.git,ro",
    ]


def test_fail_closed_is_rejected_where_it_cannot_fail_closed(state: Any) -> None:
    """An operator may not register a gate at a point that cannot gate."""

    from punty.hooks.compiler import HookCompiler

    compiler = HookCompiler()
    with pytest.raises(InvalidDefinition) as rejected:
        compiler.compile(
            _manifest(
                "hook_observer_gate",
                "context.after_build",
                kind="observer",
                failure_policy="fail_closed",
            )
        )

    assert "observer-only lifecycle point" in rejected.value.detail
    extra = rejected.value.extra or {}
    assert extra["lifecycle_point"] == "context.after_build"
    assert extra["supported_failure_policies"] == ["fail_open"]
    # The matching gate point keeps accepting the same policy.
    compiler.compile(_manifest("hook_gate", "context.before_build", failure_policy="fail_closed"))


@pytest.mark.asyncio
async def test_registering_a_fail_closed_observer_hook_is_refused(state: Any) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-observer-gate"))
    commit_handler(Path(workspace.root_path))

    with pytest.raises(InvalidDefinition) as rejected:
        await state.hooks.register(
            _manifest(
                "hook_after_build_gate",
                "context.after_build",
                kind="observer",
                failure_policy="fail_closed",
            ),
            workspace_id=workspace.id,
        )

    assert rejected.value.status_code == 422
    assert "fail_open" in str(rejected.value.extra)


# --------------------------------------------------------------------------------------
# Run-scoped dispatch under the closed-causation contract
#
# EventAppend rejects any causation_id that is not an evt_ id. The Hook executors forwarded
# the invocation context's cause straight into ToolRequest, and the broker forwarded that
# into EventAppend, so every run-scoped sandboxed Hook died with
# "causation_id ... received 'modelreq_...'" before its container started. fail_open hid
# it; a fail_closed gate would have denied every model call instead of gating it.
# --------------------------------------------------------------------------------------


def _model_gateway_cause() -> str:
    """The exact shape produced by models/gateway.py for model lifecycle Hooks."""

    from punty.ids import new_id

    return new_id("modelreq")


@pytest.mark.asyncio
async def test_run_scoped_hook_dispatches_with_a_non_event_causation_id(
    sandbox_state: Any,
) -> None:
    state = sandbox_state
    recorder = RecordingSandbox()
    state.execution.register_backend(recorder)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-cause-run"))
    commit_handler(Path(workspace.root_path))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Hook causation", root_agent="worker-engineer"),
    )
    compiled = await _instantiate_agent(state, run.id)
    record = await state.hooks.register(
        _manifest("hook_cause_run", "model.before_call"),
        workspace_id=workspace.id,
    )
    assert record.manifest.execution.mode.value == "sandboxed"
    cause = _model_gateway_cause()

    outcome = await state.hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_CALL,
        HookInvocationContext(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            correlation_id="corr_hook_cause_run",
            causation_id=cause,
            payload={"model": "fake/echo"},
        ),
    )

    # 1. The Hook actually ran: a container was requested, not a swallowed failure.
    assert outcome.decision == "continue"
    assert len(recorder.envelopes) == 1
    assert recorder.envelopes[0].tool_name == "hook.execute"
    invocations = state.hooks.repository.list_invocations(workspace_id=workspace.id)
    assert [(item.state, item.error) for item in invocations] == [("completed", None)]

    # 2. The unusable cause became payload provenance instead of a rejected append.
    events = state.store.list_workspace_events(
        workspace.id,
        limit=500,
        kinds={"tool.requested", "tool.authorized", "hook.invocation_started"},
    )
    by_kind = {event.event_kind: event for event in events}
    assert set(by_kind) == {"tool.requested", "tool.authorized", "hook.invocation_started"}
    for kind in ("tool.requested", "hook.invocation_started"):
        assert by_kind[kind].causation_id is None
        assert by_kind[kind].payload["cause_ref"] == cause
    # tool.authorized has a real journal link — the tool.requested event of this call —
    # so it needs no provenance fallback.
    assert by_kind["tool.authorized"].causation_id == by_kind["tool.requested"].event_id
    assert "cause_ref" not in by_kind["tool.authorized"].payload


@pytest.mark.asyncio
async def test_fail_closed_gate_with_a_model_request_cause_gates_instead_of_denying(
    sandbox_state: Any,
) -> None:
    """A fail_closed model gate must decide on the Hook, not on an append failure."""

    state = sandbox_state
    state.execution.register_backend(RecordingSandbox())
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-cause-gate"))
    commit_handler(Path(workspace.root_path))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Hook gate", root_agent="worker-engineer"),
    )
    compiled = await _instantiate_agent(state, run.id)
    await state.hooks.register(
        _manifest("hook_cause_gate", "model.before_route", failure_policy="fail_closed"),
        workspace_id=workspace.id,
    )

    outcome = await state.hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_ROUTE,
        HookInvocationContext(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            correlation_id="corr_hook_cause_gate",
            causation_id=_model_gateway_cause(),
            payload={"model": "fake/echo"},
        ),
    )

    assert outcome.decision == "continue"
    invocations = state.hooks.repository.list_invocations(workspace_id=workspace.id)
    assert [item.state for item in invocations] == ["completed"]


@pytest.mark.asyncio
@requires_hook_runner_image
async def test_run_scoped_hook_with_a_model_request_cause_runs_in_the_real_sandbox(
    sandbox_state: Any,
) -> None:
    """End-to-end evidence for the causation fix: a real container, a real handler."""

    state = sandbox_state
    workspace = await state.control.create_workspace(WorkspaceCreate(name="hook-live-cause"))
    commit_handler(Path(workspace.root_path))
    record = await state.hooks.register(
        _manifest("hook_live_cause", "model.before_call"),
        workspace_id=workspace.id,
    )
    assert record.manifest.execution.handler_git_commit is not None
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Hook live cause", root_agent="worker-engineer"),
    )
    compiled = await _instantiate_agent(state, run.id)
    cause = _model_gateway_cause()

    outcome = await state.hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_CALL,
        HookInvocationContext(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            correlation_id="corr_hook_live_cause",
            causation_id=cause,
            payload={"model": "fake/echo"},
        ),
    )

    assert outcome.decision == "continue"
    assert outcome.results
    assert outcome.results[-1].annotations == {
        "pinned_handler_executed": True,
        "hook_id": "hook_live_cause",
    }
    started = state.store.list_workspace_events(
        workspace.id, limit=500, kinds={"execution.started"}
    )
    assert [event.payload["backend"] for event in started] == ["podman"]
    assert [event.payload["sandbox_profile"] for event in started] == ["fedora-agent-v1"]
    completed = state.store.list_workspace_events(
        workspace.id, limit=500, kinds={"execution.completed"}
    )
    assert [event.payload["exit_code"] for event in completed] == [0]
    requested = state.store.list_workspace_events(workspace.id, limit=500, kinds={"tool.requested"})
    assert [event.payload["cause_ref"] for event in requested] == [cause]
