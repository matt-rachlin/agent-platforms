"""Typed contracts for the Git-native workspace authority.

The models intentionally live outside the shared domain module so the Git workspace
milestone can compose with the independently-owned persistence migration.  Database
rows remain authoritative; these are strict command and projection contracts only.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from punty.domain import StrictModel

_SAFE_REF_BRANCH = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._/-]{0,253}[A-Za-z0-9])?")


def _validate_full_branch_ref(value: str, *, label: str) -> str:
    prefix = "refs/heads/"
    if not value.startswith(prefix):
        raise ValueError(f"{label} must be a full branch ref")
    branch = value.removeprefix(prefix)
    components = branch.split("/")
    if (
        not _SAFE_REF_BRANCH.fullmatch(branch)
        or branch == "@"
        or branch.startswith(("-", ".", "/"))
        or branch.endswith(("/", ".", ".lock"))
        or any(token in branch for token in ("..", "//", "@{"))
        or any(component.startswith(".") or component.endswith(".lock") for component in components)
    ):
        raise ValueError(f"{label} is outside the managed reference policy")
    return branch


def _validate_remote_name(value: str) -> str:
    if ".." in value or value.endswith(".lock"):
        raise ValueError("remote_name cannot form an unsafe remote-tracking ref")
    return value


class GitTrustState(StrEnum):
    UNTRUSTED = "untrusted"
    TRUSTED = "trusted"


class GitRepositoryStatus(StrEnum):
    INITIALIZING = "initializing"
    ACTIVE = "active"
    BLOCKED = "blocked"
    RECOVERY_REQUIRED = "recovery_required"


class GitRemoteVisibility(StrEnum):
    LOCAL = "local"
    PRIVATE = "private"
    PUBLIC = "public"
    UNKNOWN = "unknown"


class GitWorktreeState(StrEnum):
    ALLOCATING = "allocating"
    ACTIVE = "active"
    LOCKED = "locked"
    RELEASED = "released"
    RETAINED = "retained"
    MISSING = "missing"
    BLOCKED = "blocked"
    REMOVED = "removed"


class GitCleanupState(StrEnum):
    NONE = "none"
    ELIGIBLE = "eligible"
    RETAINED = "retained"
    UNMERGED = "unmerged"
    REPAIR_REQUIRED = "repair_required"
    CLEANED = "cleaned"


class GitIntegrationState(StrEnum):
    PREPARING = "preparing"
    INTEGRATING = "integrating"
    CONFLICTED = "conflicted"
    READY = "ready"
    VERIFIED = "verified"
    PROMOTED = "promoted"
    ABORTED = "aborted"
    BLOCKED = "blocked"


class GitOperationState(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RECOVERY_REQUIRED = "recovery_required"


class GitActorRole(StrEnum):
    OPERATOR = "operator"
    INTEGRATION_OWNER = "integration_owner"
    AGENT = "agent"
    REVIEWER = "reviewer"
    SYSTEM = "system"


class GitActor(StrictModel):
    role: GitActorRole
    actor_id: str = Field(min_length=1, max_length=200)
    run_id: str | None = Field(default=None, max_length=200)
    task_id: str | None = Field(default=None, max_length=200)
    agent_instance_id: str | None = Field(default=None, max_length=200)

    @field_validator("actor_id", "run_id", "task_id", "agent_instance_id")
    @classmethod
    def reject_control_characters(cls, value: str | None) -> str | None:
        if value is not None and any(character in value for character in ("\x00", "\r", "\n")):
            raise ValueError("Git actor correlation IDs may not contain control characters")
        return value


class GitRepositoryView(StrictModel):
    id: str
    workspace_id: str
    canonical_root: str
    common_git_dir: str
    default_branch: str
    head_commit: str | None
    remote_name: str | None
    remote_url: str | None
    remote_visibility: GitRemoteVisibility
    trust_state: GitTrustState
    status: GitRepositoryStatus
    provenance: dict[str, Any] = Field(default_factory=dict)
    version: int
    created_at: str
    updated_at: str


class GitWorktreeView(StrictModel):
    id: str
    repository_id: str
    workspace_id: str
    run_id: str | None
    agent_instance_id: str | None
    task_id: str | None
    path: str
    branch: str
    base_commit: str
    current_commit: str
    state: GitWorktreeState
    writable: bool
    lease_expires_at: str | None
    lock_reason: str | None
    sandbox_ref: str | None
    cleanup_state: GitCleanupState
    version: int
    created_at: str
    updated_at: str


class GitIntegrationView(StrictModel):
    id: str
    repository_id: str
    workspace_id: str
    run_id: str | None
    base_commit: str
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    merge_order: list[str] = Field(default_factory=list)
    state: GitIntegrationState
    conflict_refs: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    integrated_commit: str | None
    gate_result: dict[str, Any] = Field(default_factory=dict)
    promotion_target: str | None
    promotion_commit: str | None
    version: int
    created_at: str
    updated_at: str


class GitOperationView(StrictModel):
    id: str
    repository_id: str
    worktree_id: str | None
    integration_id: str | None
    operation: str
    state: GitOperationState
    idempotency_key: str
    request: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None
    created_at: str
    updated_at: str


class GitRepositoryCreateRequest(StrictModel):
    mode: Literal["auto", "initialize", "import"] = "auto"
    default_branch: str = Field(default="main", min_length=1, max_length=255)
    trust_confirmed: bool = False
    confirm_non_empty: bool = False
    create_initial_commit: bool = True
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitRemoteView(StrictModel):
    name: str
    fetch_url: str
    push_url: str
    visibility: GitRemoteVisibility


class GitRemoteConfigureRequest(StrictModel):
    name: str = Field(default="origin", min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=2048)
    visibility: Literal[GitRemoteVisibility.PRIVATE, GitRemoteVisibility.PUBLIC]
    confirmed: bool = False
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitHostedRemoteCreateRequest(StrictModel):
    provider: str = Field(min_length=1, max_length=100)
    repository_name: str = Field(min_length=1, max_length=200)
    remote_name: str = Field(default="origin", min_length=1, max_length=100)
    visibility: Literal[GitRemoteVisibility.PRIVATE] = GitRemoteVisibility.PRIVATE
    confirmed: bool = False
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitRemoteFetchRequest(StrictModel):
    """Fetch one exact branch tip into its managed remote-tracking ref."""

    remote_name: str = Field(
        default="origin",
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$",
    )
    remote_ref: str = Field(min_length=12, max_length=255)
    tracking_ref: str = Field(min_length=15, max_length=512)
    expected_commit: str = Field(
        min_length=40,
        max_length=64,
        pattern=r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$",
    )
    confirmed: bool = False
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)

    @field_validator("remote_name")
    @classmethod
    def remote_name_forms_safe_ref_component(cls, value: str) -> str:
        return _validate_remote_name(value)

    @model_validator(mode="after")
    def validate_exact_tracking_ref(self) -> GitRemoteFetchRequest:
        branch = _validate_full_branch_ref(self.remote_ref, label="fetch remote_ref")
        if self.tracking_ref != f"refs/remotes/{self.remote_name}/{branch}":
            raise ValueError("fetch tracking_ref must exactly match the remote branch")
        return self


class GitRemoteFetchResult(StrictModel):
    repository_id: str
    operation_id: str
    remote_name: str
    refspec: str
    fetched_commit: str
    visibility: GitRemoteVisibility


class GitRemotePushRequest(StrictModel):
    """Push one exact promoted commit to one full remote branch ref."""

    remote_name: str = Field(
        default="origin",
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$",
    )
    source_commit: str = Field(
        min_length=40,
        max_length=64,
        pattern=r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$",
    )
    target_ref: str = Field(min_length=12, max_length=255)
    confirmed: bool = False
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)

    @field_validator("remote_name")
    @classmethod
    def remote_name_forms_safe_ref_component(cls, value: str) -> str:
        return _validate_remote_name(value)

    @field_validator("target_ref")
    @classmethod
    def target_is_full_branch_ref(cls, value: str) -> str:
        _validate_full_branch_ref(value, label="push target_ref")
        return value


class GitRemotePushResult(StrictModel):
    repository_id: str
    operation_id: str
    remote_name: str
    refspec: str
    pushed_commit: str
    visibility: GitRemoteVisibility


class GitWorktreeAllocateRequest(StrictModel):
    run_id: str | None = Field(default=None, max_length=200)
    agent_instance_id: str | None = Field(default=None, max_length=200)
    task_id: str | None = Field(default=None, max_length=200)
    base_commit: str | None = Field(default=None, min_length=7, max_length=64)
    branch: str | None = Field(default=None, min_length=1, max_length=255)
    purpose: Literal["agent", "reviewer", "integration"] = "agent"
    writable: bool = True
    ttl_seconds: int = Field(default=86_400, ge=60, le=2_592_000)
    sandbox_ref: str | None = Field(default=None, max_length=500)
    idempotency_key: str = Field(min_length=8, max_length=200)

    @field_validator("run_id", "agent_instance_id", "task_id", "sandbox_ref")
    @classmethod
    def reject_assignment_control_characters(cls, value: str | None) -> str | None:
        if value is not None and any(character in value for character in ("\x00", "\r", "\n")):
            raise ValueError("Git assignment values may not contain control characters")
        return value

    @model_validator(mode="after")
    def validate_assignment(self) -> GitWorktreeAllocateRequest:
        if self.purpose == "agent" and not all((self.run_id, self.agent_instance_id)):
            raise ValueError("agent worktrees require run and agent-instance IDs")
        if self.purpose == "reviewer" and self.writable:
            raise ValueError("reviewer worktrees are read-only")
        return self


class GitWorktreeLockRequest(StrictModel):
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitWorktreeReleaseRequest(StrictModel):
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitWorktreeUnlockRequest(StrictModel):
    reason: str = Field(min_length=1, max_length=500)
    ttl_seconds: int = Field(default=86_400, ge=60, le=2_592_000)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitWorktreeMoveRequest(StrictModel):
    destination_label: str = Field(
        min_length=1,
        max_length=80,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,78}[A-Za-z0-9])?$",
    )
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitWorktreeRemoveRequest(StrictModel):
    reason: str = Field(min_length=1, max_length=500)
    expected_commit: str = Field(
        min_length=40,
        max_length=64,
        pattern=r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$",
    )
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitWorktreeRepairRequest(StrictModel):
    candidate_path: str | None = Field(default=None, min_length=1, max_length=4096)
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)

    @field_validator("candidate_path")
    @classmethod
    def candidate_has_no_control_characters(cls, value: str | None) -> str | None:
        if value is not None and any(character in value for character in ("\x00", "\r", "\n")):
            raise ValueError("repair candidate path may not contain control characters")
        return value


class GitWorktreePruneRequest(StrictModel):
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitWorktreePruneResult(StrictModel):
    repository_id: str
    operation_id: str
    pruned_worktree_ids: list[str] = Field(default_factory=list)
    retained_paths: list[str] = Field(default_factory=list)


class GitBranchCleanupRequest(StrictModel):
    disposition: Literal["retain", "delete_if_merged"] = "retain"
    reason: str = Field(min_length=1, max_length=500)
    expected_commit: str = Field(
        min_length=40,
        max_length=64,
        pattern=r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$",
    )
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitBranchCleanupResult(StrictModel):
    worktree: GitWorktreeView
    disposition: Literal["retained", "deleted"]
    branch: str
    commit: str


class GitCommitRequest(StrictModel):
    subject: str = Field(min_length=1, max_length=200)
    body: str | None = Field(default=None, max_length=20_000)
    paths: list[str] = Field(default_factory=list, max_length=1000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    expected_parent: str | None = Field(default=None, min_length=7, max_length=64)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)

    @field_validator("subject")
    @classmethod
    def subject_is_one_line(cls, value: str) -> str:
        if any(character in value for character in ("\x00", "\r", "\n")):
            raise ValueError("commit subject must be one line")
        return value

    @field_validator("body")
    @classmethod
    def body_has_no_nul(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("commit body may not contain NUL")
        return value

    @field_validator("evidence_refs")
    @classmethod
    def evidence_has_no_control_characters(cls, values: list[str]) -> list[str]:
        for value in values:
            if (
                not value
                or len(value) > 1000
                or any(character in value for character in ("\x00", "\r", "\n"))
            ):
                raise ValueError("evidence references must be bounded single-line values")
        return values


class GitCommitResult(StrictModel):
    worktree: GitWorktreeView
    parent_commit: str
    commit: str
    trailers: dict[str, str]


class GitIntegrationCreateRequest(StrictModel):
    run_id: str | None = Field(default=None, max_length=200)
    base_commit: str | None = Field(default=None, min_length=7, max_length=64)
    source_refs: list[str] = Field(min_length=1, max_length=64)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitIntegrationContinueRequest(StrictModel):
    message: str = Field(default="Resolve integration conflict", min_length=1, max_length=200)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)

    @field_validator("message")
    @classmethod
    def message_is_one_line(cls, value: str) -> str:
        if any(character in value for character in ("\x00", "\r", "\n")):
            raise ValueError("integration commit message must be one line")
        return value


class GitIntegrationAbortRequest(StrictModel):
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitIntegrationVerifyRequest(StrictModel):
    expected_commit: str = Field(min_length=7, max_length=64)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitIntegrationPromoteRequest(StrictModel):
    expected_commit: str = Field(min_length=7, max_length=64)
    target_branch: str | None = Field(default=None, min_length=1, max_length=255)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=200)


class GitVerificationResult(StrictModel):
    commit: str
    passed: bool
    evidence_refs: list[str] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)


class GitRecoveryView(StrictModel):
    repository_id: str
    repaired_worktree_ids: list[str] = Field(default_factory=list)
    retained_worktree_ids: list[str] = Field(default_factory=list)
    missing_worktree_ids: list[str] = Field(default_factory=list)
    orphan_paths: list[str] = Field(default_factory=list)
    recovered_operation_ids: list[str] = Field(default_factory=list)
