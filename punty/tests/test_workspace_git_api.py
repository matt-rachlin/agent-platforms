from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from punty.api.routers.workspace_git import (
    fetch_workspace_remote,
    push_workspace_remote,
    router,
)
from punty.app_state import AppState
from punty.domain import WorkspaceState
from punty.errors import PolicyDenied, PuntyError
from punty.hooks.models import HookDispatchResult, HookResult, LifecyclePoint
from punty.workspace.git import MAX_DIFF_BYTES
from punty.workspace.git_models import (
    GitActor,
    GitBranchCleanupRequest,
    GitRemoteConfigureRequest,
    GitRemoteFetchRequest,
    GitRemotePushRequest,
    GitRemotePushResult,
    GitRemoteVisibility,
    GitRepositoryCreateRequest,
    GitWorktreeAllocateRequest,
    GitWorktreeLockRequest,
    GitWorktreeMoveRequest,
    GitWorktreePruneRequest,
    GitWorktreeReleaseRequest,
    GitWorktreeRemoveRequest,
    GitWorktreeUnlockRequest,
)


def _client(state: Any) -> TestClient:
    app = FastAPI()
    app.state.harness = state
    app.include_router(router)

    @app.exception_handler(PuntyError)
    async def harness_error_handler(_request: Request, exc: PuntyError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status_code)

    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    return TestClient(app)


def _workspace(state: Any, root: Path) -> Any:
    root.mkdir(parents=True)
    return state.store.create_workspace("git-projection", str(root))


def _git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )


def _repository(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Git API Test")
    _git(root, "config", "user.email", "git-api@example.invalid")
    (root / "tracked.txt").write_text("before\n", encoding="utf-8")
    _git(root, "add", "--", "tracked.txt")
    _git(root, "commit", "--no-verify", "-qm", "initial")


def test_production_app_registers_typed_workspace_git_routes(harness_env: Path) -> None:
    from punty.api.app import create_app

    spec = create_app().openapi()
    paths = spec["paths"]
    assert {
        "/api/v1/workspaces/{workspace_id}/git/status",
        "/api/v1/workspaces/{workspace_id}/git/diff",
        "/api/v1/repositories/{repository_id}/remotes",
        "/api/v1/repositories/{repository_id}/hosted-remotes",
        "/api/v1/workspaces/{workspace_id}/git/fetch",
        "/api/v1/workspaces/{workspace_id}/git/push",
        "/api/v1/worktrees/{worktree_id}/lock",
        "/api/v1/worktrees/{worktree_id}/release",
        "/api/v1/worktrees/{worktree_id}/commit",
        "/api/v1/integrations/{integration_id}/continue",
        "/api/v1/integrations/{integration_id}/abort",
        "/api/v1/integrations/{integration_id}/verify",
        "/api/v1/integrations/{integration_id}/promote",
        "/api/v1/worktrees/{worktree_id}/unlock",
        "/api/v1/worktrees/{worktree_id}/move",
        "/api/v1/worktrees/{worktree_id}/remove",
        "/api/v1/worktrees/{worktree_id}/repair",
        "/api/v1/worktrees/{worktree_id}/branch-cleanup",
        "/api/v1/repositories/{repository_id}/worktrees/prune",
    } <= paths.keys()
    status_schema = paths["/api/v1/workspaces/{workspace_id}/git/status"]["get"]["responses"][
        "200"
    ]["content"]["application/json"]["schema"]
    diff_schema = paths["/api/v1/workspaces/{workspace_id}/git/diff"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert status_schema["$ref"].endswith("/WorkspaceGitStatusView")
    assert diff_schema["$ref"].endswith("/WorkspaceGitDiffView")
    required_version_contracts = {
        "/api/v1/repositories/{repository_id}/remotes": "GitRemoteConfigureRequest",
        "/api/v1/repositories/{repository_id}/hosted-remotes": ("GitHostedRemoteCreateRequest"),
        "/api/v1/workspaces/{workspace_id}/git/fetch": "GitRemoteFetchRequest",
        "/api/v1/workspaces/{workspace_id}/git/push": "GitRemotePushRequest",
        "/api/v1/worktrees/{worktree_id}/lock": "GitWorktreeLockRequest",
        "/api/v1/worktrees/{worktree_id}/release": "GitWorktreeReleaseRequest",
        "/api/v1/worktrees/{worktree_id}/commit": "GitCommitRequest",
        "/api/v1/integrations/{integration_id}/continue": ("GitIntegrationContinueRequest"),
        "/api/v1/integrations/{integration_id}/abort": "GitIntegrationAbortRequest",
        "/api/v1/integrations/{integration_id}/verify": "GitIntegrationVerifyRequest",
        "/api/v1/integrations/{integration_id}/promote": ("GitIntegrationPromoteRequest"),
    }
    for path, request_name in required_version_contracts.items():
        operation = paths[path]["post"]
        request_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        assert request_schema["$ref"].endswith(f"/{request_name}")
        assert "expected_version" in spec["components"]["schemas"][request_name]["required"]
    expected_contracts = {
        "/api/v1/worktrees/{worktree_id}/unlock": (
            "GitWorktreeUnlockRequest",
            "GitWorktreeView",
        ),
        "/api/v1/worktrees/{worktree_id}/move": (
            "GitWorktreeMoveRequest",
            "GitWorktreeView",
        ),
        "/api/v1/worktrees/{worktree_id}/remove": (
            "GitWorktreeRemoveRequest",
            "GitWorktreeView",
        ),
        "/api/v1/worktrees/{worktree_id}/repair": (
            "GitWorktreeRepairRequest",
            "GitWorktreeView",
        ),
        "/api/v1/worktrees/{worktree_id}/branch-cleanup": (
            "GitBranchCleanupRequest",
            "GitBranchCleanupResult",
        ),
        "/api/v1/repositories/{repository_id}/worktrees/prune": (
            "GitWorktreePruneRequest",
            "GitWorktreePruneResult",
        ),
    }
    for path, (request_name, response_name) in expected_contracts.items():
        operation = paths[path]["post"]
        assert operation["security"] == [{"OperatorBearer": []}]
        request_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert request_schema["$ref"].endswith(f"/{request_name}")
        assert response_schema["$ref"].endswith(f"/{response_name}")
        assert "expected_version" in spec["components"]["schemas"][request_name]["required"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/api/v1/worktrees/worktree_missing/lock",
            {"reason": "blind lock", "idempotency_key": "blind-lock"},
        ),
        (
            "/api/v1/worktrees/worktree_missing/release",
            {"reason": "blind release", "idempotency_key": "blind-release"},
        ),
        (
            "/api/v1/worktrees/worktree_missing/commit",
            {"subject": "blind commit", "idempotency_key": "blind-commit"},
        ),
        (
            "/api/v1/integrations/integration_missing/continue",
            {"idempotency_key": "blind-integration-continue"},
        ),
        (
            "/api/v1/integrations/integration_missing/abort",
            {
                "reason": "blind integration abort",
                "idempotency_key": "blind-integration-abort",
            },
        ),
        (
            "/api/v1/integrations/integration_missing/verify",
            {
                "expected_commit": "a" * 40,
                "idempotency_key": "blind-integration-verify",
            },
        ),
        (
            "/api/v1/integrations/integration_missing/promote",
            {
                "expected_commit": "a" * 40,
                "idempotency_key": "blind-integration-promote",
            },
        ),
        (
            "/api/v1/worktrees/worktree_missing/unlock",
            {"reason": "blind unlock", "idempotency_key": "blind-unlock"},
        ),
        (
            "/api/v1/worktrees/worktree_missing/move",
            {"destination_label": "blind-move", "idempotency_key": "blind-move"},
        ),
        (
            "/api/v1/worktrees/worktree_missing/remove",
            {
                "reason": "blind remove",
                "expected_commit": "a" * 40,
                "idempotency_key": "blind-remove",
            },
        ),
        (
            "/api/v1/worktrees/worktree_missing/repair",
            {"reason": "blind repair", "idempotency_key": "blind-repair"},
        ),
        (
            "/api/v1/worktrees/worktree_missing/branch-cleanup",
            {
                "reason": "blind cleanup",
                "expected_commit": "a" * 40,
                "idempotency_key": "blind-cleanup",
            },
        ),
        (
            "/api/v1/repositories/repository_missing/worktrees/prune",
            {"idempotency_key": "blind-prune"},
        ),
        (
            "/api/v1/repositories/repository_missing/remotes",
            {
                "url": "https://example.invalid/private.git",
                "visibility": "private",
                "confirmed": True,
                "idempotency_key": "blind-remote-configure",
            },
        ),
        (
            "/api/v1/repositories/repository_missing/hosted-remotes",
            {
                "provider": "example",
                "repository_name": "private-repository",
                "confirmed": True,
                "idempotency_key": "blind-hosted-remote",
            },
        ),
        (
            "/api/v1/workspaces/workspace_missing/git/fetch",
            {
                "remote_ref": "refs/heads/main",
                "tracking_ref": "refs/remotes/origin/main",
                "expected_commit": "a" * 40,
                "confirmed": True,
                "idempotency_key": "blind-remote-fetch",
            },
        ),
        (
            "/api/v1/workspaces/workspace_missing/git/push",
            {
                "source_commit": "a" * 40,
                "target_ref": "refs/heads/main",
                "confirmed": True,
                "idempotency_key": "blind-remote-push",
            },
        ),
    ],
)
def test_lifecycle_routes_reject_blind_mutations_before_service_lookup(
    state: Any,
    path: str,
    body: dict[str, Any],
) -> None:
    response = _client(state).post(path, json=body)

    assert response.status_code == 422
    assert any(
        item.get("loc", [])[-1:] == ["expected_version"] for item in response.json()["detail"]
    )


def test_non_repository_is_a_typed_available_projection(state: Any, tmp_path: Path) -> None:
    workspace = _workspace(state, tmp_path / "plain-workspace")
    client = _client(state)

    status = client.get(f"/api/v1/workspaces/{workspace.id}/git/status")
    diff = client.get(f"/api/v1/workspaces/{workspace.id}/git/diff")

    assert status.status_code == diff.status_code == 200
    assert status.json() == {
        "workspace_id": workspace.id,
        "workspace_state": "active",
        "repository": False,
        "clean": True,
        "branch": None,
        "entries": [],
        "truncated": False,
    }
    assert diff.json() == {
        "workspace_id": workspace.id,
        "workspace_state": "active",
        "repository": False,
        "diff": "",
        "staged": False,
        "path": None,
        "context_lines": 3,
        "truncated": False,
        "output_bytes": 0,
    }


def test_status_projects_branch_modified_and_untracked_files(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "repository"
    workspace = _workspace(state, root)
    _repository(root)
    (root / "tracked.txt").write_text("after\n", encoding="utf-8")
    (root / "new file.txt").write_text("untracked\n", encoding="utf-8")

    response = _client(state).get(f"/api/v1/workspaces/{workspace.id}/git/status")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["repository"] is True
    assert body["clean"] is False
    assert body["truncated"] is False
    assert body["branch"]["head"] == "main"
    assert len(body["branch"]["oid"]) == 40
    by_path = {entry["path"]: entry for entry in body["entries"]}
    assert by_path["tracked.txt"]["kind"] == "ordinary"
    assert by_path["tracked.txt"]["index_status"] == "."
    assert by_path["tracked.txt"]["worktree_status"] == "M"
    assert by_path["new file.txt"]["kind"] == "untracked"


def test_diff_is_path_scoped_and_reports_staged_state(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "repository"
    workspace = _workspace(state, root)
    _repository(root)
    (root / "tracked.txt").write_text("after\n", encoding="utf-8")
    _git(root, "add", "--", "tracked.txt")

    response = _client(state).get(
        f"/api/v1/workspaces/{workspace.id}/git/diff",
        params={"staged": "true", "path": "tracked.txt", "context_lines": 1},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["repository"] is True
    assert body["staged"] is True
    assert body["path"] == "tracked.txt"
    assert body["context_lines"] == 1
    assert "-before" in body["diff"]
    assert "+after" in body["diff"]
    assert body["truncated"] is False


def test_diff_is_truncated_at_the_byte_contract(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "repository"
    workspace = _workspace(state, root)
    _repository(root)
    (root / "tracked.txt").write_text("x" * (MAX_DIFF_BYTES + 256_000), encoding="utf-8")

    response = _client(state).get(f"/api/v1/workspaces/{workspace.id}/git/diff")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["repository"] is True
    assert body["truncated"] is True
    assert body["output_bytes"] == MAX_DIFF_BYTES
    assert len(body["diff"].encode("utf-8")) <= MAX_DIFF_BYTES


def test_git_reads_enforce_path_and_workspace_root_authority(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "repository"
    workspace = _workspace(state, root)
    _repository(root)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    client = _client(state)

    traversal = client.get(
        f"/api/v1/workspaces/{workspace.id}/git/diff",
        params={"path": "../outside.txt"},
    )
    forged = state.store.create_workspace("forged-root", "/etc")
    forged_status = client.get(f"/api/v1/workspaces/{forged.id}/git/status")
    forged_diff = client.get(f"/api/v1/workspaces/{forged.id}/git/diff")

    assert traversal.status_code == 403
    assert forged_status.status_code == forged_diff.status_code == 403
    assert "PUNTY_WORKSPACE_ALLOWED_ROOTS" in forged_status.json()["detail"]


def test_archived_workspace_keeps_read_only_git_projection(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "repository"
    workspace = _workspace(state, root)
    _repository(root)
    (root / "tracked.txt").write_text("archived change\n", encoding="utf-8")
    state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)
    client = _client(state)

    status = client.get(f"/api/v1/workspaces/{workspace.id}/git/status")
    diff = client.get(f"/api/v1/workspaces/{workspace.id}/git/diff")

    assert status.status_code == diff.status_code == 200
    assert status.json()["workspace_state"] == "archived"
    assert diff.json()["workspace_state"] == "archived"
    assert "archived change" in diff.json()["diff"]


def test_worktree_lifecycle_routes_are_typed_idempotent_commands(
    state: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "lifecycle-api"
    workspace = _workspace(state, root)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    repository = state.git.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            confirm_non_empty=True,
            idempotency_key="register-lifecycle-api",
        ),
        actor=GitActor(role="operator", actor_id="test_operator"),
    )
    command_hooks: list[LifecyclePoint] = []

    async def dispatch(
        lifecycle_point: LifecyclePoint,
        _context: Any,
        *,
        recursion_depth: int = 0,
    ) -> HookDispatchResult:
        del recursion_depth
        command_hooks.append(lifecycle_point)
        return HookDispatchResult(lifecycle_point=lifecycle_point, decision="continue")

    monkeypatch.setattr(state.hooks, "dispatch", dispatch)
    client = _client(state)

    allocate = GitWorktreeAllocateRequest(
        purpose="integration",
        idempotency_key="allocate-lifecycle-api",
    )
    allocated_response = client.post(
        f"/api/v1/repositories/{repository.id}/agent-worktrees",
        json=allocate.model_dump(mode="json"),
    )
    assert allocated_response.status_code == 201, allocated_response.text
    worktree = allocated_response.json()

    lock = GitWorktreeLockRequest(
        reason="API lifecycle lock",
        expected_version=worktree["version"],
        idempotency_key="lock-lifecycle-api",
    )
    locked_response = client.post(
        f"/api/v1/worktrees/{worktree['id']}/lock",
        json=lock.model_dump(mode="json"),
    )
    assert locked_response.status_code == 200, locked_response.text
    locked = locked_response.json()

    unlock = GitWorktreeUnlockRequest(
        reason="API lifecycle unlock",
        expected_version=locked["version"],
        idempotency_key="unlock-lifecycle-api",
    )
    unlocked_response = client.post(
        f"/api/v1/worktrees/{worktree['id']}/unlock",
        json=unlock.model_dump(mode="json"),
    )
    assert unlocked_response.status_code == 200, unlocked_response.text
    unlocked = unlocked_response.json()

    release = GitWorktreeReleaseRequest(
        reason="API lifecycle release",
        expected_version=unlocked["version"],
        idempotency_key="release-lifecycle-api",
    )
    released_response = client.post(
        f"/api/v1/worktrees/{worktree['id']}/release",
        json=release.model_dump(mode="json"),
    )
    assert released_response.status_code == 200, released_response.text
    released = released_response.json()

    move = GitWorktreeMoveRequest(
        destination_label="api-retained",
        expected_version=released["version"],
        idempotency_key="move-lifecycle-api",
    )
    move_url = f"/api/v1/worktrees/{worktree['id']}/move"
    moved_response = client.post(move_url, json=move.model_dump(mode="json"))
    moved_replay = client.post(move_url, json=move.model_dump(mode="json"))
    assert moved_response.status_code == moved_replay.status_code == 200
    assert moved_replay.json() == moved_response.json()
    moved = moved_response.json()

    remove = GitWorktreeRemoveRequest(
        reason="API exact empty-worktree removal",
        expected_commit=moved["current_commit"],
        expected_version=moved["version"],
        idempotency_key="remove-lifecycle-api",
    )
    remove_url = f"/api/v1/worktrees/{worktree['id']}/remove"
    removed_response = client.post(remove_url, json=remove.model_dump(mode="json"))
    removed_replay = client.post(remove_url, json=remove.model_dump(mode="json"))
    assert removed_response.status_code == removed_replay.status_code == 200
    assert removed_replay.json() == removed_response.json()
    removed = removed_response.json()

    cleanup = GitBranchCleanupRequest(
        disposition="delete_if_merged",
        reason="API exact branch cleanup",
        expected_commit=removed["current_commit"],
        expected_version=removed["version"],
        idempotency_key="cleanup-lifecycle-api",
    )
    cleanup_url = f"/api/v1/worktrees/{worktree['id']}/branch-cleanup"
    cleanup_response = client.post(cleanup_url, json=cleanup.model_dump(mode="json"))
    cleanup_replay = client.post(cleanup_url, json=cleanup.model_dump(mode="json"))
    assert cleanup_response.status_code == cleanup_replay.status_code == 200
    assert cleanup_replay.json() == cleanup_response.json()

    prune = GitWorktreePruneRequest(
        expected_version=repository.version,
        idempotency_key="prune-lifecycle-api",
    )
    prune_url = f"/api/v1/repositories/{repository.id}/worktrees/prune"
    prune_response = client.post(prune_url, json=prune.model_dump(mode="json"))
    prune_replay = client.post(prune_url, json=prune.model_dump(mode="json"))
    assert prune_response.status_code == prune_replay.status_code == 200
    assert prune_replay.json() == prune_response.json()
    assert prune_response.json()["repository_id"] == repository.id
    assert command_hooks.count(LifecyclePoint.COMMAND_BEFORE_VALIDATE) == 8
    assert command_hooks.count(LifecyclePoint.COMMAND_AFTER_ACCEPT) == 8


def test_repository_config_cannot_execute_fsmonitor_or_diff_helpers(
    state: Any,
    tmp_path: Path,
) -> None:
    root = tmp_path / "repository"
    workspace = _workspace(state, root)
    _repository(root)
    marker = root / "helper-ran"
    helper = root / "malicious-helper.sh"
    helper.write_text(
        "#!/bin/sh\nprintf helper-ran > helper-ran\nexit 0\n",
        encoding="utf-8",
    )
    helper.chmod(0o755)
    _git(root, "config", "core.fsmonitor", "./malicious-helper.sh")
    _git(root, "config", "diff.pwn.command", "./malicious-helper.sh")
    (root / ".gitattributes").write_text("*.txt diff=pwn\n", encoding="utf-8")
    (root / "tracked.txt").write_text("changed\n", encoding="utf-8")
    client = _client(state)

    status = client.get(f"/api/v1/workspaces/{workspace.id}/git/status")
    diff = client.get(f"/api/v1/workspaces/{workspace.id}/git/diff")

    assert status.status_code == diff.status_code == 403
    assert status.json()["code"] == diff.json()["code"] == "policy_denied"
    assert not marker.exists()


@pytest.mark.asyncio
async def test_push_hooks_deny_before_broker_and_after_decisions_are_observational(
    state: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "push-hooks"
    workspace = _workspace(state, root)
    repository = state.git.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            idempotency_key="register-push-hook-key",
        ),
        actor=GitActor(role="operator", actor_id="test_operator"),
    )
    repository = state.git.configure_remote(
        repository.id,
        GitRemoteConfigureRequest(
            url="https://example.invalid/private.git",
            visibility=GitRemoteVisibility.PRIVATE,
            confirmed=True,
            expected_version=repository.version,
            idempotency_key="configure-push-hook-key",
        ),
        actor=GitActor(role="operator", actor_id="test_operator"),
    )
    calls: list[str] = []
    contexts: list[dict[str, Any]] = []
    deny_before = True

    async def dispatch(
        lifecycle_point: LifecyclePoint,
        context: Any,
        *,
        recursion_depth: int = 0,
    ) -> HookDispatchResult:
        del recursion_depth
        calls.append(lifecycle_point.value)
        contexts.append(context.payload)
        if lifecycle_point is LifecyclePoint.GIT_BEFORE_PUSH and deny_before:
            denied = HookResult(decision="deny", reason="push blocked by policy")
            return HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision="deny",
                results=[denied],
            )
        if lifecycle_point is LifecyclePoint.GIT_AFTER_PUSH:
            denied = HookResult(decision="deny", reason="late observer decision")
            return HookDispatchResult(
                lifecycle_point=lifecycle_point,
                decision="deny",
                results=[denied],
            )
        return HookDispatchResult(lifecycle_point=lifecycle_point, decision="continue")

    service_calls = 0

    def push_remote(repository_id: str, request: Any, *, actor: Any) -> GitRemotePushResult:
        nonlocal service_calls
        del actor
        service_calls += 1
        calls.append("service.push_remote")
        return GitRemotePushResult(
            repository_id=repository_id,
            operation_id=f"gitop_hook_{service_calls}",
            remote_name=request.remote_name,
            refspec=f"{request.source_commit}:{request.target_ref}",
            pushed_commit=request.source_commit,
            visibility=GitRemoteVisibility.PRIVATE,
        )

    monkeypatch.setattr(state.hooks, "dispatch", dispatch)
    monkeypatch.setattr(state.git, "push_remote", push_remote)

    async def inline_to_thread(function: Any, *arguments: Any) -> Any:
        return function(*arguments)

    monkeypatch.setattr(
        "punty.api.routers.workspace_git.asyncio.to_thread",
        inline_to_thread,
    )
    monkeypatch.setattr(
        state,
        "settings",
        replace(state.settings, auth_required=True),
    )
    body = GitRemotePushRequest(
        remote_name="origin",
        source_commit=repository.head_commit or "",
        target_ref="refs/heads/main",
        confirmed=True,
        expected_version=repository.version,
        idempotency_key="push-hook-denied-key",
    )

    with pytest.raises(PolicyDenied, match=r"git\.before_push stopped the operation"):
        await push_workspace_remote(workspace.id, body, state)
    assert service_calls == 0
    assert calls == [
        LifecyclePoint.COMMAND_BEFORE_VALIDATE.value,
        LifecyclePoint.GIT_BEFORE_PUSH.value,
    ]

    deny_before = False
    calls.clear()
    contexts.clear()
    accepted = await push_workspace_remote(
        workspace.id,
        body.model_copy(update={"idempotency_key": "push-hook-accepted-key"}),
        state,
    )
    assert accepted.pushed_commit == repository.head_commit
    assert service_calls == 1
    assert calls == [
        LifecyclePoint.COMMAND_BEFORE_VALIDATE.value,
        LifecyclePoint.GIT_BEFORE_PUSH.value,
        "service.push_remote",
        LifecyclePoint.GIT_AFTER_PUSH.value,
        LifecyclePoint.COMMAND_AFTER_ACCEPT.value,
    ]
    git_after_context = contexts[calls.index(LifecyclePoint.GIT_AFTER_PUSH.value) - 1]
    assert set(git_after_context) == {
        "repository_id",
        "remote_name",
        "source_commit",
        "target_ref",
        "visibility",
        "operation_id",
        "pushed_commit",
    }
    assert "url" not in str(contexts).lower()


@pytest.mark.asyncio
async def test_remote_routes_fail_closed_before_authority_when_auth_is_disabled() -> None:
    class UnreachedGit:
        calls = 0

        def get_workspace_repository(self, _workspace_id: str) -> Any:
            self.calls += 1
            raise AssertionError("Git authority must not be reached")

    git = UnreachedGit()
    app = cast(
        AppState,
        SimpleNamespace(
            settings=SimpleNamespace(auth_required=False),
            git=git,
        ),
    )
    commit = "a" * 40
    with pytest.raises(PolicyDenied, match="authenticated operator confirmation"):
        await fetch_workspace_remote(
            "ws_auth_disabled",
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=commit,
                confirmed=True,
                expected_version=1,
                idempotency_key="fetch-auth-disabled-key",
            ),
            app,
        )
    with pytest.raises(PolicyDenied, match="authenticated operator confirmation"):
        await push_workspace_remote(
            "ws_auth_disabled",
            GitRemotePushRequest(
                source_commit=commit,
                target_ref="refs/heads/main",
                confirmed=True,
                expected_version=1,
                idempotency_key="push-auth-disabled-key",
            ),
            app,
        )
    assert git.calls == 0
