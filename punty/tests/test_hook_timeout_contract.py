"""A Hook that runs too long is an operational fact, not an untyped 500.

``_execute`` bounds every handler with ``asyncio.wait_for``. The resulting bare
``TimeoutError`` was mapped by no error handler, so the operator test/simulate routes
answered ``text/plain`` "Internal Server Error" with nothing naming the timeout — while
every other Hook failure already produced an RFC 7807 problem with diagnostics.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from punty.hooks import (
    BuiltinHookExecutor,
    HookCompiler,
    HookInvocationContext,
    HookRepository,
    HookResult,
    HookService,
    LifecyclePoint,
)
from punty.hooks.errors import HookExecutionTimedOut
from punty.ids import new_id
from tests.sandbox_helpers import available_worker_image


def _manifest(
    hook_id: str,
    handler: str,
    *,
    timeout_ms: int,
    failure: str,
    scope: str = "system",
) -> dict[str, Any]:
    return {
        "hook_id": hook_id,
        "name": hook_id.removeprefix("hook_").replace("_", "-"),
        "title": hook_id,
        "version": "1.0.0",
        "lifecycle_point": "model.before_call",
        "kind": "validator",
        "scope": scope,
        "status": "enabled",
        "execution": {
            "mode": "builtin",
            "handler_ref": handler,
            "synchronous": True,
            "timeout_ms": timeout_ms,
        },
        "failure_policy": failure,
        "retry_policy": {"max_attempts": 1, "backoff_ms": 0},
        "provenance": {"source": "builtin"},
    }


def _commit_handler(root: Path) -> None:
    """Commit the handler file a workspace Hook is pinned against."""

    handler = root / "hooks" / "check.py"
    handler.parent.mkdir(parents=True, exist_ok=True)
    handler.write_text("def handle(request):\n    return {}\n", encoding="utf-8")
    if not (root / ".git").exists():
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "hooks@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Hook Tests"], cwd=root, check=True)
    subprocess.run(["git", "add", "hooks/check.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "add handler"], cwd=root, check=True)


class _SlowSandbox:
    """A sandbox backend that always outlives the Hook's execution budget."""

    name = "podman"

    async def execute(self, envelope: Any) -> Any:
        await asyncio.sleep(5)
        raise AssertionError("the Hook timeout must fire before the sandbox returns")

    async def health(self) -> dict[str, object]:
        return {"backend": self.name, "enabled": True}


def _service(state: Any, builtin: BuiltinHookExecutor) -> HookService:
    compiler = HookCompiler()
    return HookService(
        state.store,
        state.journal,
        HookRepository(state.store, compiler),
        compiler,
        builtin_executor=builtin,
    )


@pytest.fixture()
def slow_hooks(state: Any) -> HookService:
    builtin = BuiltinHookExecutor()

    async def slow(_: HookInvocationContext) -> HookResult:
        await asyncio.sleep(5)
        return HookResult()

    builtin.register("slow", slow)
    return _service(state, builtin)


@pytest.mark.asyncio
async def test_hook_timeout_is_a_typed_gateway_timeout(state: Any, slow_hooks: Any) -> None:
    workspace = state.store.create_workspace("hook-timeout", "/tmp/hook-timeout")
    record = await slow_hooks.register(
        _manifest("hook_slow_test", "slow", timeout_ms=50, failure="fail_open")
    )

    with pytest.raises(HookExecutionTimedOut) as timed_out:
        await slow_hooks.simulate_record(
            record,
            HookInvocationContext(
                workspace_id=workspace.id,
                correlation_id=new_id("corr"),
                payload={"model": "fake/echo"},
            ),
        )

    problem = timed_out.value
    assert problem.code == "hook_execution_timeout"
    assert problem.status_code == 504
    assert "hook_slow_test" in problem.detail
    assert "0.05s timeout" in problem.detail
    diagnostics = (problem.extra or {})["diagnostics"]
    assert diagnostics["status"] == "timed_out"
    assert diagnostics["attempts"] == 1


@pytest.mark.asyncio
async def test_a_dispatched_timeout_stays_governed_by_the_failure_policy(
    state: Any, slow_hooks: Any
) -> None:
    workspace = state.store.create_workspace("hook-timeout-run", "/tmp/hook-timeout-run")
    await slow_hooks.register(
        _manifest("hook_slow_dispatch", "slow", timeout_ms=50, failure="fail_open")
    )

    outcome = await slow_hooks.dispatch(
        LifecyclePoint.MODEL_BEFORE_CALL,
        HookInvocationContext(
            workspace_id=workspace.id,
            correlation_id=new_id("corr"),
            payload={"model": "fake/echo"},
        ),
    )

    assert outcome.decision == "continue"
    invocation = slow_hooks.repository.list_invocations(workspace_id=workspace.id)[0]
    assert invocation.state == "failed"
    assert invocation.error is not None
    assert invocation.error.startswith("HookExecutionTimedOut:")
    assert "status=timed_out" in invocation.error
    failed = [
        event
        for event in state.store.list_workspace_events(
            workspace.id, limit=200, kinds={"hook.invocation_failed"}
        )
    ]
    assert failed
    assert failed[-1].payload["error_type"] == "HookExecutionTimedOut"
    assert failed[-1].payload["error_code"] == "hook_execution_timeout"


def test_hook_test_route_answers_a_timeout_with_a_problem_document(
    harness_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator-visible contract: problem+json 504, never text/plain 500."""

    from fastapi.testclient import TestClient

    from punty.api.app import create_app
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "true")
    # The backend is replaced with a stub below, but enabling the executor makes
    # startup run the sandbox preflight, which requires a digest-pinned image present
    # on this host. Supply the real reference rather than weakening the check.
    image = available_worker_image()
    if image is None:
        pytest.skip("a local worker image is required to start the sandboxed executor")
    monkeypatch.setenv("PUNTY_PODMAN_IMAGE", image)
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        # A workspace Hook must be sandboxed, so the timeout is produced where operators
        # actually meet it: a sandbox that outlives the manifest's execution budget.
        app.state.harness.execution.register_backend(_SlowSandbox())
        workspace = client.post("/api/v1/workspaces", json={"name": "hook-timeout-api"}).json()
        _commit_handler(Path(workspace["root_path"]))
        created = client.post(
            f"/api/v1/hooks?workspace_id={workspace['id']}",
            json={
                **_manifest(
                    "hook_slow_route",
                    "hooks/check.py",
                    timeout_ms=100,
                    failure="fail_open",
                    scope="workspace",
                ),
                "execution": {
                    "mode": "sandboxed",
                    "handler_ref": "hooks/check.py",
                    "synchronous": True,
                    "timeout_ms": 100,
                },
            },
            headers={"Idempotency-Key": "hook-timeout-create"},
        )
        assert created.status_code == 201, created.text

        response = client.post(
            f"/api/v1/hooks/{created.json()['id']}/test",
            json={"workspace_id": workspace["id"], "correlation_id": "corr_hook_timeout"},
            headers={"Idempotency-Key": "hook-timeout-test"},
        )

    assert response.status_code == 504
    assert response.headers["content-type"].startswith("application/problem+json")
    problem = response.json()
    assert problem["code"] == "hook_execution_timeout"
    assert problem["title"] == "Hook execution timed out"
    assert problem["extra"]["diagnostics"]["status"] == "timed_out"
