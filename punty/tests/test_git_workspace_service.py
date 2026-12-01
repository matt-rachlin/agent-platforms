from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from punty.domain import WorkspaceState
from punty.errors import Conflict, PolicyDenied
from punty.events.models import EventAppend
from punty.workspace.git import discover_git_repository, read_status
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitCommitRequest,
    GitIntegrationAbortRequest,
    GitIntegrationContinueRequest,
    GitIntegrationCreateRequest,
    GitIntegrationPromoteRequest,
    GitIntegrationState,
    GitIntegrationVerifyRequest,
    GitRemoteConfigureRequest,
    GitRemoteVisibility,
    GitRepositoryCreateRequest,
    GitVerificationResult,
    GitWorktreeAllocateRequest,
    GitWorktreeReleaseRequest,
)
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager


class RecordingEvents:
    def __init__(self) -> None:
        self.items: list[EventAppend] = []

    def append_sync(self, request: EventAppend) -> None:
        self.items.append(request)


class PassingVerifier:
    def verify(
        self,
        *,
        repository_id: str,
        integration_id: str,
        worktree_path: Path,
        commit: str,
        evidence_refs: list[str],
    ) -> GitVerificationResult:
        del repository_id, integration_id, worktree_path
        return GitVerificationResult(
            commit=commit,
            passed=True,
            evidence_refs=[*evidence_refs, "artifact_gate"],
            checks=[{"name": "focused-test-gate", "passed": True}],
        )


def _git(root: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=check,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def git_authority(
    sqlite_store: Any, tmp_path: Path
) -> tuple[GitWorkspaceService, Any, RecordingEvents]:
    events = RecordingEvents()
    manager = WorkspaceManager(tmp_path / "managed", (tmp_path,))
    service = GitWorkspaceService(
        store=sqlite_store,
        workspace_manager=manager,
        worktree_root=tmp_path / "state" / "worktrees",
        event_sink=events,
        verifier=PassingVerifier(),
    )
    return service, sqlite_store, events


def _operator() -> GitActor:
    return GitActor(role=GitActorRole.OPERATOR, actor_id="operator_test")


def _register(
    service: GitWorkspaceService,
    store: Any,
    root: Path,
    *,
    contents: bool = False,
) -> Any:
    root.mkdir(parents=True)
    if contents:
        (root / "shared.txt").write_text("base\n", encoding="utf-8")
    workspace = store.create_workspace("git-authority-test", str(root))
    repository = service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            confirm_non_empty=contents,
            idempotency_key=f"register-{workspace.id}",
        ),
        actor=_operator(),
    )
    return repository


def _allocate(
    service: GitWorkspaceService,
    repository_id: str,
    *,
    suffix: str,
) -> Any:
    repository = service.get_repository(repository_id)
    store = service.store
    run = store.create_run(
        repository.workspace_id,
        f"Git authority {suffix}",
        "git-test-agent",
        "logical/general",
        1.0,
    )
    definition = store.upsert_agent_definition(
        {
            "name": "git-test-agent",
            "title": "Git Test Agent",
            "description": "Exercises governed worktrees.",
            "source": "test",
            "status": "active",
            "version": "1.0.0",
        },
        "git-test-agent-v1",
    )
    agent = store.create_agent_instance(
        run.id,
        str(definition["id"]),
        f"git-test-agent-{suffix}",
        "Git Test Agent",
        "logical/general",
        {"git.commit"},
    )
    task = store.create_task(run.id, f"Task {suffix}", "Git authority test", 1)
    return service.allocate_worktree(
        repository_id,
        GitWorktreeAllocateRequest(
            run_id=run.id,
            agent_instance_id=agent.id,
            task_id=task.id,
            idempotency_key=f"allocate-{suffix}",
        ),
        actor=_operator(),
    )


def _agent(worktree: Any) -> GitActor:
    return GitActor(
        role=GitActorRole.AGENT,
        actor_id=worktree.agent_instance_id,
        run_id=worktree.run_id,
        task_id=worktree.task_id,
        agent_instance_id=worktree.agent_instance_id,
    )


def _commit(
    service: GitWorkspaceService,
    worktree: Any,
    *,
    subject: str,
    key: str,
) -> Any:
    return service.commit_worktree(
        worktree.id,
        GitCommitRequest(
            subject=subject,
            evidence_refs=[f"artifact_{key}"],
            expected_parent=worktree.current_commit,
            expected_version=worktree.version,
            idempotency_key=f"commit-{key}",
        ),
        actor=_agent(worktree),
    )


def test_primary_and_linked_worktrees_resolve_one_hardened_repository(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    linked = tmp_path / "linked"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "config", "user.name", "Test")
    _git(primary, "config", "user.email", "test@example.invalid")
    (primary / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(primary, "add", "tracked.txt")
    _git(primary, "commit", "-qm", "base")
    _git(primary, "worktree", "add", "-q", "-b", "linked-branch", str(linked))

    primary_layout = discover_git_repository(primary)
    linked_layout = discover_git_repository(linked)

    assert primary_layout is not None and primary_layout.primary is True
    assert linked_layout is not None and linked_layout.primary is False
    assert linked_layout.common_git_dir == primary_layout.common_git_dir
    projection = read_status(
        linked,
        workspace_id="ws_linked",
        workspace_state=WorkspaceState.ACTIVE,
    )
    assert projection.repository is True
    assert projection.branch is not None and projection.branch.head == "linked-branch"

    _git(primary, "config", "merge.pwn.driver", str(tmp_path / "malicious"))
    with pytest.raises(PolicyDenied, match="command-capable"):
        discover_git_repository(linked)


def test_importing_linked_feature_worktree_preserves_primary_default_branch(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = git_authority
    primary = tmp_path / "primary"
    linked = tmp_path / "linked-feature"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "config", "user.name", "Test")
    _git(primary, "config", "user.email", "test@example.invalid")
    (primary / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(primary, "add", "tracked.txt")
    _git(primary, "commit", "-qm", "base")
    _git(primary, "worktree", "add", "-q", "-b", "feature", str(linked))
    workspace = store.create_workspace("linked-feature", str(linked))

    repository = service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            mode="import",
            default_branch="main",
            trust_confirmed=True,
            idempotency_key="import-linked-feature",
        ),
        actor=_operator(),
    )

    assert repository.canonical_root == str(linked.resolve())
    assert repository.default_branch == "main"
    assert repository.common_git_dir == str((primary / ".git").resolve())


def test_initialization_is_local_confirmed_and_idempotent(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, events = git_authority
    root = tmp_path / "workspace"
    repository = _register(service, store, root)

    assert repository.remote_visibility is GitRemoteVisibility.LOCAL
    assert repository.remote_name is None
    assert repository.head_commit == _git(root, "rev-parse", "HEAD").stdout.strip()
    assert service.list_remotes(repository.id) == []
    assert events.items[-1].event_kind == "git.repository_initialized"

    request = GitRepositoryCreateRequest(
        trust_confirmed=True,
        idempotency_key=str(repository.provenance["idempotency_key"]),
    )
    assert (
        service.register_workspace(repository.workspace_id, request, actor=_operator()).id
        == repository.id
    )

    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "keep.txt").write_text("keep\n", encoding="utf-8")
    workspace = store.create_workspace("requires-confirmation", str(nonempty))
    with pytest.raises(PolicyDenied, match="contents confirmation"):
        service.register_workspace(
            workspace.id,
            GitRepositoryCreateRequest(
                trust_confirmed=True,
                idempotency_key="nonempty-without-confirmation",
            ),
            actor=_operator(),
        )
    assert not (nonempty / ".git").exists()

    imported_root = tmp_path / "imported"
    imported_root.mkdir()
    _git(imported_root, "init", "-q", "-b", "main")
    _git(imported_root, "config", "user.name", "Existing User")
    _git(imported_root, "config", "user.email", "existing@example.invalid")
    (imported_root / "existing.txt").write_text("history\n", encoding="utf-8")
    _git(imported_root, "add", "existing.txt")
    _git(imported_root, "commit", "-qm", "existing history")
    _git(imported_root, "remote", "add", "origin", "https://example.invalid/private.git")
    original_head = _git(imported_root, "rev-parse", "HEAD").stdout.strip()
    original_config = (imported_root / ".git/config").read_text(encoding="utf-8")
    imported_workspace = store.create_workspace("existing-repository", str(imported_root))
    imported = service.register_workspace(
        imported_workspace.id,
        GitRepositoryCreateRequest(
            mode="import",
            trust_confirmed=True,
            idempotency_key="import-existing-repository",
        ),
        actor=_operator(),
    )
    assert imported.head_commit == original_head
    assert imported.remote_visibility is GitRemoteVisibility.UNKNOWN
    assert (imported_root / ".git/config").read_text(encoding="utf-8") == original_config


def test_remote_binding_is_explicit_and_private_metadata_is_persisted(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = git_authority
    repository = _register(service, store, tmp_path / "workspace")
    unconfirmed = GitRemoteConfigureRequest(
        url="https://example.invalid/private.git",
        visibility=GitRemoteVisibility.PRIVATE,
        confirmed=False,
        expected_version=repository.version,
        idempotency_key="remote-unconfirmed-key",
    )
    with pytest.raises(PolicyDenied, match="explicit confirmation"):
        service.configure_remote(repository.id, unconfirmed, actor=_operator())
    assert service.list_remotes(repository.id) == []

    configured = service.configure_remote(
        repository.id,
        unconfirmed.model_copy(
            update={"confirmed": True, "idempotency_key": "remote-confirmed-key"}
        ),
        actor=_operator(),
    )
    assert configured.remote_visibility is GitRemoteVisibility.PRIVATE
    assert configured.remote_url == "https://example.invalid/private.git"
    assert service.list_remotes(repository.id)[0].visibility is GitRemoteVisibility.PRIVATE


def test_two_remote_configurations_serialize_before_physical_mutation(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, events = git_authority
    repository = _register(service, store, tmp_path / "remote-config-race")
    first_read = threading.Event()
    failures: list[BaseException] = []
    original_get = service.records.get_repository

    def intercept_get(repository_id: str) -> Any:
        value = original_get(repository_id)
        if threading.current_thread().name == "stale-remote-configuration":
            first_read.set()
        return value

    monkeypatch.setattr(service.records, "get_repository", intercept_get)

    def stale_configuration() -> None:
        try:
            service.configure_remote(
                repository.id,
                GitRemoteConfigureRequest(
                    url="https://loser.invalid/private.git",
                    visibility=GitRemoteVisibility.PRIVATE,
                    confirmed=True,
                    expected_version=repository.version,
                    idempotency_key="stale-remote-configuration",
                ),
                actor=_operator(),
            )
        except BaseException as exc:
            failures.append(exc)

    repository_lock = service._lock_for(repository)
    with repository_lock:
        worker = threading.Thread(
            target=stale_configuration,
            name="stale-remote-configuration",
        )
        worker.start()
        assert first_read.wait(timeout=5)
        winner = service.configure_remote(
            repository.id,
            GitRemoteConfigureRequest(
                url="https://winner.invalid/private.git",
                visibility=GitRemoteVisibility.PRIVATE,
                confirmed=True,
                expected_version=repository.version,
                idempotency_key="winning-remote-configuration",
            ),
            actor=_operator(),
        )
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], Conflict)
    assert "repository version changed" in str(failures[0])
    persisted = service.records.get_repository(repository.id)
    assert persisted.version == winner.version
    assert persisted.remote_url == "https://winner.invalid/private.git"
    assert _git(
        Path(repository.canonical_root),
        "config",
        "--get-all",
        "remote.origin.url",
    ).stdout.splitlines() == ["https://winner.invalid/private.git"]
    with store.read_connection() as connection:
        loser = store.fetchone(
            connection,
            "SELECT state FROM git_operations WHERE idempotency_key=?",
            ("stale-remote-configuration",),
        )
    assert loser is not None and loser["state"] == "failed"
    configured_events = [
        item for item in events.items if item.event_kind == "git.remote_configured"
    ]
    assert len(configured_events) == 1


def test_agent_worktrees_are_distinct_and_commits_have_contiguous_trailers(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = git_authority
    repository = _register(service, store, tmp_path / "workspace", contents=True)
    first = _allocate(service, repository.id, suffix="first")
    second = _allocate(service, repository.id, suffix="second")

    assert first.path != second.path
    assert first.branch != second.branch
    assert Path(first.path, ".git").is_file()
    assert Path(second.path, ".git").is_file()
    first_layout = discover_git_repository(Path(first.path))
    assert first_layout is not None
    assert first_layout.common_git_dir == Path(repository.common_git_dir)

    with pytest.raises(PolicyDenied, match="default branch"):
        service.allocate_worktree(
            repository.id,
            GitWorktreeAllocateRequest(
                run_id="run_main",
                agent_instance_id="agentinst_main",
                task_id="task_main",
                branch="main",
                idempotency_key="allocate-protected-main",
            ),
            actor=_operator(),
        )

    Path(first.path, "first.txt").write_text("first\n", encoding="utf-8")
    result = _commit(service, first, subject="Agent result", key="first")
    message = _git(Path(first.path), "show", "-s", "--format=%B", result.commit).stdout
    assert (
        "\n".join(
            (
                f"Punty-Run: {first.run_id}",
                f"Punty-Agent: {first.agent_instance_id}",
                f"Punty-Task: {first.task_id}",
                f"Punty-Worktree: {first.id}",
                "Punty-Evidence: artifact_first",
            )
        )
        in message
    )

    wrong_agent = GitActor(
        role=GitActorRole.AGENT,
        actor_id="agentinst_intruder",
        agent_instance_id="agentinst_intruder",
    )
    with pytest.raises(PolicyDenied, match="does not own"):
        service.commit_worktree(
            second.id,
            GitCommitRequest(
                subject="forbidden",
                expected_version=second.version,
                idempotency_key="forbidden-commit-key",
            ),
            actor=wrong_agent,
        )


def test_release_wins_before_stale_commit_without_index_or_head_mutation(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, events = git_authority
    repository = _register(service, store, tmp_path / "commit-release-race", contents=True)
    worktree = _allocate(service, repository.id, suffix="commit-release-race")
    path = Path(worktree.path)
    Path(path, "losing-change.txt").write_text("must remain unstaged\n", encoding="utf-8")
    head_before = _git(path, "rev-parse", "HEAD").stdout.strip()
    index_before = _git(path, "diff", "--cached", "--name-only").stdout
    status_before = _git(path, "status", "--porcelain=v1").stdout

    first_read = threading.Event()
    failures: list[BaseException] = []
    stale_mutations: list[list[str]] = []
    original_get = service.records.get_worktree
    original_run_ok = service._run_ok

    def intercept_get(worktree_id: str) -> Any:
        value = original_get(worktree_id)
        if threading.current_thread().name == "stale-worktree-commit":
            first_read.set()
        return value

    def intercept_run_ok(root: Path, argv: Any, *, read_only: bool) -> Any:
        if threading.current_thread().name == "stale-worktree-commit" and not read_only:
            stale_mutations.append(list(argv))
        return original_run_ok(root, argv, read_only=read_only)

    monkeypatch.setattr(service.records, "get_worktree", intercept_get)
    monkeypatch.setattr(service, "_run_ok", intercept_run_ok)

    def stale_commit() -> None:
        try:
            service.commit_worktree(
                worktree.id,
                GitCommitRequest(
                    subject="This commit must lose",
                    expected_parent=worktree.current_commit,
                    expected_version=worktree.version,
                    idempotency_key="stale-worktree-commit-command",
                ),
                actor=_agent(worktree),
            )
        except BaseException as exc:
            failures.append(exc)

    repository_lock = service._lock_for(repository)
    with repository_lock:
        worker = threading.Thread(target=stale_commit, name="stale-worktree-commit")
        worker.start()
        assert first_read.wait(timeout=5)
        released = service.release_worktree(
            worktree.id,
            GitWorktreeReleaseRequest(
                reason="release wins before stale commit mutation",
                expected_version=worktree.version,
                idempotency_key="winning-worktree-release-command",
            ),
            actor=_agent(worktree),
        )
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], Conflict)
    assert stale_mutations == []
    persisted = service.records.get_worktree(worktree.id)
    assert persisted == released
    assert persisted.current_commit == head_before
    assert _git(path, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(path, "diff", "--cached", "--name-only").stdout == index_before
    assert _git(path, "status", "--porcelain=v1").stdout == status_before
    with store.read_connection() as connection:
        loser = store.fetchone(
            connection,
            "SELECT state FROM git_operations WHERE idempotency_key=?",
            ("stale-worktree-commit-command",),
        )
    assert loser is not None and loser["state"] == "failed"
    assert not any(item.event_kind == "git.commit_created" for item in events.items)


def test_conflict_abort_retains_work_and_exact_gate_promotes_only_rechecked_sha(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = git_authority
    repository = _register(service, store, tmp_path / "workspace", contents=True)
    first = _allocate(service, repository.id, suffix="conflict-a")
    second = _allocate(service, repository.id, suffix="conflict-b")
    Path(first.path, "shared.txt").write_text("first\n", encoding="utf-8")
    Path(second.path, "shared.txt").write_text("second\n", encoding="utf-8")
    first_commit = _commit(service, first, subject="First conflict", key="conflict-a")
    second_commit = _commit(service, second, subject="Second conflict", key="conflict-b")

    conflicted = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            run_id=first.run_id,
            source_refs=[first_commit.commit, second_commit.commit],
            idempotency_key="integration-conflict-key",
        ),
        actor=_operator(),
    )
    assert conflicted.state is GitIntegrationState.CONFLICTED
    conflict_worktree = service.get_worktree(str(conflicted.conflict_refs["worktree_id"]))
    assert Path(conflict_worktree.path, "shared.txt").exists()
    assert conflicted.conflict_refs["paths"] == ["shared.txt"]

    aborted = service.abort_integration(
        conflicted.id,
        GitIntegrationAbortRequest(
            reason="preserve for operator inspection",
            expected_version=conflicted.version,
            idempotency_key="integration-abort-key",
        ),
        actor=_operator(),
    )
    assert aborted.state is GitIntegrationState.ABORTED
    assert Path(conflict_worktree.path).exists()
    assert _git(
        Path(conflict_worktree.path), "diff", "--name-only", "--diff-filter=U"
    ).stdout.strip()

    left = _allocate(service, repository.id, suffix="clean-left")
    right = _allocate(service, repository.id, suffix="clean-right")
    Path(left.path, "left.txt").write_text("left\n", encoding="utf-8")
    Path(right.path, "right.txt").write_text("right\n", encoding="utf-8")
    left_commit = _commit(service, left, subject="Left", key="clean-left")
    right_commit = _commit(service, right, subject="Right", key="clean-right")
    integration = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            run_id=left.run_id,
            source_refs=[left_commit.commit, right_commit.commit],
            idempotency_key="integration-clean-key",
        ),
        actor=_operator(),
    )
    assert integration.state is GitIntegrationState.READY
    assert integration.integrated_commit is not None
    verified = service.verify_integration(
        integration.id,
        GitIntegrationVerifyRequest(
            expected_commit=integration.integrated_commit,
            expected_version=integration.version,
            evidence_refs=["artifact_review"],
            idempotency_key="integration-verify-key",
        ),
        actor=_operator(),
    )
    assert verified.state is GitIntegrationState.VERIFIED
    with pytest.raises(PolicyDenied, match="requires one of"):
        service.promote_integration(
            verified.id,
            GitIntegrationPromoteRequest(
                expected_commit=verified.integrated_commit or "",
                expected_version=verified.version,
                idempotency_key="agent-cannot-promote-key",
            ),
            actor=GitActor(
                role=GitActorRole.AGENT,
                actor_id="agentinst_untrusted",
                agent_instance_id="agentinst_untrusted",
            ),
        )
    promoted = service.promote_integration(
        verified.id,
        GitIntegrationPromoteRequest(
            expected_commit=verified.integrated_commit or "",
            expected_version=verified.version,
            idempotency_key="integration-promote-key",
        ),
        actor=_operator(),
    )
    assert promoted.state is GitIntegrationState.PROMOTED
    assert (
        _git(Path(repository.canonical_root), "rev-parse", "HEAD").stdout.strip()
        == promoted.promotion_commit
    )


def test_abort_cannot_be_overwritten_by_a_stale_conflict_continue(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, events = git_authority
    repository = _register(service, store, tmp_path / "continue-race", contents=True)
    first = _allocate(service, repository.id, suffix="continue-race-a")
    second = _allocate(service, repository.id, suffix="continue-race-b")
    Path(first.path, "shared.txt").write_text("continue race a\n", encoding="utf-8")
    Path(second.path, "shared.txt").write_text("continue race b\n", encoding="utf-8")
    first_commit = _commit(service, first, subject="Continue race A", key="continue-race-a")
    second_commit = _commit(service, second, subject="Continue race B", key="continue-race-b")
    conflicted = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            source_refs=[first_commit.commit, second_commit.commit],
            idempotency_key="continue-race-integration",
        ),
        actor=_operator(),
    )
    assert conflicted.state is GitIntegrationState.CONFLICTED

    first_read = threading.Event()
    failures: list[BaseException] = []
    original_get = service.records.get_integration

    def intercept_get(integration_id: str) -> Any:
        value = original_get(integration_id)
        if threading.current_thread().name == "stale-integration-continue":
            first_read.set()
        return value

    monkeypatch.setattr(service.records, "get_integration", intercept_get)

    def stale_continue() -> None:
        try:
            service.continue_integration(
                conflicted.id,
                GitIntegrationContinueRequest(
                    expected_version=conflicted.version,
                    idempotency_key="continue-race-stale-command",
                ),
                actor=_operator(),
            )
        except BaseException as exc:
            failures.append(exc)

    repository_lock = service._lock_for(repository)
    with repository_lock:
        worker = threading.Thread(
            target=stale_continue,
            name="stale-integration-continue",
        )
        worker.start()
        assert first_read.wait(timeout=5)
        aborted = service.abort_integration(
            conflicted.id,
            GitIntegrationAbortRequest(
                reason="abort wins the serialized integration transition",
                expected_version=conflicted.version,
                idempotency_key="continue-race-abort-command",
            ),
            actor=_operator(),
        )
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], Conflict)
    assert aborted.state is GitIntegrationState.ABORTED
    assert service.records.get_integration(conflicted.id).state is GitIntegrationState.ABORTED
    assert events.items[-1].event_kind == "git.integration_aborted"


def test_abort_cannot_race_stale_promotion_or_fast_forward_main(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, events = git_authority
    repository = _register(service, store, tmp_path / "promotion-race", contents=True)
    source = _allocate(service, repository.id, suffix="promotion-race")
    Path(source.path, "promote.txt").write_text("promote race\n", encoding="utf-8")
    committed = _commit(service, source, subject="Promotion race", key="promotion-race")
    integration = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            source_refs=[committed.commit],
            idempotency_key="promotion-race-integration",
        ),
        actor=_operator(),
    )
    verified = service.verify_integration(
        integration.id,
        GitIntegrationVerifyRequest(
            expected_commit=integration.integrated_commit or "",
            expected_version=integration.version,
            idempotency_key="promotion-race-verification",
        ),
        actor=_operator(),
    )
    main_path = Path(repository.canonical_root)
    main_before = _git(main_path, "rev-parse", "HEAD").stdout.strip()

    first_read = threading.Event()
    failures: list[BaseException] = []
    original_get = service.records.get_integration

    def intercept_get(integration_id: str) -> Any:
        value = original_get(integration_id)
        if threading.current_thread().name == "stale-integration-promotion":
            first_read.set()
        return value

    monkeypatch.setattr(service.records, "get_integration", intercept_get)

    def stale_promote() -> None:
        try:
            service.promote_integration(
                verified.id,
                GitIntegrationPromoteRequest(
                    expected_commit=verified.integrated_commit or "",
                    expected_version=verified.version,
                    idempotency_key="promotion-race-stale-command",
                ),
                actor=_operator(),
            )
        except BaseException as exc:
            failures.append(exc)

    repository_lock = service._lock_for(repository)
    with repository_lock:
        worker = threading.Thread(
            target=stale_promote,
            name="stale-integration-promotion",
        )
        worker.start()
        assert first_read.wait(timeout=5)
        aborted = service.abort_integration(
            verified.id,
            GitIntegrationAbortRequest(
                reason="abort wins before protected-main mutation",
                expected_version=verified.version,
                idempotency_key="promotion-race-abort-command",
            ),
            actor=_operator(),
        )
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], Conflict)
    assert aborted.state is GitIntegrationState.ABORTED
    assert service.records.get_integration(verified.id).state is GitIntegrationState.ABORTED
    assert _git(main_path, "rev-parse", "HEAD").stdout.strip() == main_before
    assert events.items[-1].event_kind == "git.integration_aborted"
    assert not any(item.event_kind == "git.integration_promoted" for item in events.items)


def test_abort_wins_before_stale_verification_without_calling_gate(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, events = git_authority
    repository = _register(service, store, tmp_path / "verification-race", contents=True)
    source = _allocate(service, repository.id, suffix="verification-race")
    Path(source.path, "verify.txt").write_text("verify race\n", encoding="utf-8")
    committed = _commit(service, source, subject="Verification race", key="verification-race")
    integration = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            source_refs=[committed.commit],
            idempotency_key="verification-race-integration",
        ),
        actor=_operator(),
    )
    assert integration.state is GitIntegrationState.READY

    verifier_calls = 0
    original_verify = service.verifier.verify

    def count_verify(**kwargs: Any) -> GitVerificationResult:
        nonlocal verifier_calls
        verifier_calls += 1
        return original_verify(**kwargs)

    monkeypatch.setattr(service.verifier, "verify", count_verify)
    first_read = threading.Event()
    failures: list[BaseException] = []
    original_get = service.records.get_integration

    def intercept_get(integration_id: str) -> Any:
        value = original_get(integration_id)
        if threading.current_thread().name == "stale-integration-verification":
            first_read.set()
        return value

    monkeypatch.setattr(service.records, "get_integration", intercept_get)

    def stale_verify() -> None:
        try:
            service.verify_integration(
                integration.id,
                GitIntegrationVerifyRequest(
                    expected_commit=integration.integrated_commit or "",
                    expected_version=integration.version,
                    idempotency_key="verification-race-stale-command",
                ),
                actor=_operator(),
            )
        except BaseException as exc:
            failures.append(exc)

    repository_lock = service._lock_for(repository)
    with repository_lock:
        worker = threading.Thread(
            target=stale_verify,
            name="stale-integration-verification",
        )
        worker.start()
        assert first_read.wait(timeout=5)
        aborted = service.abort_integration(
            integration.id,
            GitIntegrationAbortRequest(
                reason="abort wins before configured verifier invocation",
                expected_version=integration.version,
                idempotency_key="verification-race-abort-command",
            ),
            actor=_operator(),
        )
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], Conflict)
    assert verifier_calls == 0
    assert aborted.state is GitIntegrationState.ABORTED
    assert service.records.get_integration(integration.id).state is GitIntegrationState.ABORTED
    with store.read_connection() as connection:
        loser = store.fetchone(
            connection,
            "SELECT state FROM git_operations WHERE idempotency_key=?",
            ("verification-race-stale-command",),
        )
    assert loser is not None and loser["state"] == "failed"
    assert events.items[-1].event_kind == "git.integration_aborted"
    assert not any(item.event_kind == "git.integration_verified" for item in events.items)


def test_workspace_git_policy_example_is_strictly_valid() -> None:
    root = Path(__file__).resolve().parents[1]
    schema = json.loads((root / "schemas/workspace-git-policy.schema.json").read_text())
    example = yaml.safe_load((root / "examples/git/default-workspace-git.yaml").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.Draft202012Validator(schema).validate(example)

    insecure = json.loads(json.dumps(example))
    insecure["remote_policy"]["credentials_in_sandbox"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(insecure)


def test_shared_sqlite_schema_uses_object_defaults_for_git_projections(
    sqlite_store: Any,
) -> None:
    def columns(table: str) -> dict[str, Any]:
        with sqlite_store.read_connection() as connection:
            rows = sqlite_store.fetchall(connection, f"PRAGMA table_info({table})")
        return {str(row["name"]): row for row in rows}

    repositories = columns("git_repositories")
    integrations = columns("git_integrations")
    operations = columns("git_operations")
    assert repositories["remote_visibility"]["notnull"] == 1
    assert repositories["remote_visibility"]["dflt_value"] == "'local'"
    assert integrations["conflict_refs_json"]["dflt_value"] == "'{}'"
    assert integrations["gate_result_json"]["notnull"] == 1
    assert integrations["gate_result_json"]["dflt_value"] == "'{}'"
    assert operations["result_json"]["notnull"] == 1
    assert operations["result_json"]["dflt_value"] == "'{}'"


def test_recovery_reports_orphans_and_preserves_incomplete_operations(
    git_authority: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = git_authority
    repository = _register(service, store, tmp_path / "workspace")
    _allocate(service, repository.id, suffix="recovery")
    orphan = tmp_path / "operator-orphan"
    _git(
        Path(repository.canonical_root),
        "worktree",
        "add",
        "-q",
        "-b",
        "operator-orphan",
        str(orphan),
    )
    operation, created = service.records.begin_operation(
        repository_id=repository.id,
        operation="simulated_interrupted_command",
        idempotency_key="interrupted-operation-key",
        request={"test": True},
    )
    assert created is True

    recovery = service.recover(repository.id, actor=_operator())

    assert str(orphan.resolve()) in recovery.orphan_paths
    assert operation.id in recovery.recovered_operation_ids
    assert orphan.exists()


def test_openapi_exposes_typed_git_authority_routes(harness_env: Path) -> None:
    from punty.api.app import create_app

    paths = create_app().openapi()["paths"]
    expected = {
        "/api/v1/workspaces/{workspace_id}/repositories",
        "/api/v1/workspaces/{workspace_id}/repository",
        "/api/v1/repositories/{repository_id}",
        "/api/v1/repositories/{repository_id}/remotes",
        "/api/v1/workspaces/{workspace_id}/git/fetch",
        "/api/v1/workspaces/{workspace_id}/git/push",
        "/api/v1/repositories/{repository_id}/agent-worktrees",
        "/api/v1/worktrees/{worktree_id}",
        "/api/v1/worktrees/{worktree_id}/commit",
        "/api/v1/repositories/{repository_id}/integrations",
        "/api/v1/integrations/{integration_id}",
        "/api/v1/integrations/{integration_id}/verify",
        "/api/v1/integrations/{integration_id}/promote",
    }
    assert expected <= paths.keys()
    assert paths["/api/v1/worktrees/{worktree_id}/commit"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"].endswith("/GitCommitResult")
    assert paths["/api/v1/workspaces/{workspace_id}/git/fetch"]["post"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]["$ref"].endswith("/GitRemoteFetchResult")
    assert paths["/api/v1/workspaces/{workspace_id}/git/push"]["post"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]["$ref"].endswith("/GitRemotePushResult")
