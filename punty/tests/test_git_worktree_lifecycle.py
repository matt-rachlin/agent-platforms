from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from punty.domain import WorkspaceState
from punty.errors import Conflict, PolicyDenied
from punty.events.models import EventAppend
from punty.workspace.git import discover_git_repository
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitBranchCleanupRequest,
    GitCleanupState,
    GitCommitRequest,
    GitIntegrationCreateRequest,
    GitIntegrationPromoteRequest,
    GitIntegrationVerifyRequest,
    GitOperationState,
    GitRepositoryCreateRequest,
    GitVerificationResult,
    GitWorktreeAllocateRequest,
    GitWorktreeLockRequest,
    GitWorktreeMoveRequest,
    GitWorktreePruneRequest,
    GitWorktreeReleaseRequest,
    GitWorktreeRemoveRequest,
    GitWorktreeRepairRequest,
    GitWorktreeState,
    GitWorktreeUnlockRequest,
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
            evidence_refs=evidence_refs,
            checks=[{"name": "lifecycle-test-gate", "passed": True}],
        )


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture()
def lifecycle(
    sqlite_store: Any, tmp_path: Path
) -> tuple[GitWorkspaceService, Any, RecordingEvents]:
    events = RecordingEvents()
    service = GitWorkspaceService(
        store=sqlite_store,
        workspace_manager=WorkspaceManager(tmp_path / "managed", (tmp_path,)),
        worktree_root=tmp_path / "state" / "worktrees",
        event_sink=events,
        verifier=PassingVerifier(),
    )
    return service, sqlite_store, events


def _operator() -> GitActor:
    return GitActor(role=GitActorRole.OPERATOR, actor_id="operator_lifecycle")


def _register(service: GitWorkspaceService, store: Any, root: Path) -> Any:
    root.mkdir(parents=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    workspace = store.create_workspace("git-lifecycle", str(root))
    return service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            confirm_non_empty=True,
            idempotency_key=f"register-{workspace.id}",
        ),
        actor=_operator(),
    )


def _allocate(
    service: GitWorkspaceService,
    repository: Any,
    suffix: str,
    *,
    base_commit: str | None = None,
) -> Any:
    run = service.store.create_run(
        repository.workspace_id,
        f"Lifecycle {suffix}",
        "git-lifecycle-agent",
        "logical/general",
        1.0,
    )
    definition = service.store.upsert_agent_definition(
        {
            "name": "git-lifecycle-agent",
            "title": "Git Lifecycle Agent",
            "description": "Exercises linked-worktree lifecycle policy.",
            "source": "test",
            "status": "active",
            "version": "1.0.0",
        },
        "git-lifecycle-agent-v1",
    )
    agent = service.store.create_agent_instance(
        run.id,
        str(definition["id"]),
        f"git-lifecycle-agent-{suffix}",
        "Git Lifecycle Agent",
        "logical/general",
        {"git.commit"},
    )
    task = service.store.create_task(run.id, f"Task {suffix}", "Lifecycle test", 1)
    return service.allocate_worktree(
        repository.id,
        GitWorktreeAllocateRequest(
            run_id=run.id,
            agent_instance_id=agent.id,
            task_id=task.id,
            base_commit=base_commit,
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
    suffix: str,
    evidence_refs: list[str],
) -> Any:
    Path(worktree.path, f"{suffix}.txt").write_text(f"{suffix}\n", encoding="utf-8")
    return service.commit_worktree(
        worktree.id,
        GitCommitRequest(
            subject=f"Lifecycle {suffix}",
            evidence_refs=evidence_refs,
            expected_parent=worktree.current_commit,
            expected_version=worktree.version,
            idempotency_key=f"commit-{suffix}",
        ),
        actor=_agent(worktree),
    )


def _promote(
    service: GitWorkspaceService,
    repository: Any,
    commit: str,
    suffix: str,
) -> None:
    integration = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            source_refs=[commit],
            idempotency_key=f"integration-{suffix}",
        ),
        actor=_operator(),
    )
    assert integration.integrated_commit is not None
    verified = service.verify_integration(
        integration.id,
        GitIntegrationVerifyRequest(
            expected_commit=integration.integrated_commit,
            expected_version=integration.version,
            idempotency_key=f"verify-{suffix}",
        ),
        actor=_operator(),
    )
    service.promote_integration(
        verified.id,
        GitIntegrationPromoteRequest(
            expected_commit=verified.integrated_commit or "",
            expected_version=verified.version,
            idempotency_key=f"promote-{suffix}",
        ),
        actor=_operator(),
    )


def _release(service: GitWorkspaceService, worktree: Any, suffix: str) -> Any:
    return service.release_worktree(
        worktree.id,
        GitWorktreeReleaseRequest(
            reason=f"complete {suffix}",
            expected_version=worktree.version,
            idempotency_key=f"release-{suffix}",
        ),
        actor=_agent(worktree),
    )


def test_unlock_and_move_preserve_lock_retention_and_exact_record(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "move")
    locked = service.lock_worktree(
        worktree.id,
        GitWorktreeLockRequest(
            reason="pause agent",
            expected_version=worktree.version,
            idempotency_key="lock-move-worktree",
        ),
        actor=_agent(worktree),
    )
    unlocked = service.unlock_worktree(
        locked.id,
        GitWorktreeUnlockRequest(
            reason="resume agent",
            expected_version=locked.version,
            idempotency_key="unlock-move-worktree",
        ),
        actor=_agent(locked),
    )
    assert unlocked.state is GitWorktreeState.ACTIVE
    assert unlocked.lease_expires_at is not None

    released = _release(service, unlocked, "move")
    old_path = Path(released.path)
    moved = service.move_worktree(
        released.id,
        GitWorktreeMoveRequest(
            destination_label="cold-storage",
            expected_version=released.version,
            idempotency_key="move-retained-worktree",
        ),
        actor=_operator(),
    )

    assert moved.state is GitWorktreeState.RETAINED
    assert moved.path != str(old_path)
    assert not old_path.exists()
    assert Path(moved.path).exists()
    assert discover_git_repository(Path(moved.path)) is not None
    physical = _git(Path(repository.canonical_root), "worktree", "list", "--porcelain")
    assert f"worktree {moved.path}" in physical
    assert "locked" in physical
    assert {event.event_kind for event in events.items} >= {
        "git.worktree_unlocked",
        "git.worktree_moved",
    }


def test_none_evidence_commit_can_be_removed_after_promotion_and_branch_cleaned(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "ordinary")
    committed = _commit(
        service,
        worktree,
        suffix="ordinary",
        evidence_refs=[],
    )
    _promote(service, repository, committed.commit, "ordinary")
    released = _release(service, committed.worktree, "ordinary")

    removed = service.remove_worktree(
        released.id,
        GitWorktreeRemoveRequest(
            reason="retention gate passed",
            expected_commit=committed.commit,
            expected_version=released.version,
            idempotency_key="remove-ordinary-worktree",
        ),
        actor=_operator(),
    )

    assert removed.state is GitWorktreeState.REMOVED
    assert removed.cleanup_state is GitCleanupState.RETAINED
    assert not Path(removed.path).exists()
    assert (
        _git(
            Path(repository.canonical_root),
            "rev-parse",
            "--verify",
            f"refs/heads/{removed.branch}",
        )
        == committed.commit
    )

    cleanup_request = GitBranchCleanupRequest(
        disposition="delete_if_merged",
        reason="retention period complete",
        expected_commit=committed.commit,
        expected_version=removed.version,
        idempotency_key="delete-ordinary-branch",
    )
    cleaned = service.cleanup_worktree_branch(
        removed.id,
        cleanup_request,
        actor=_operator(),
    )
    assert cleaned.disposition == "deleted"
    assert cleaned.worktree.cleanup_state is GitCleanupState.CLEANED
    assert (
        subprocess.run(
            [
                "git",
                "-C",
                repository.canonical_root,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{removed.branch}",
            ],
            check=False,
        ).returncode
        == 1
    )
    assert {event.event_kind for event in events.items} >= {
        "git.worktree_removed",
        "git.branch_retained",
        "git.branch_deleted",
    }
    recovery = service.recover(repository.id, actor=_operator())
    assert removed.id not in recovery.missing_worktree_ids
    assert service.get_worktree(removed.id).state is GitWorktreeState.REMOVED
    replayed = service.cleanup_worktree_branch(
        removed.id,
        cleanup_request,
        actor=_operator(),
    )
    assert replayed == cleaned


def test_material_commit_evidence_retains_promoted_worktree(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "evidence")
    material = _commit(
        service,
        worktree,
        suffix="evidence",
        evidence_refs=["artifact_security_review"],
    )
    committed = _commit(
        service,
        material.worktree,
        suffix="evidence-followup",
        evidence_refs=[],
    )
    _promote(service, repository, committed.commit, "evidence")
    released = _release(service, committed.worktree, "evidence")

    with pytest.raises(PolicyDenied, match="commit-evidence"):
        service.remove_worktree(
            released.id,
            GitWorktreeRemoveRequest(
                reason="must not remove evidence",
                expected_commit=committed.commit,
                expected_version=released.version,
                idempotency_key="remove-evidence-worktree",
            ),
            actor=_operator(),
        )

    assert Path(released.path).exists()
    assert service.get_worktree(released.id).state is GitWorktreeState.RETAINED
    assert all(
        operation.operation != "remove_worktree"
        for operation in service.records.list_recoverable_operations(repository.id)
    )


def test_dirty_and_unmerged_branch_worktrees_are_never_removed(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    dirty = _allocate(service, repository, "dirty")
    Path(dirty.path, "untracked.txt").write_text("retain\n", encoding="utf-8")
    dirty_released = _release(service, dirty, "dirty")
    with pytest.raises(Conflict, match="dirty or unmerged"):
        service.remove_worktree(
            dirty_released.id,
            GitWorktreeRemoveRequest(
                reason="unsafe cleanup",
                expected_commit=dirty_released.current_commit,
                expected_version=dirty_released.version,
                idempotency_key="remove-dirty-worktree",
            ),
            actor=_operator(),
        )
    assert Path(dirty_released.path, "untracked.txt").exists()

    unmerged = _allocate(service, repository, "unmerged")
    committed = _commit(service, unmerged, suffix="unmerged", evidence_refs=[])
    unmerged_released = _release(service, committed.worktree, "unmerged")
    with pytest.raises(PolicyDenied, match="unmerged worktree branches"):
        service.remove_worktree(
            unmerged_released.id,
            GitWorktreeRemoveRequest(
                reason="not integrated",
                expected_commit=committed.commit,
                expected_version=unmerged_released.version,
                idempotency_key="remove-unmerged-branch-worktree",
            ),
            actor=_operator(),
        )
    assert Path(unmerged_released.path).exists()


def test_ignored_material_is_retained_during_cleanup_and_recovery(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    root = tmp_path / "workspace"
    root.mkdir(parents=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    (root / ".gitignore").write_text("private-cache/\n", encoding="utf-8")
    workspace = store.create_workspace("git-ignored-retention", str(root))
    repository = service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            confirm_non_empty=True,
            idempotency_key="register-ignored-retention",
        ),
        actor=_operator(),
    )
    worktree = _allocate(service, repository, "ignored-retention")
    ignored = Path(worktree.path, "private-cache", "evidence.bin")
    ignored.parent.mkdir()
    ignored.write_bytes(b"material ignored content")
    released = _release(service, worktree, "ignored-retention")

    with pytest.raises(Conflict, match="dirty or unmerged"):
        service.remove_worktree(
            released.id,
            GitWorktreeRemoveRequest(
                reason="ignored material must not be discarded",
                expected_commit=released.current_commit,
                expected_version=released.version,
                idempotency_key="remove-ignored-material",
            ),
            actor=_operator(),
        )
    assert ignored.read_bytes() == b"material ignored content"

    recovery = service.recover(repository.id, actor=_operator())
    recovered = service.get_worktree(released.id)
    assert released.id in recovery.retained_worktree_ids
    assert recovered.state is GitWorktreeState.RETAINED
    assert recovered.cleanup_state is GitCleanupState.RETAINED
    assert ignored.read_bytes() == b"material ignored content"


def test_recovery_prune_retains_unknown_stale_metadata_then_explicit_repair_rebinds(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "repair")
    released = _release(service, worktree, "repair")
    original = Path(released.path)
    candidate = service.worktree_root / repository.workspace_id / "manual-move" / released.id
    candidate.parent.mkdir(parents=True)
    # Simulate an out-of-band operator move that also discarded the service lock.
    _git(Path(repository.canonical_root), "worktree", "unlock", str(original))
    shutil.move(str(original), str(candidate))

    recovery = service.recover(repository.id, actor=_operator())
    assert released.id in recovery.missing_worktree_ids
    missing = service.get_worktree(released.id)
    assert missing.state is GitWorktreeState.MISSING
    assert missing.cleanup_state is GitCleanupState.REPAIR_REQUIRED

    pruned = service.prune_worktrees(
        repository.id,
        GitWorktreePruneRequest(
            expected_version=repository.version,
            idempotency_key="prune-unknown-stale-entry",
        ),
        actor=_operator(),
    )
    assert pruned.pruned_worktree_ids == []
    assert str(original) in pruned.retained_paths

    repaired = service.repair_worktree(
        missing.id,
        GitWorktreeRepairRequest(
            candidate_path=str(candidate),
            reason="operator verified manual relocation",
            expected_version=missing.version,
            idempotency_key="repair-manually-moved-worktree",
        ),
        actor=_operator(),
    )
    assert repaired.state is GitWorktreeState.RETAINED
    assert repaired.path == str(candidate)
    assert repaired.lease_expires_at is None
    assert discover_git_repository(candidate) is not None
    assert {event.event_kind for event in events.items} >= {
        "git.worktree_pruned",
        "git.worktree_repaired",
    }


def test_prune_retains_recreated_unknown_metadata_at_historical_path(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "prune-terminal")
    released = _release(service, worktree, "prune-terminal")
    removed = service.remove_worktree(
        released.id,
        GitWorktreeRemoveRequest(
            reason="empty merged worktree",
            expected_commit=released.current_commit,
            expected_version=released.version,
            idempotency_key="remove-empty-prune-worktree",
        ),
        actor=_operator(),
    )

    historical_path = Path(removed.path)
    _git(
        Path(repository.canonical_root),
        "worktree",
        "add",
        str(historical_path),
        removed.branch,
    )
    quarantine = service.worktree_root / "quarantine" / removed.id
    quarantine.parent.mkdir(parents=True)
    shutil.move(str(historical_path), str(quarantine))
    historical_path.symlink_to(tmp_path / "missing-alias-target", target_is_directory=True)

    result = service.prune_worktrees(
        repository.id,
        GitWorktreePruneRequest(
            expected_version=repository.version,
            idempotency_key="prune-exact-terminal-entry",
        ),
        actor=_operator(),
    )

    assert result.pruned_worktree_ids == []
    assert result.retained_paths == [str(historical_path)]
    porcelain = _git(Path(repository.canonical_root), "worktree", "list", "--porcelain")
    assert str(historical_path) in porcelain
    assert quarantine.exists()
    assert historical_path.is_symlink()


def test_prune_removes_only_marker_bound_terminal_admin_record(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "prune-marker")
    released = _release(service, worktree, "prune-marker")
    historical_path = Path(released.path)
    quarantine = service.worktree_root / "quarantine" / released.id
    quarantine.parent.mkdir(parents=True)
    _git(Path(repository.canonical_root), "worktree", "unlock", str(historical_path))
    shutil.move(str(historical_path), str(quarantine))
    terminal = service.records.update_worktree(
        released.id,
        expected_version=released.version,
        current_commit=released.current_commit,
        state=GitWorktreeState.REMOVED,
        lease_expires_at=None,
        lock_reason="simulated terminal record with stale admin metadata",
        sandbox_ref=None,
        cleanup_state=GitCleanupState.RETAINED,
    )

    result = service.prune_worktrees(
        repository.id,
        GitWorktreePruneRequest(
            expected_version=repository.version,
            idempotency_key="prune-marker-bound-terminal",
        ),
        actor=_operator(),
    )

    assert result.pruned_worktree_ids == [terminal.id]
    assert result.retained_paths == []
    porcelain = _git(Path(repository.canonical_root), "worktree", "list", "--porcelain")
    assert str(historical_path) not in porcelain
    assert quarantine.exists()


def test_main_reachability_without_durable_promotion_retains_worktree(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "manual-main")
    committed = _commit(service, worktree, suffix="manual-main", evidence_refs=[])
    _git(Path(repository.canonical_root), "merge", "--ff-only", committed.commit)
    released = _release(service, committed.worktree, "manual-main")

    with pytest.raises(PolicyDenied, match="unpromoted"):
        service.remove_worktree(
            released.id,
            GitWorktreeRemoveRequest(
                reason="manual main reachability is not promotion evidence",
                expected_commit=committed.commit,
                expected_version=released.version,
                idempotency_key="remove-manually-advanced-main",
            ),
            actor=_operator(),
        )

    assert Path(released.path).exists()
    assert service.get_worktree(released.id).state is GitWorktreeState.RETAINED


def test_branch_cleanup_retains_ref_checked_out_by_unknown_worktree(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "checked-out-ref")
    committed = _commit(service, worktree, suffix="checked-out-ref", evidence_refs=[])
    _promote(service, repository, committed.commit, "checked-out-ref")
    released = _release(service, committed.worktree, "checked-out-ref")
    removed = service.remove_worktree(
        released.id,
        GitWorktreeRemoveRequest(
            reason="prepare checked-out ref test",
            expected_commit=committed.commit,
            expected_version=released.version,
            idempotency_key="remove-checked-out-ref-worktree",
        ),
        actor=_operator(),
    )
    unknown = tmp_path / "unknown-worktree"
    _git(
        Path(repository.canonical_root),
        "worktree",
        "add",
        str(unknown),
        removed.branch,
    )

    with pytest.raises(PolicyDenied, match="checked out"):
        service.cleanup_worktree_branch(
            removed.id,
            GitBranchCleanupRequest(
                disposition="delete_if_merged",
                reason="must retain a ref in physical use",
                expected_commit=committed.commit,
                expected_version=removed.version,
                idempotency_key="cleanup-checked-out-ref",
            ),
            actor=_operator(),
        )

    assert unknown.exists()
    assert (
        _git(
            Path(repository.canonical_root),
            "rev-parse",
            "--verify",
            f"refs/heads/{removed.branch}",
        )
        == committed.commit
    )


def test_recovery_blocks_head_branch_and_lock_drift_without_adopting_it(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")

    branch_drift = _allocate(service, repository, "branch-drift")
    branch_released = _release(service, branch_drift, "branch-drift")
    _git(Path(repository.canonical_root), "worktree", "unlock", branch_released.path)
    _git(Path(branch_released.path), "switch", "--detach")
    _git(
        Path(repository.canonical_root),
        "worktree",
        "lock",
        "--reason",
        "out-of-band branch drift",
        branch_released.path,
    )

    lock_drift = _allocate(service, repository, "lock-drift")
    lock_released = _release(service, lock_drift, "lock-drift")
    _git(Path(repository.canonical_root), "worktree", "unlock", lock_released.path)

    head_drift = _allocate(service, repository, "head-drift")
    head_released = _release(service, head_drift, "head-drift")
    _git(Path(repository.canonical_root), "worktree", "unlock", head_released.path)
    Path(head_released.path, "outside-authority.txt").write_text(
        "must not be adopted\n",
        encoding="utf-8",
    )
    _git(Path(head_released.path), "add", "--", "outside-authority.txt")
    _git(
        Path(head_released.path),
        "-c",
        "user.name=Out Of Band",
        "-c",
        "user.email=out-of-band@example.invalid",
        "commit",
        "--no-verify",
        "-qm",
        "outside authority",
    )
    _git(
        Path(repository.canonical_root),
        "worktree",
        "lock",
        "--reason",
        "out-of-band head drift",
        head_released.path,
    )

    dirty_active = _allocate(service, repository, "dirty-recovery")
    Path(dirty_active.path, "uncommitted.txt").write_text(
        "retain on restart\n",
        encoding="utf-8",
    )

    recovery = service.recover(repository.id, actor=_operator())
    recovered_branch = service.get_worktree(branch_released.id)
    recovered_lock = service.get_worktree(lock_released.id)
    recovered_head = service.get_worktree(head_released.id)
    recovered_dirty = service.get_worktree(dirty_active.id)

    assert {
        branch_released.id,
        lock_released.id,
        head_released.id,
        dirty_active.id,
    } <= set(recovery.retained_worktree_ids)
    assert recovered_branch.state is GitWorktreeState.BLOCKED
    assert recovered_branch.cleanup_state is GitCleanupState.REPAIR_REQUIRED
    assert recovered_branch.current_commit == branch_released.current_commit
    assert recovered_lock.state is GitWorktreeState.BLOCKED
    assert recovered_lock.cleanup_state is GitCleanupState.REPAIR_REQUIRED
    assert recovered_head.state is GitWorktreeState.BLOCKED
    assert recovered_head.cleanup_state is GitCleanupState.REPAIR_REQUIRED
    assert recovered_head.current_commit == head_released.current_commit
    assert recovered_dirty.state is GitWorktreeState.RETAINED
    assert recovered_dirty.cleanup_state is GitCleanupState.RETAINED
    assert Path(recovered_dirty.path, "uncommitted.txt").read_text(encoding="utf-8") == (
        "retain on restart\n"
    )
    physical = _git(Path(repository.canonical_root), "worktree", "list", "--porcelain")
    dirty_record = physical[physical.index(f"worktree {dirty_active.path}") :]
    assert "locked" in dirty_record.split("\n\n", 1)[0]


def test_default_branch_drift_cannot_move_or_remove_linked_worktree(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "default-drift")
    released = _release(service, worktree, "default-drift")
    original_path = Path(released.path)
    protected_commit = _git(Path(repository.canonical_root), "rev-parse", "HEAD")
    _git(Path(repository.canonical_root), "switch", "--detach")
    _git(Path(repository.canonical_root), "worktree", "unlock", released.path)
    _git(original_path, "switch", repository.default_branch)
    _git(
        Path(repository.canonical_root),
        "worktree",
        "lock",
        "--reason",
        "out-of-band default branch drift",
        released.path,
    )

    with pytest.raises(Conflict, match="identity changed"):
        service.move_worktree(
            released.id,
            GitWorktreeMoveRequest(
                destination_label="must-not-move-main",
                expected_version=released.version,
                idempotency_key="move-default-branch-drift",
            ),
            actor=_operator(),
        )
    with pytest.raises(Conflict, match="identity or exact HEAD"):
        service.remove_worktree(
            released.id,
            GitWorktreeRemoveRequest(
                reason="must not remove default branch checkout",
                expected_commit=released.current_commit,
                expected_version=released.version,
                idempotency_key="remove-default-branch-drift",
            ),
            actor=_operator(),
        )

    assert original_path.exists()
    assert (
        _git(
            Path(repository.canonical_root),
            "rev-parse",
            f"refs/heads/{repository.default_branch}",
        )
        == protected_commit
    )


def test_cleanup_refuses_forged_terminal_default_branch_record(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    commit = _git(Path(repository.canonical_root), "rev-parse", "HEAD")
    record = service.records.create_worktree(
        worktree_id="worktree_default_branch_guard",
        repository_id=repository.id,
        workspace_id=repository.workspace_id,
        run_id=None,
        agent_instance_id=None,
        task_id=None,
        path=str(service.worktree_root / "terminal-default-guard"),
        branch=repository.default_branch,
        base_commit=commit,
        current_commit=commit,
        state=GitWorktreeState.REMOVED,
        writable=False,
        lease_expires_at=None,
        lock_reason="forged terminal record",
        sandbox_ref=None,
        cleanup_state=GitCleanupState.RETAINED,
    )

    with pytest.raises(PolicyDenied, match="protected default branch"):
        service.cleanup_worktree_branch(
            record.id,
            GitBranchCleanupRequest(
                disposition="delete_if_merged",
                reason="must not delete main",
                expected_commit=commit,
                expected_version=record.version,
                idempotency_key="cleanup-forged-default-record",
            ),
            actor=_operator(),
        )

    assert (
        _git(
            Path(repository.canonical_root),
            "rev-parse",
            f"refs/heads/{repository.default_branch}",
        )
        == commit
    )


def test_remove_crash_is_recovery_required_and_never_replays_deletion(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "remove-crash")
    released = _release(service, worktree, "remove-crash")
    request = GitWorktreeRemoveRequest(
        reason="simulate persistence failure after exact removal",
        expected_commit=released.current_commit,
        expected_version=released.version,
        idempotency_key="remove-crash-no-replay",
    )
    update_worktree = service.records.update_worktree

    def fail_terminal_update(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("state") is GitWorktreeState.REMOVED:
            raise RuntimeError("simulated terminal persistence failure")
        return update_worktree(*args, **kwargs)

    monkeypatch.setattr(service.records, "update_worktree", fail_terminal_update)
    with pytest.raises(RuntimeError, match="terminal persistence failure"):
        service.remove_worktree(released.id, request, actor=_operator())
    monkeypatch.setattr(service.records, "update_worktree", update_worktree)

    assert not Path(released.path).exists()
    operation = service.records.list_recoverable_operations(repository.id)[0]
    assert operation.operation == "remove_worktree"
    assert operation.state is GitOperationState.RECOVERY_REQUIRED
    with pytest.raises(Conflict, match="requires recovery"):
        service.remove_worktree(released.id, request, actor=_operator())

    recovery = service.recover(repository.id, actor=_operator())
    assert released.id in recovery.missing_worktree_ids
    assert operation.id in recovery.recovered_operation_ids
    assert service.get_worktree(released.id).state is GitWorktreeState.MISSING


def test_branch_delete_crash_never_replays_compare_delete(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    worktree = _allocate(service, repository, "branch-delete-crash")
    committed = _commit(
        service,
        worktree,
        suffix="branch-delete-crash",
        evidence_refs=[],
    )
    _promote(service, repository, committed.commit, "branch-delete-crash")
    released = _release(service, committed.worktree, "branch-delete-crash")
    removed = service.remove_worktree(
        released.id,
        GitWorktreeRemoveRequest(
            reason="prepare branch-delete crash",
            expected_commit=committed.commit,
            expected_version=released.version,
            idempotency_key="remove-before-branch-delete-crash",
        ),
        actor=_operator(),
    )
    request = GitBranchCleanupRequest(
        disposition="delete_if_merged",
        reason="simulate persistence failure after compare-delete",
        expected_commit=committed.commit,
        expected_version=removed.version,
        idempotency_key="branch-delete-crash-no-replay",
    )
    update_worktree = service.records.update_worktree

    def fail_cleaned_update(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("cleanup_state") is GitCleanupState.CLEANED:
            raise RuntimeError("simulated cleanup persistence failure")
        return update_worktree(*args, **kwargs)

    monkeypatch.setattr(service.records, "update_worktree", fail_cleaned_update)
    with pytest.raises(RuntimeError, match="cleanup persistence failure"):
        service.cleanup_worktree_branch(removed.id, request, actor=_operator())
    monkeypatch.setattr(service.records, "update_worktree", update_worktree)

    assert (
        subprocess.run(
            [
                "git",
                "-C",
                repository.canonical_root,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{removed.branch}",
            ],
            check=False,
        ).returncode
        == 1
    )
    operation = service.records.list_recoverable_operations(repository.id)[0]
    assert operation.operation == "cleanup_worktree_branch"
    assert operation.state is GitOperationState.RECOVERY_REQUIRED
    with pytest.raises(Conflict, match="requires recovery"):
        service.cleanup_worktree_branch(removed.id, request, actor=_operator())
    recovery = service.recover(repository.id, actor=_operator())
    assert operation.id in recovery.recovered_operation_ids
    assert service.get_worktree(removed.id).cleanup_state is GitCleanupState.RETAINED


def _operator_commit(root: Path, name: str) -> str:
    """Commit directly in the canonical root, exactly as a human operator would."""
    (root / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    _git(root, "add", "-A", "--")
    _git(
        root,
        "-c",
        "user.name=Operator",
        "-c",
        "user.email=operator@localhost",
        "commit",
        "--no-verify",
        "--no-gpg-sign",
        "-m",
        f"Operator {name}",
    )
    return _git(root, "rev-parse", "HEAD")


def test_allocated_worktree_starts_from_live_head_not_the_registration_snapshot(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    """An operator commit made after registration must be visible to agents.

    ``git_repositories.head_commit`` is a snapshot written at registration and
    refreshed only by ``configure_remote`` and ``promote_integration``; it exists
    as the tamper guard promotion compares the protected branch against, not as a
    live pointer. Resolving a worktree base through it pinned every agent to the
    registration commit — for a harness-created repository, the init commit — so
    operator-committed files were invisible to every agent in the run.
    """
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    root = Path(repository.canonical_root)
    registration_head = repository.head_commit
    assert registration_head is not None

    operator_head = _operator_commit(root, "operator")
    assert operator_head != registration_head

    worktree = _allocate(service, repository, "operator-visible")

    assert worktree.base_commit == operator_head
    assert Path(worktree.path, "operator.txt").read_text(encoding="utf-8") == "operator\n"
    # The stale snapshot is deliberately left alone: refreshing it would disable
    # the promotion tamper guard.
    assert service.records.get_repository(repository.id).head_commit == registration_head


def test_explicit_base_commit_still_pins_an_older_commit(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    """A requested base still wins over live HEAD, and the base stays pinned."""
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    root = Path(repository.canonical_root)
    registration_head = repository.head_commit
    assert registration_head is not None
    _operator_commit(root, "later")

    worktree = _allocate(service, repository, "pinned-base", base_commit=registration_head)

    assert worktree.base_commit == registration_head
    assert not Path(worktree.path, "later.txt").exists()
    # A second operator commit does not move an already-allocated worktree.
    _operator_commit(root, "even-later")
    assert service.get_worktree(worktree.id).base_commit == registration_head


def test_integration_base_starts_from_live_head_not_the_registration_snapshot(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    """``create_integration`` carried the identical stale-snapshot defect."""
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    root = Path(repository.canonical_root)
    registration_head = repository.head_commit
    assert registration_head is not None

    operator_head = _operator_commit(root, "operator-integration")
    worktree = _allocate(service, repository, "integration-base")
    committed = _commit(service, worktree, suffix="agent", evidence_refs=["artifact_evidence"])

    integration = service.create_integration(
        repository.id,
        GitIntegrationCreateRequest(
            source_refs=[committed.commit],
            idempotency_key="integration-live-head",
        ),
        actor=_operator(),
    )

    assert integration.base_commit == operator_head
    assert service.records.get_repository(repository.id).head_commit == registration_head


def test_recovery_mutation_skips_archived_workspace(
    lifecycle: tuple[GitWorkspaceService, Any, RecordingEvents], tmp_path: Path
) -> None:
    service, store, _events = lifecycle
    repository = _register(service, store, tmp_path / "workspace")
    store.update_workspace(repository.workspace_id, state=WorkspaceState.ARCHIVED)

    with pytest.raises(PolicyDenied, match="archived"):
        service.recover(repository.id, actor=_operator())
    assert service.recover_all(actor=_operator()) == []
