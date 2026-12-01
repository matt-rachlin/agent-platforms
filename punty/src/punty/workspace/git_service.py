"""First-class Git workspace authority.

All Git mutations use fixed argument arrays through :mod:`punty.workspace.git`.
The service maps persisted repository/worktree/integration IDs to canonical host paths,
enforces actor and main-worktree ownership, and records recoverable operation intents.
Release, conflict, and abort retain work. Explicit cleanup may remove only a released,
clean, merged, evidence-free linked worktree; branch deletion is a separate exact-ref
operation and retention remains the default.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar
from urllib.parse import urlsplit, urlunsplit

from punty.domain import WorkspaceState, WorkspaceTrustState
from punty.errors import Conflict, NotFound, PolicyDenied
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.ids import new_id
from punty.store.base import SqlStore
from punty.workspace.authority import (
    require_active_trusted_workspace,
    require_trusted_workspace,
)
from punty.workspace.git import (
    GIT_WRITE_TIMEOUT_SECONDS,
    MAX_GIT_STDERR_BYTES,
    GitReadError,
    GitRepositoryLayout,
    WorkspaceGitStatusView,
    discover_git_repository,
    initialize_hardened_git,
    read_status,
    run_hardened_git,
)
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitBranchCleanupRequest,
    GitBranchCleanupResult,
    GitCleanupState,
    GitCommitRequest,
    GitCommitResult,
    GitHostedRemoteCreateRequest,
    GitIntegrationAbortRequest,
    GitIntegrationContinueRequest,
    GitIntegrationCreateRequest,
    GitIntegrationPromoteRequest,
    GitIntegrationState,
    GitIntegrationVerifyRequest,
    GitIntegrationView,
    GitOperationState,
    GitRecoveryView,
    GitRemoteConfigureRequest,
    GitRemoteFetchRequest,
    GitRemoteFetchResult,
    GitRemotePushRequest,
    GitRemotePushResult,
    GitRemoteView,
    GitRemoteVisibility,
    GitRepositoryCreateRequest,
    GitRepositoryStatus,
    GitRepositoryView,
    GitTrustState,
    GitWorktreeAllocateRequest,
    GitWorktreeLockRequest,
    GitWorktreeMoveRequest,
    GitWorktreePruneRequest,
    GitWorktreePruneResult,
    GitWorktreeReleaseRequest,
    GitWorktreeRemoveRequest,
    GitWorktreeRepairRequest,
    GitWorktreeState,
    GitWorktreeUnlockRequest,
    GitWorktreeView,
)
from punty.workspace.git_provider import (
    DisabledExactCommitVerifier,
    DisabledHostGitCredentialBroker,
    DisabledPrivateRemoteProvider,
    ExactCommitVerifier,
    GitCredentialFetchResult,
    GitCredentialPushResult,
    HostGitCredentialBroker,
    PrivateRemoteProvider,
)
from punty.workspace.git_repository import GitWorkspaceRepository
from punty.workspace.manager import WorkspaceManager

_HEX_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}")
_SAFE_BRANCH = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._/-]{0,253}[A-Za-z0-9])?")
_SAFE_REMOTE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
_MAX_COMMAND_STDOUT = 2_000_000
_MAX_WORKTREE_ADMIN_ENTRIES = 10_000
_MAX_WORKTREE_MARKER_BYTES = 4096
_WORKTREE_MARKER_NAME = "punty-worktree.json"
RemoteResultT = TypeVar("RemoteResultT", GitRemoteFetchResult, GitRemotePushResult)


class GitEventSink(Protocol):
    def append_sync(self, request: EventAppend) -> Any: ...


def _safe_error(result: Any, root: Path) -> GitReadError:
    detail = (result.stderr or result.stdout or "Git operation failed").replace(
        str(root), "<worktree>"
    )
    detail = " ".join(detail.replace("\x00", " ").split())[:1000]
    return GitReadError(detail or "Git operation failed")


def _validate_branch(branch: str) -> str:
    components = branch.split("/")
    if not _SAFE_BRANCH.fullmatch(branch):
        raise PolicyDenied("branch name is outside the managed branch policy")
    if (
        branch == "@"
        or branch.startswith(("-", ".", "/"))
        or branch.endswith(("/", ".", ".lock"))
        or any(token in branch for token in ("..", "//", "@{"))
        or any(component.startswith(".") or component.endswith(".lock") for component in components)
    ):
        raise PolicyDenied("branch name is outside the managed branch policy")
    return branch


def _validate_commit(value: str) -> str:
    if not _HEX_COMMIT.fullmatch(value):
        raise PolicyDenied("commit must be an unambiguous hexadecimal object ID")
    return value.lower()


def _validate_exact_commit(value: str) -> str:
    commit = _validate_commit(value)
    if len(commit) not in {40, 64}:
        raise PolicyDenied("network Git operations require a full object ID")
    return commit


def _validate_remote_name(value: str) -> str:
    if not _SAFE_REMOTE.fullmatch(value) or ".." in value or value.endswith(".lock"):
        raise PolicyDenied("remote name is outside the managed remote policy")
    return value


def _branch_from_ref(reference: str, *, prefix: str, label: str) -> str:
    if not reference.startswith(prefix):
        raise PolicyDenied(f"{label} must be a full {prefix.removesuffix('/')} ref")
    branch = reference.removeprefix(prefix)
    if reference != f"{prefix}{_validate_branch(branch)}":
        raise PolicyDenied(f"{label} is outside the managed reference policy")
    return branch


def _short(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    suffix = value.rsplit("_", 1)[-1].lower()
    return re.sub(r"[^a-z0-9]", "", suffix)[:10] or fallback


def _redact_remote_url(url: str) -> str:
    """Return useful remote metadata without reflecting embedded credentials."""

    if "://" in url:
        parts = urlsplit(url)
        hostname = parts.hostname or "redacted.invalid"
        port = f":{parts.port}" if parts.port else ""
        username = "git@" if parts.scheme == "ssh" and parts.username == "git" else ""
        return urlunsplit((parts.scheme, f"{username}{hostname}{port}", parts.path, "", ""))
    if "@" in url and ":" in url.rsplit("@", 1)[-1]:
        return url.rsplit("@", 1)[-1]
    return url.split("?", 1)[0].split("#", 1)[0]


def _validate_remote_url(url: str) -> str:
    if "\x00" in url or any(character in url for character in ("\r", "\n", "\t")):
        raise PolicyDenied("remote URL contains invalid control characters")
    parts = urlsplit(url)
    if parts.scheme not in {"https", "ssh"} or not parts.hostname:
        raise PolicyDenied("managed remotes require an explicit HTTPS or SSH URL")
    if parts.password or parts.query or parts.fragment:
        raise PolicyDenied("remote URL may not embed credentials, query values, or fragments")
    if parts.username and not (parts.scheme == "ssh" and parts.username == "git"):
        raise PolicyDenied("remote credentials and account names belong to the host provider")
    if not parts.path or parts.path == "/":
        raise PolicyDenied("remote URL must identify a repository path")
    return url


def _remote_endpoint_identity(url: str) -> str:
    """Return the credential-free endpoint identity governed by the repository row."""

    return _redact_remote_url(_validate_remote_url(url))


def _instant_after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class GitWorkspaceService:
    """Governed repository, worktree, commit, integration, and promotion service."""

    _locks_guard = threading.Lock()
    _repository_locks: dict[str, threading.RLock] = {}

    def __init__(
        self,
        *,
        store: SqlStore,
        workspace_manager: WorkspaceManager,
        worktree_root: Path,
        event_sink: GitEventSink | None = None,
        remote_provider: PrivateRemoteProvider | None = None,
        credential_broker: HostGitCredentialBroker | None = None,
        verifier: ExactCommitVerifier | None = None,
    ) -> None:
        self.store = store
        self.records = GitWorkspaceRepository(store)
        self.workspace_manager = workspace_manager
        self.event_sink = event_sink
        self.remote_provider = remote_provider or DisabledPrivateRemoteProvider()
        self.credential_broker = credential_broker or DisabledHostGitCredentialBroker()
        self.verifier = verifier or DisabledExactCommitVerifier()
        root = worktree_root.expanduser()
        root.mkdir(parents=True, exist_ok=True)
        metadata = root.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise PolicyDenied("managed Git worktree root must be a real directory")
        self.worktree_root = root.resolve(strict=True)

    @classmethod
    def _lock_for(cls, repository: GitRepositoryView) -> threading.RLock:
        key = str(Path(repository.common_git_dir).resolve())
        with cls._locks_guard:
            return cls._repository_locks.setdefault(key, threading.RLock())

    def _emit(
        self,
        event_kind: str,
        *,
        repository: GitRepositoryView,
        actor: GitActor,
        aggregate_type: str,
        aggregate_id: str,
        payload: dict[str, Any],
        run_id: str | None = None,
        task_id: str | None = None,
        agent_instance_id: str | None = None,
    ) -> None:
        if self.event_sink is None:
            return
        actor_type: Literal["operator", "agent", "system", "tool", "provider", "worker"]
        if actor.role is GitActorRole.AGENT:
            actor_type = "agent"
        elif actor.role is GitActorRole.SYSTEM:
            actor_type = "system"
        else:
            actor_type = "operator"
        self.event_sink.append_sync(
            EventAppend(
                event_kind=event_kind,
                workspace_id=repository.workspace_id,
                run_id=run_id or actor.run_id,
                task_id=task_id or actor.task_id,
                agent_instance_id=agent_instance_id or actor.agent_instance_id,
                aggregate=AggregateRef(type=aggregate_type, id=aggregate_id),
                actor=Actor(type=actor_type, id=actor.actor_id),
                correlation_id=new_id("corr"),
                payload={
                    "repository_id": repository.id,
                    **payload,
                },
                metadata={
                    "authority": "git_workspace_service",
                    "actor_role": actor.role.value,
                    "credential_exposure": "none",
                },
            )
        )

    @staticmethod
    def _require_role(actor: GitActor, *roles: GitActorRole) -> None:
        if actor.role not in roles:
            raise PolicyDenied(
                f"Git operation requires one of: {', '.join(role.value for role in roles)}"
            )

    @staticmethod
    def _require_expected(actual: int, expected: int | None, label: str) -> int:
        if expected is not None and expected != actual:
            raise Conflict(f"{label} version changed from {expected} to {actual}")
        return actual

    def _require_active_repository(self, repository_id: str) -> GitRepositoryView:
        repository = self.records.get_repository(repository_id)
        require_active_trusted_workspace(
            self.store,
            repository.workspace_id,
            operation="Git workspace operation",
        )
        if repository.trust_state is not GitTrustState.TRUSTED:
            raise PolicyDenied("Git repository is unavailable before workspace trust")
        if repository.status is not GitRepositoryStatus.ACTIVE:
            raise Conflict(f"Git repository is {repository.status.value}")
        self.workspace_manager.authorize_workspace_root(Path(repository.canonical_root))
        return repository

    def _require_trusted_repository(self, repository_id: str) -> GitRepositoryView:
        repository = self.records.get_repository(repository_id)
        require_trusted_workspace(
            self.store,
            repository.workspace_id,
            operation="Git workspace inspection",
        )
        if repository.trust_state is not GitTrustState.TRUSTED:
            raise PolicyDenied("Git repository is unavailable before workspace trust")
        self.workspace_manager.authorize_workspace_root(Path(repository.canonical_root))
        return repository

    def _layout(
        self, repository: GitRepositoryView, *, root: Path | None = None
    ) -> GitRepositoryLayout:
        candidate = Path(repository.canonical_root) if root is None else root
        layout = discover_git_repository(candidate)
        if layout is None:
            raise Conflict("persisted Git repository metadata is missing")
        if layout.common_git_dir != Path(repository.common_git_dir).resolve():
            raise PolicyDenied("Git common-directory identity changed after registration")
        return layout

    @staticmethod
    def _run(root: Path, argv: Sequence[str], *, read_only: bool) -> Any:
        return run_hardened_git(
            root,
            list(argv),
            read_only=read_only,
            timeout_seconds=GIT_WRITE_TIMEOUT_SECONDS,
            max_stdout_bytes=_MAX_COMMAND_STDOUT,
            max_stderr_bytes=MAX_GIT_STDERR_BYTES,
        )

    @classmethod
    def _run_ok(cls, root: Path, argv: Sequence[str], *, read_only: bool) -> Any:
        result = cls._run(root, argv, read_only=read_only)
        if result.exit_code != 0 or result.stderr_truncated:
            raise _safe_error(result, root)
        return result

    @classmethod
    def _head(cls, root: Path) -> str | None:
        result = cls._run(
            root,
            ["rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"],
            read_only=True,
        )
        if result.exit_code != 0:
            return None
        return _validate_commit(result.stdout.strip())

    @classmethod
    def _resolve_commit(cls, root: Path, reference: str) -> str:
        if (
            not reference
            or len(reference) > 255
            or reference.startswith("-")
            or "\x00" in reference
        ):
            raise PolicyDenied("Git reference is outside the managed reference policy")
        result = cls._run_ok(
            root,
            ["rev-parse", "--verify", "--end-of-options", f"{reference}^{{commit}}"],
            read_only=True,
        )
        return _validate_commit(result.stdout.strip())

    @classmethod
    def _branch(cls, root: Path) -> str | None:
        result = cls._run(root, ["symbolic-ref", "--quiet", "--short", "HEAD"], read_only=True)
        return result.stdout.strip() if result.exit_code == 0 else None

    @classmethod
    def _default_branch(cls, root: Path, layout: GitRepositoryLayout, requested: str) -> str:
        """Select repository policy branch without mistaking a linked feature for main."""

        requested = _validate_branch(requested)
        requested_ref = f"refs/heads/{requested}"
        exists = cls._run(
            root,
            ["show-ref", "--verify", "--quiet", "--", requested_ref],
            read_only=True,
        )
        if exists.exit_code == 0:
            return requested
        if not layout.primary:
            for item in cls._physical_worktrees(root):
                candidate_value = item.get("worktree")
                branch_value = item.get("branch")
                if not isinstance(candidate_value, str) or not isinstance(branch_value, str):
                    continue
                candidate_layout = discover_git_repository(Path(candidate_value))
                if candidate_layout is not None and candidate_layout.primary:
                    prefix = "refs/heads/"
                    if branch_value.startswith(prefix):
                        return _validate_branch(branch_value.removeprefix(prefix))
        return _validate_branch(cls._branch(root) or requested)

    @classmethod
    def _unmerged_paths(cls, root: Path) -> list[str]:
        result = cls._run_ok(
            root,
            ["diff", "--name-only", "--diff-filter=U", "-z", "--no-ext-diff", "--"],
            read_only=True,
        )
        return [item for item in result.stdout.split("\x00") if item]

    @classmethod
    def _is_clean(cls, root: Path) -> bool:
        result = cls._run_ok(
            root,
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=normal",
                "--ignore-submodules=all",
            ],
            read_only=True,
        )
        return not result.stdout

    @classmethod
    def _is_retention_clean(cls, root: Path) -> bool:
        """Treat ignored and submodule-local material as cleanup-relevant data."""

        result = cls._run_ok(
            root,
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
                "--ignore-submodules=none",
            ],
            read_only=True,
        )
        return not result.stdout

    def _safe_worktree_path(self, *segments: str) -> Path:
        safe_segments = [re.sub(r"[^A-Za-z0-9._-]", "-", segment)[:120] for segment in segments]
        if any(not segment or segment in {".", ".."} for segment in safe_segments):
            raise PolicyDenied("managed worktree path contains an invalid identity segment")
        current = self.worktree_root
        for segment in safe_segments[:-1]:
            current = current / segment
            current.mkdir(exist_ok=True)
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                raise PolicyDenied("managed worktree path may not traverse symbolic links")
        candidate = current / safe_segments[-1]
        if candidate.exists() or candidate.is_symlink():
            raise Conflict("managed worktree path already exists")
        if self.worktree_root not in candidate.resolve(strict=False).parents:
            raise PolicyDenied("managed worktree path escapes its configured root")
        return candidate

    def _managed_existing_worktree_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            raise PolicyDenied("managed worktree path must be absolute")
        try:
            resolved = candidate.resolve(strict=True)
            relative = resolved.relative_to(self.worktree_root)
        except (OSError, ValueError) as exc:
            raise PolicyDenied("managed worktree path is outside its configured root") from exc
        current = self.worktree_root
        for segment in relative.parts:
            current = current / segment
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                raise PolicyDenied("managed worktree path may not traverse symbolic links")
        if not stat.S_ISDIR(resolved.lstat().st_mode):
            raise PolicyDenied("managed worktree path must be a real directory")
        return resolved

    @staticmethod
    def _read_bounded_regular(path: Path, *, label: str) -> str:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise PolicyDenied(f"{label} is missing, linked, or unreadable") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_WORKTREE_MARKER_BYTES:
                raise PolicyDenied(f"{label} is not a bounded regular file")
            content = bytearray()
            while len(content) <= _MAX_WORKTREE_MARKER_BYTES:
                chunk = os.read(
                    descriptor,
                    _MAX_WORKTREE_MARKER_BYTES + 1 - len(content),
                )
                if not chunk:
                    break
                content.extend(chunk)
        finally:
            os.close(descriptor)
        if len(content) > _MAX_WORKTREE_MARKER_BYTES:
            raise PolicyDenied(f"{label} exceeds its byte limit")
        try:
            return content.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise PolicyDenied(f"{label} is not valid UTF-8") from exc

    @staticmethod
    def _worktree_marker_payload(
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
    ) -> dict[str, str | int]:
        return {
            "schema_version": 1,
            "repository_id": repository.id,
            "worktree_id": worktree.id,
            "branch": worktree.branch,
            "base_commit": worktree.base_commit,
        }

    def _require_worktree_marker(
        self,
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
        git_dir: Path,
    ) -> None:
        try:
            payload = json.loads(
                self._read_bounded_regular(
                    git_dir / _WORKTREE_MARKER_NAME,
                    label="Git worktree authority marker",
                )
            )
        except json.JSONDecodeError as exc:
            raise PolicyDenied("Git worktree authority marker is malformed") from exc
        if payload != self._worktree_marker_payload(repository, worktree):
            raise PolicyDenied("Git worktree authority marker does not match its record")

    def _write_worktree_marker(
        self,
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
        layout: GitRepositoryLayout,
    ) -> None:
        if layout.primary or layout.common_git_dir != Path(repository.common_git_dir).resolve():
            raise PolicyDenied("only an exact linked worktree may receive an authority marker")
        marker = layout.git_dir / _WORKTREE_MARKER_NAME
        payload = self._worktree_marker_payload(repository, worktree)
        try:
            marker.lstat()
        except FileNotFoundError:
            encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(marker, flags, 0o600)
            except OSError as exc:
                raise PolicyDenied("Git worktree authority marker could not be created") from exc
            try:
                offset = 0
                while offset < len(encoded):
                    written = os.write(descriptor, encoded[offset:])
                    if written <= 0:
                        raise PolicyDenied("Git worktree authority marker write was incomplete")
                    offset += written
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        self._require_worktree_marker(repository, worktree, layout.git_dir)

    def _candidate_linked_git_dir(
        self,
        repository: GitRepositoryView,
        candidate: Path,
    ) -> Path:
        pointer = self._read_bounded_regular(
            candidate / ".git",
            label="Git worktree pointer",
        )
        match = re.fullmatch(r"gitdir:\s*([^\r\n]+)\r?\n?", pointer)
        if match is None:
            raise PolicyDenied("Git worktree pointer is malformed")
        raw_git_dir = Path(match.group(1))
        selected = raw_git_dir if raw_git_dir.is_absolute() else candidate / raw_git_dir
        try:
            git_dir = selected.resolve(strict=True)
            metadata = git_dir.lstat()
            admin_root = (Path(repository.common_git_dir) / "worktrees").resolve(strict=True)
        except OSError as exc:
            raise PolicyDenied("Git linked-worktree administration is missing") from exc
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISDIR(metadata.st_mode)
            or git_dir.parent != admin_root
        ):
            raise PolicyDenied("Git linked-worktree administration is outside its repository")
        return git_dir

    def _admin_git_dir_for_stale_path(
        self,
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
        raw_path: str,
    ) -> Path | None:
        """Return one marker-bound admin directory for an exact stale raw path."""

        admin_root = Path(repository.common_git_dir) / "worktrees"
        try:
            root_metadata = admin_root.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
            return None
        expected_pointer = os.path.abspath(os.path.join(raw_path, ".git"))
        matches: list[Path] = []
        try:
            iterator = os.scandir(admin_root)
        except OSError:
            return None
        with iterator:
            for index, entry in enumerate(iterator, start=1):
                if index > _MAX_WORKTREE_ADMIN_ENTRIES:
                    return None
                try:
                    metadata = entry.stat(follow_symlinks=False)
                except OSError:
                    return None
                if not stat.S_ISDIR(metadata.st_mode) or entry.is_symlink():
                    continue
                git_dir = Path(entry.path)
                try:
                    backlink_value = self._read_bounded_regular(
                        git_dir / "gitdir",
                        label="Git worktree backlink",
                    ).strip()
                except PolicyDenied:
                    continue
                if not backlink_value or "\x00" in backlink_value:
                    continue
                backlink = Path(backlink_value)
                if not backlink.is_absolute():
                    backlink = git_dir / backlink
                if os.path.abspath(os.path.normpath(str(backlink))) != expected_pointer:
                    continue
                try:
                    self._require_worktree_marker(repository, worktree, git_dir)
                except PolicyDenied:
                    continue
                matches.append(git_dir)
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _lease_is_active(worktree: GitWorktreeView) -> bool:
        if worktree.lease_expires_at is None:
            return False
        try:
            expires_at = datetime.fromisoformat(worktree.lease_expires_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise Conflict("worktree lease is malformed and requires repair") from exc
        if expires_at.tzinfo is None:
            raise Conflict("worktree lease is malformed and requires repair")
        return expires_at > datetime.now(UTC)

    @classmethod
    def _is_ancestor(cls, root: Path, ancestor: str, descendant_ref: str) -> bool:
        result = cls._run(
            root,
            ["merge-base", "--is-ancestor", ancestor, descendant_ref],
            read_only=True,
        )
        if result.stderr_truncated or result.exit_code not in {0, 1}:
            raise _safe_error(result, root)
        return bool(result.exit_code == 0)

    @classmethod
    def _branch_tip(cls, root: Path, branch: str) -> str | None:
        reference = f"refs/heads/{_validate_branch(branch)}"
        exists = cls._run(
            root,
            ["show-ref", "--verify", "--quiet", "--", reference],
            read_only=True,
        )
        if exists.exit_code == 1:
            return None
        if exists.exit_code != 0 or exists.stderr_truncated:
            raise _safe_error(exists, root)
        return cls._resolve_commit(root, reference)

    @classmethod
    def _worktree_range_has_evidence_trailer(
        cls,
        root: Path,
        *,
        base_commit: str,
        current_commit: str,
    ) -> bool:
        base = _validate_commit(base_commit)
        current = _validate_commit(current_commit)
        if base == current:
            return False
        result = cls._run(
            root,
            ["log", "--format=%B%x00", f"{base}..{current}", "--"],
            read_only=True,
        )
        if result.exit_code != 0 or result.stdout_truncated or result.stderr_truncated:
            raise PolicyDenied("worktree evidence history could not be inspected completely")
        for message in result.stdout.split("\x00"):
            for line in message.splitlines():
                key, separator, value = line.partition(":")
                if (
                    separator
                    and key.strip().casefold() == "punty-evidence"
                    and value.strip().casefold() not in {"", "none"}
                ):
                    return True
        return False

    def _worktree_is_integration_evidence(self, worktree: GitWorktreeView) -> bool:
        for integration in self.records.list_integrations(worktree.repository_id):
            if integration.conflict_refs.get("worktree_id") == worktree.id:
                return True
        return False

    def _worktree_has_durable_promotion(
        self,
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
        commit: str,
    ) -> bool:
        """Prove non-base work reached main through a recorded exact promotion."""

        if commit == worktree.base_commit:
            return True
        root = Path(repository.canonical_root)
        for integration in self.records.list_integrations(repository.id):
            promoted_commit = integration.promotion_commit
            if (
                integration.state is not GitIntegrationState.PROMOTED
                or integration.promotion_target != repository.default_branch
                or promoted_commit is None
                or integration.integrated_commit != promoted_commit
                or not any(
                    isinstance(item, dict) and item.get("commit") == commit
                    for item in integration.source_refs
                )
            ):
                continue
            if self._is_ancestor(root, promoted_commit, f"refs/heads/{repository.default_branch}"):
                return True
        return False

    def _exact_physical_worktree_entry(
        self,
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
        path: Path,
    ) -> dict[str, str | bool]:
        expected_path = str(path)
        expected_ref = f"refs/heads/{worktree.branch}"
        matches = [
            item
            for item in self._physical_worktrees(Path(repository.canonical_root))
            if item.get("worktree") == expected_path
        ]
        if len(matches) != 1:
            raise Conflict("recorded linked worktree is missing or duplicated in Git metadata")
        entry = matches[0]
        if entry.get("branch") != expected_ref or entry.get("HEAD") != worktree.current_commit:
            raise Conflict("physical worktree ref or commit does not match its record")
        return entry

    def _terminal_record_for_prunable_entry(
        self,
        repository: GitRepositoryView,
        records_by_raw_path: dict[str, GitWorktreeView],
        entry: dict[str, str | bool],
    ) -> GitWorktreeView | None:
        raw_path = entry.get("worktree")
        if not isinstance(raw_path, str):
            return None
        record = records_by_raw_path.get(raw_path)
        if (
            record is None
            or record.state is not GitWorktreeState.REMOVED
            or record.branch == repository.default_branch
            or entry.get("HEAD") != record.current_commit
            or entry.get("branch") != f"refs/heads/{record.branch}"
        ):
            return None
        candidate = Path(raw_path)
        if not candidate.is_absolute() or candidate.exists() or candidate.is_symlink():
            return None
        try:
            candidate.relative_to(self.worktree_root)
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return None
        if str(candidate) != str(resolved) or self.worktree_root not in resolved.parents:
            return None
        if (
            self._admin_git_dir_for_stale_path(
                repository,
                record,
                raw_path,
            )
            is None
        ):
            return None
        return record

    @staticmethod
    def _repository_request(request: Any) -> dict[str, Any]:
        return dict(request.model_dump(mode="json", exclude={"idempotency_key"}))

    def _operation_result(self, operation: Any, result_key: str) -> str | None:
        if operation.state is GitOperationState.COMPLETED:
            value = operation.result.get(result_key)
            if isinstance(value, str):
                return value
        if operation.state in {GitOperationState.RUNNING, GitOperationState.RECOVERY_REQUIRED}:
            raise Conflict("an earlier Git command with this idempotency key requires recovery")
        if operation.state is GitOperationState.FAILED:
            raise Conflict(operation.error or "an earlier Git command failed")
        return None

    def register_workspace(
        self,
        workspace_id: str,
        request: GitRepositoryCreateRequest,
        *,
        actor: GitActor,
    ) -> GitRepositoryView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.SYSTEM)
        if not request.trust_confirmed:
            raise PolicyDenied("workspace trust must be explicitly confirmed before Git activation")
        workspace = self.store.get_workspace(workspace_id)
        if workspace.trust_state is not WorkspaceTrustState.TRUSTED:
            raise PolicyDenied("workspace trust must be persisted before Git activation")
        if workspace.state is not WorkspaceState.ACTIVE:
            raise PolicyDenied("archived workspaces are read-only")
        root = self.workspace_manager.authorize_workspace_root(Path(workspace.root_path))
        root.mkdir(parents=True, exist_ok=True)
        existing_record = self.records.get_workspace_repository(workspace_id)
        if existing_record is not None:
            if existing_record.provenance.get("idempotency_key") == request.idempotency_key:
                if existing_record.status is GitRepositoryStatus.ACTIVE:
                    return existing_record
                raise Conflict("repository registration requires recovery before retry")
            raise Conflict("workspace already has an authoritative Git repository")

        layout = discover_git_repository(root)
        if request.mode == "initialize" and layout is not None:
            raise Conflict("workspace already contains a Git repository")
        if request.mode == "import" and layout is None:
            raise Conflict("workspace does not contain a Git repository to import")
        initialized = layout is None
        if initialized and any(root.iterdir()) and not request.confirm_non_empty:
            raise PolicyDenied(
                "initializing a non-empty directory requires explicit contents confirmation"
            )
        repository_id = new_id("repo")
        provenance = {
            "mode": "initializing" if initialized else "importing",
            "linked_worktree": bool(layout is not None and not layout.primary),
            "idempotency_key": request.idempotency_key,
            "remote_count": 0,
            "history_mutated": False,
        }
        repository = self.records.create_repository(
            repository_id=repository_id,
            workspace_id=workspace_id,
            canonical_root=str(root),
            common_git_dir=str(layout.common_git_dir if layout is not None else root / ".git"),
            default_branch=request.default_branch,
            head_commit=self._head(root) if layout is not None else None,
            remote_name=None,
            remote_url=None,
            remote_visibility=GitRemoteVisibility.LOCAL,
            trust_state=GitTrustState.TRUSTED,
            status=GitRepositoryStatus.INITIALIZING,
            provenance=provenance,
        )
        operation, _created = self.records.begin_operation(
            repository_id=repository.id,
            operation="register_repository",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        side_effect_started = False
        try:
            if initialized:
                side_effect_started = True
                result = initialize_hardened_git(root, initial_branch=request.default_branch)
                if result.exit_code != 0 or result.stderr_truncated:
                    raise _safe_error(result, root)
                layout = discover_git_repository(root)
                if layout is None:  # pragma: no cover - Git reported success without metadata
                    raise Conflict("Git initialization completed without repository metadata")
                if request.create_initial_commit:
                    self._run_ok(root, ["add", "-A", "--"], read_only=False)
                    self._run_ok(
                        root,
                        [
                            "-c",
                            "user.name=Punty",
                            "-c",
                            "user.email=punty@localhost",
                            "commit",
                            "--no-verify",
                            "--no-gpg-sign",
                            "--allow-empty",
                            "--cleanup=verbatim",
                            "-m",
                            "Initialize Punty workspace",
                            "-m",
                            f"Punty-Workspace: {workspace_id}",
                        ],
                        read_only=False,
                    )
            assert layout is not None
            self.workspace_manager.authorize_workspace_root(layout.common_git_dir)
            head = self._head(root)
            default_branch = self._default_branch(root, layout, request.default_branch)
            remotes = self._list_remotes_at(root, GitRemoteVisibility.UNKNOWN)
            first_remote = remotes[0] if remotes else None
            provenance = {
                **provenance,
                "mode": "initialized" if initialized else "imported",
                "linked_worktree": not layout.primary,
                "remote_count": len(remotes),
                "history_mutated": initialized and request.create_initial_commit,
            }
            with self.store.unit_of_work():
                repository = self.records.update_repository(
                    repository.id,
                    expected_version=repository.version,
                    canonical_root=str(layout.worktree_root),
                    common_git_dir=str(layout.common_git_dir),
                    default_branch=default_branch,
                    head_commit=head,
                    remote_name=first_remote.name if first_remote else None,
                    remote_url=first_remote.fetch_url if first_remote else None,
                    remote_visibility=(
                        GitRemoteVisibility.UNKNOWN if first_remote else GitRemoteVisibility.LOCAL
                    ),
                    trust_state=GitTrustState.TRUSTED,
                    status=GitRepositoryStatus.ACTIVE,
                    provenance=provenance,
                )
                self.records.complete_operation(operation.id, {"repository_id": repository.id})
                self._emit(
                    "git.repository_initialized" if initialized else "git.repository_imported",
                    repository=repository,
                    actor=actor,
                    aggregate_type="git_repository",
                    aggregate_id=repository.id,
                    payload={
                        "head_commit": repository.head_commit,
                        "default_branch": repository.default_branch,
                        "linked_worktree": not layout.primary,
                        "remote_visibility": repository.remote_visibility.value,
                    },
                )
            return repository
        except BaseException as exc:
            current = self.records.get_repository(repository.id)
            self.records.update_repository(
                current.id,
                expected_version=current.version,
                canonical_root=current.canonical_root,
                common_git_dir=current.common_git_dir,
                default_branch=current.default_branch,
                head_commit=current.head_commit,
                remote_name=current.remote_name,
                remote_url=current.remote_url,
                remote_visibility=current.remote_visibility,
                trust_state=current.trust_state,
                status=(
                    GitRepositoryStatus.RECOVERY_REQUIRED
                    if side_effect_started
                    else GitRepositoryStatus.BLOCKED
                ),
                provenance={**current.provenance, "failure_stage": "registration"},
            )
            self.records.fail_operation(
                operation.id, str(exc), recovery_required=side_effect_started
            )
            raise

    def get_repository(self, repository_id: str) -> GitRepositoryView:
        repository = self.records.get_repository(repository_id)
        require_trusted_workspace(
            self.store,
            repository.workspace_id,
            operation="Git repository projection",
        )
        return repository

    def get_workspace_repository(self, workspace_id: str) -> GitRepositoryView:
        require_trusted_workspace(
            self.store,
            workspace_id,
            operation="Git repository projection",
        )
        repository = self.records.get_workspace_repository(workspace_id)
        if repository is None:
            raise NotFound("Git repository for workspace", workspace_id)
        return repository

    def recover_all(self, *, actor: GitActor) -> list[GitRecoveryView]:
        """Reconcile every active, trusted repository before runtime allocation."""

        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.SYSTEM)
        recoverable: list[GitRepositoryView] = []
        for repository in self.records.list_repositories():
            workspace = self.store.get_workspace(repository.workspace_id)
            if (
                workspace.state is WorkspaceState.ACTIVE
                and workspace.trust_state is WorkspaceTrustState.TRUSTED
                and repository.trust_state is GitTrustState.TRUSTED
            ):
                recoverable.append(repository)
        return [self.recover(repository.id, actor=actor) for repository in recoverable]

    def status(self, repository_id: str) -> WorkspaceGitStatusView:
        repository = self._require_trusted_repository(repository_id)
        workspace = self.store.get_workspace(repository.workspace_id)
        self._layout(repository)
        return read_status(
            Path(repository.canonical_root),
            workspace_id=repository.workspace_id,
            workspace_state=workspace.state,
        )

    @classmethod
    def _list_remotes_at(
        cls, root: Path, preferred_visibility: GitRemoteVisibility
    ) -> list[GitRemoteView]:
        result = cls._run_ok(root, ["remote", "-v"], read_only=True)
        entries: dict[str, dict[str, str]] = {}
        for line in result.stdout.splitlines():
            match = re.fullmatch(r"([^\s]+)\s+(.+) \((fetch|push)\)", line)
            if match is None:
                continue
            name, url, direction = match.groups()
            try:
                _validate_remote_name(name)
            except PolicyDenied as exc:
                raise PolicyDenied("repository contains an unmanaged remote name") from exc
            entries.setdefault(name, {})[direction] = _redact_remote_url(url)
        views: list[GitRemoteView] = []
        for name, urls in sorted(entries.items()):
            fetch_url = urls.get("fetch") or urls.get("push") or ""
            push_url = urls.get("push") or fetch_url
            views.append(
                GitRemoteView(
                    name=name,
                    fetch_url=fetch_url,
                    push_url=push_url,
                    visibility=preferred_visibility,
                )
            )
        return views

    def list_remotes(self, repository_id: str) -> list[GitRemoteView]:
        repository = self._require_trusted_repository(repository_id)
        self._layout(repository)
        remotes = self._list_remotes_at(
            Path(repository.canonical_root), GitRemoteVisibility.UNKNOWN
        )
        return [
            remote.model_copy(
                update={
                    "visibility": (
                        repository.remote_visibility
                        if remote.name == repository.remote_name
                        else GitRemoteVisibility.UNKNOWN
                    )
                }
            )
            for remote in remotes
        ]

    def _require_private_managed_remote(
        self,
        repository: GitRepositoryView,
        remote_name: str,
    ) -> tuple[Path, str]:
        _validate_remote_name(remote_name)
        if repository.remote_name != remote_name:
            raise PolicyDenied("network Git operations require the explicitly managed remote")
        if repository.remote_visibility is not GitRemoteVisibility.PRIVATE:
            raise PolicyDenied("network Git operations require recorded private visibility")
        root = Path(repository.canonical_root)
        expected = repository.remote_url
        if expected is None:
            raise Conflict("managed Git remote has no persisted endpoint identity")
        try:
            if _remote_endpoint_identity(expected) != expected:
                raise PolicyDenied(
                    "managed Git remote endpoint identity changed after confirmation"
                )
        except PolicyDenied as exc:
            raise PolicyDenied(
                "managed Git remote endpoint identity changed after confirmation"
            ) from exc

        urls = self._remote_config_values(root, remote_name, "url")
        pushurls = self._remote_config_values(root, remote_name, "pushurl")
        if len(urls) != 1 or pushurls:
            raise PolicyDenied("managed Git remote endpoint identity changed after confirmation")
        try:
            actual = _remote_endpoint_identity(urls[0])
        except PolicyDenied as exc:
            raise PolicyDenied(
                "managed Git remote endpoint identity changed after confirmation"
            ) from exc
        if actual != expected:
            raise PolicyDenied("managed Git remote endpoint identity changed after confirmation")
        return root, expected

    @classmethod
    def _remote_config_values(
        cls,
        root: Path,
        remote_name: str,
        setting: Literal["url", "pushurl"],
    ) -> list[str]:
        result = cls._run(
            root,
            ["config", "--get-all", f"remote.{remote_name}.{setting}"],
            read_only=True,
        )
        if result.stderr_truncated or result.exit_code not in {0, 1}:
            raise GitReadError("managed Git remote configuration could not be inspected")
        return result.stdout.splitlines() if result.exit_code == 0 else []

    @classmethod
    def _clear_remote_setting(
        cls,
        root: Path,
        remote_name: str,
        setting: Literal["url", "pushurl"],
    ) -> None:
        result = cls._run(
            root,
            ["config", "--unset-all", f"remote.{remote_name}.{setting}"],
            read_only=False,
        )
        if result.stderr_truncated or result.exit_code not in {0, 5}:
            raise _safe_error(result, root)

    @staticmethod
    def _remote_result(operation: Any, model: type[RemoteResultT]) -> RemoteResultT:
        if operation.state is GitOperationState.COMPLETED:
            try:
                return model.model_validate(operation.result)
            except (TypeError, ValueError) as exc:
                raise Conflict("stored Git remote-operation result is invalid") from exc
        if operation.state in {GitOperationState.RUNNING, GitOperationState.RECOVERY_REQUIRED}:
            raise Conflict("an earlier Git command with this idempotency key requires recovery")
        raise Conflict(operation.error or "an earlier Git command failed")

    def configure_remote(
        self,
        repository_id: str,
        request: GitRemoteConfigureRequest,
        *,
        actor: GitActor,
    ) -> GitRepositoryView:
        self._require_role(actor, GitActorRole.OPERATOR)
        if not request.confirmed:
            raise PolicyDenied("remote destination and visibility require explicit confirmation")
        _validate_remote_name(request.name)
        url = _validate_remote_url(request.url)
        endpoint_identity = _remote_endpoint_identity(url)
        repository_hint = self._require_active_repository(repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository_hint.id,
            operation="configure_remote",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "repository_id")
            if result_id:
                return self.records.get_repository(result_id)
        with self._lock_for(repository_hint):
            side_effect_started = False
            try:
                repository = self._require_active_repository(repository_id)
                if (
                    Path(repository.common_git_dir).resolve()
                    != Path(repository_hint.common_git_dir).resolve()
                ):
                    raise Conflict("remote configuration repository lock identity changed")
                version = self._require_expected(
                    repository.version,
                    request.expected_version,
                    "repository",
                )
                root = Path(repository.canonical_root)
                existing = {remote.name: remote for remote in self.list_remotes(repository.id)}
                current = self.records.get_repository(repository.id)
                if current.version != repository.version:
                    raise Conflict("repository changed before remote configuration")
                if request.name not in existing:
                    side_effect_started = True
                    self._run_ok(
                        root,
                        ["remote", "add", "--", request.name, url],
                        read_only=False,
                    )
                # A confirmed binding owns exactly one fetch endpoint and no push
                # override. This removes hostile or stale multi-URL state imported
                # with an existing repository before any network operation can use it.
                side_effect_started = True
                self._clear_remote_setting(root, request.name, "url")
                self._run_ok(
                    root,
                    ["config", "--add", f"remote.{request.name}.url", url],
                    read_only=False,
                )
                self._clear_remote_setting(root, request.name, "pushurl")
                with self.store.unit_of_work():
                    updated = self.records.update_repository(
                        repository.id,
                        expected_version=version,
                        canonical_root=repository.canonical_root,
                        common_git_dir=repository.common_git_dir,
                        default_branch=repository.default_branch,
                        head_commit=self._head(root),
                        remote_name=request.name,
                        remote_url=endpoint_identity,
                        remote_visibility=GitRemoteVisibility(request.visibility),
                        trust_state=repository.trust_state,
                        status=repository.status,
                        provenance=repository.provenance,
                    )
                    self.records.complete_operation(
                        operation.id, {"repository_id": repository.id, "remote_name": request.name}
                    )
                    self._emit(
                        "git.remote_configured",
                        repository=updated,
                        actor=actor,
                        aggregate_type="git_repository",
                        aggregate_id=updated.id,
                        payload={
                            "remote_name": request.name,
                            "remote_url": _redact_remote_url(url),
                            "visibility": request.visibility,
                        },
                    )
                return updated
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def create_hosted_remote(
        self,
        repository_id: str,
        request: GitHostedRemoteCreateRequest,
        *,
        actor: GitActor,
    ) -> GitRepositoryView:
        self._require_role(actor, GitActorRole.OPERATOR)
        if not request.confirmed:
            raise PolicyDenied("hosted repository creation requires explicit confirmation")
        repository_hint = self._require_active_repository(repository_id)
        with self._lock_for(repository_hint):
            repository = self._require_active_repository(repository_id)
            if (
                Path(repository.common_git_dir).resolve()
                != Path(repository_hint.common_git_dir).resolve()
            ):
                raise Conflict("hosted remote repository lock identity changed")
            self._require_expected(
                repository.version,
                request.expected_version,
                "repository",
            )
            hosted = self.remote_provider.create_private_repository(
                workspace_id=repository.workspace_id,
                repository_id=repository.id,
                repository_name=request.repository_name,
                idempotency_key=request.idempotency_key,
                actor=actor,
            )
            if hosted.visibility is not GitRemoteVisibility.PRIVATE:
                raise PolicyDenied("hosted repository provider violated private-by-default policy")
            if hosted.provider != request.provider:
                raise PolicyDenied("hosted repository provider identity did not match the request")
            return self.configure_remote(
                repository_id,
                GitRemoteConfigureRequest(
                    name=request.remote_name,
                    url=hosted.clone_url,
                    visibility=GitRemoteVisibility.PRIVATE,
                    confirmed=True,
                    expected_version=request.expected_version,
                    idempotency_key=f"{request.idempotency_key}:bind"[:200],
                ),
                actor=actor,
            )

    def fetch_remote(
        self,
        repository_id: str,
        request: GitRemoteFetchRequest,
        *,
        actor: GitActor,
    ) -> GitRemoteFetchResult:
        """Fetch one exact remote branch without exposing broker credentials."""

        self._require_role(actor, GitActorRole.OPERATOR)
        if not request.confirmed:
            raise PolicyDenied("network Git fetch requires explicit operator confirmation")
        repository = self.records.get_repository(repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            operation="fetch_remote",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            return self._remote_result(operation, GitRemoteFetchResult)

        repository_lock = self._lock_for(repository)
        repository_lock.acquire()
        side_effect_started = False
        try:
            repository = self._require_active_repository(repository.id)
            self._require_expected(repository.version, request.expected_version, "repository")
            if isinstance(self.credential_broker, DisabledHostGitCredentialBroker):
                raise PolicyDenied("host Git credential broker is not configured")
            root, remote_endpoint = self._require_private_managed_remote(
                repository, request.remote_name
            )
            branch = _branch_from_ref(
                request.remote_ref,
                prefix="refs/heads/",
                label="fetch remote_ref",
            )
            expected_tracking = f"refs/remotes/{request.remote_name}/{branch}"
            if request.tracking_ref != expected_tracking:
                raise PolicyDenied(
                    "fetch tracking_ref must exactly match the managed remote branch"
                )
            expected = _validate_exact_commit(request.expected_commit)
            refspec = f"{request.remote_ref}:{request.tracking_ref}"
            self._emit(
                "git.fetch_requested",
                repository=repository,
                actor=actor,
                aggregate_type="git_repository",
                aggregate_id=repository.id,
                payload={
                    "remote_name": request.remote_name,
                    "refspec": refspec,
                    "expected_commit": expected,
                    "visibility": GitRemoteVisibility.PRIVATE.value,
                },
            )
            side_effect_started = True
            broker_result = GitCredentialFetchResult.model_validate(
                self.credential_broker.fetch(
                    workspace_id=repository.workspace_id,
                    repository_id=repository.id,
                    repository_root=root,
                    remote_name=request.remote_name,
                    remote_endpoint=remote_endpoint,
                    refspec=refspec,
                    expected_commit=expected,
                    idempotency_key=request.idempotency_key,
                    actor=actor,
                )
            )
            if (
                broker_result.remote_name != request.remote_name
                or broker_result.remote_endpoint != remote_endpoint
                or broker_result.refspec != refspec
                or _validate_exact_commit(broker_result.commit) != expected
                or self._resolve_commit(root, request.tracking_ref) != expected
            ):
                raise Conflict("host Git credential broker returned an inexact fetch result")
            result = GitRemoteFetchResult(
                repository_id=repository.id,
                operation_id=operation.id,
                remote_name=request.remote_name,
                refspec=refspec,
                fetched_commit=expected,
                visibility=GitRemoteVisibility.PRIVATE,
            )
            with self.store.unit_of_work():
                self.records.complete_operation(operation.id, result.model_dump(mode="json"))
                self._emit(
                    "git.fetched",
                    repository=repository,
                    actor=actor,
                    aggregate_type="git_repository",
                    aggregate_id=repository.id,
                    payload={
                        "operation_id": operation.id,
                        "remote_name": request.remote_name,
                        "refspec": refspec,
                        "fetched_commit": expected,
                        "visibility": GitRemoteVisibility.PRIVATE.value,
                    },
                )
            return result
        except Exception as exc:
            message = (
                "host Git credential broker fetch outcome is indeterminate; reconciliation is required"
                if side_effect_started
                else str(exc)
            )
            self.records.fail_operation(
                operation.id,
                message,
                recovery_required=side_effect_started,
            )
            if side_effect_started:
                raise Conflict(message) from None
            raise
        finally:
            repository_lock.release()

    def push_remote(
        self,
        repository_id: str,
        request: GitRemotePushRequest,
        *,
        actor: GitActor,
    ) -> GitRemotePushResult:
        """Push only the exact promoted default-branch commit through the host broker."""

        self._require_role(actor, GitActorRole.OPERATOR)
        if not request.confirmed:
            raise PolicyDenied("network Git push requires explicit operator confirmation")
        repository = self.records.get_repository(repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            operation="push_remote",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            return self._remote_result(operation, GitRemotePushResult)

        repository_lock = self._lock_for(repository)
        repository_lock.acquire()
        side_effect_started = False
        try:
            repository = self._require_active_repository(repository.id)
            self._require_expected(repository.version, request.expected_version, "repository")
            if isinstance(self.credential_broker, DisabledHostGitCredentialBroker):
                raise PolicyDenied("host Git credential broker is not configured")
            root, remote_endpoint = self._require_private_managed_remote(
                repository, request.remote_name
            )
            target_branch = _branch_from_ref(
                request.target_ref,
                prefix="refs/heads/",
                label="push target_ref",
            )
            if target_branch != repository.default_branch:
                raise PolicyDenied("push target must be the protected default branch")
            source = _validate_exact_commit(request.source_commit)
            main_path = self._main_worktree(repository)
            if (
                self._branch(main_path) != repository.default_branch
                or not self._is_clean(main_path)
                or self._head(main_path) != source
                or self._resolve_commit(root, source) != source
            ):
                raise Conflict(
                    "push source must be the clean exact commit in the protected main worktree"
                )
            promoted = any(
                integration.state is GitIntegrationState.PROMOTED
                and integration.promotion_target == repository.default_branch
                and integration.promotion_commit == source
                and integration.integrated_commit == source
                for integration in self.records.list_integrations(repository.id)
            )
            if not promoted:
                raise PolicyDenied(
                    "only an exact verified-and-promoted integration commit may be pushed"
                )
            refspec = f"{source}:{request.target_ref}"
            self._emit(
                "git.push_requested",
                repository=repository,
                actor=actor,
                aggregate_type="git_repository",
                aggregate_id=repository.id,
                payload={
                    "remote_name": request.remote_name,
                    "refspec": refspec,
                    "source_commit": source,
                    "visibility": GitRemoteVisibility.PRIVATE.value,
                },
            )
            side_effect_started = True
            broker_result = GitCredentialPushResult.model_validate(
                self.credential_broker.push(
                    workspace_id=repository.workspace_id,
                    repository_id=repository.id,
                    repository_root=root,
                    remote_name=request.remote_name,
                    remote_endpoint=remote_endpoint,
                    refspec=refspec,
                    expected_commit=source,
                    idempotency_key=request.idempotency_key,
                    actor=actor,
                )
            )
            if (
                broker_result.remote_name != request.remote_name
                or broker_result.remote_endpoint != remote_endpoint
                or broker_result.refspec != refspec
                or _validate_exact_commit(broker_result.commit) != source
            ):
                raise Conflict("host Git credential broker returned an inexact push result")
            result = GitRemotePushResult(
                repository_id=repository.id,
                operation_id=operation.id,
                remote_name=request.remote_name,
                refspec=refspec,
                pushed_commit=source,
                visibility=GitRemoteVisibility.PRIVATE,
            )
            with self.store.unit_of_work():
                self.records.complete_operation(operation.id, result.model_dump(mode="json"))
                self._emit(
                    "git.pushed",
                    repository=repository,
                    actor=actor,
                    aggregate_type="git_repository",
                    aggregate_id=repository.id,
                    payload={
                        "operation_id": operation.id,
                        "remote_name": request.remote_name,
                        "refspec": refspec,
                        "pushed_commit": source,
                        "visibility": GitRemoteVisibility.PRIVATE.value,
                    },
                )
            return result
        except Exception as exc:
            message = (
                "host Git credential broker push outcome is indeterminate; reconciliation is required"
                if side_effect_started
                else str(exc)
            )
            self.records.fail_operation(
                operation.id,
                message,
                recovery_required=side_effect_started,
            )
            if side_effect_started:
                raise Conflict(message) from None
            raise
        finally:
            repository_lock.release()

    def allocate_worktree(
        self,
        repository_id: str,
        request: GitWorktreeAllocateRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        self._require_role(
            actor,
            GitActorRole.OPERATOR,
            GitActorRole.INTEGRATION_OWNER,
            GitActorRole.SYSTEM,
        )
        repository = self._require_active_repository(repository_id)
        if request.purpose == "reviewer" and request.writable:
            raise PolicyDenied("reviewers may not receive writable worktrees")
        root = Path(repository.canonical_root)
        # Resolve the base against the repository as it is right now, not against
        # ``repository.head_commit``. That column is a snapshot written at
        # registration and refreshed only by ``configure_remote`` and
        # ``promote_integration``; it is the tamper guard promotion compares the
        # protected branch against, never a live pointer. Reading it here pinned
        # every agent worktree to the registration commit — the init commit for a
        # harness-created repository — so anything an operator committed
        # afterwards was invisible to the whole run. The base stays pinned once
        # allocated: it is recorded on the worktree, and only resolved here.
        base_commit = self._resolve_commit(root, request.base_commit or "HEAD")
        branch = request.branch or (
            f"ah/run/{_short(request.run_id, 'run')}/"
            f"{_short(request.agent_instance_id, request.purpose)}/"
            f"{_short(request.task_id, 'task')}"
        )
        _validate_branch(branch)
        if branch == repository.default_branch:
            raise PolicyDenied("agent and reviewer worktrees may not own the default branch")
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            operation="allocate_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        worktree_id = new_id("worktree")
        path = self._safe_worktree_path(
            repository.workspace_id,
            request.run_id or "unscoped",
            request.agent_instance_id or request.purpose,
            worktree_id,
        )
        record = self.records.create_worktree(
            worktree_id=worktree_id,
            repository_id=repository.id,
            workspace_id=repository.workspace_id,
            run_id=request.run_id,
            agent_instance_id=request.agent_instance_id,
            task_id=request.task_id,
            path=str(path),
            branch=branch,
            base_commit=base_commit,
            current_commit=base_commit,
            state=GitWorktreeState.ALLOCATING,
            writable=request.writable,
            lease_expires_at=_instant_after(request.ttl_seconds),
            lock_reason=None,
            sandbox_ref=request.sandbox_ref,
            cleanup_state=GitCleanupState.NONE,
        )
        with self._lock_for(repository):
            side_effect_started = False
            try:
                side_effect_started = True
                self._run_ok(
                    root,
                    ["worktree", "add", "--no-track", "-b", branch, str(path), base_commit],
                    read_only=False,
                )
                layout = self._layout(repository, root=path)
                if (
                    layout.primary
                    or self._branch(path) != branch
                    or self._head(path) != base_commit
                ):
                    raise Conflict("new linked worktree identity did not match its allocation")
                self._write_worktree_marker(repository, record, layout)
                with self.store.unit_of_work():
                    record = self.records.update_worktree(
                        record.id,
                        expected_version=record.version,
                        current_commit=base_commit,
                        state=GitWorktreeState.ACTIVE,
                        lease_expires_at=record.lease_expires_at,
                        lock_reason=None,
                        sandbox_ref=record.sandbox_ref,
                        cleanup_state=GitCleanupState.NONE,
                    )
                    self.records.complete_operation(operation.id, {"worktree_id": record.id})
                    self._emit(
                        "git.worktree_allocated",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=record.id,
                        run_id=record.run_id,
                        task_id=record.task_id,
                        agent_instance_id=record.agent_instance_id,
                        payload={
                            "worktree_id": record.id,
                            "branch": record.branch,
                            "base_commit": record.base_commit,
                            "writable": record.writable,
                            "lease_expires_at": record.lease_expires_at,
                        },
                    )
                return record
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id, str(exc), recovery_required=side_effect_started
                )
                raise

    def get_worktree(self, worktree_id: str) -> GitWorktreeView:
        worktree = self.records.get_worktree(worktree_id)
        require_trusted_workspace(
            self.store,
            worktree.workspace_id,
            operation="Git worktree projection",
        )
        return worktree

    def list_worktrees(self, repository_id: str) -> list[GitWorktreeView]:
        repository = self.records.get_repository(repository_id)
        require_trusted_workspace(
            self.store,
            repository.workspace_id,
            operation="Git worktree projection",
        )
        return self.records.list_worktrees(repository_id)

    @staticmethod
    def _authorize_worktree_actor(actor: GitActor, worktree: GitWorktreeView) -> None:
        if actor.role in {GitActorRole.OPERATOR, GitActorRole.INTEGRATION_OWNER}:
            return
        if (
            actor.role is GitActorRole.AGENT
            and actor.agent_instance_id == worktree.agent_instance_id
        ):
            if actor.run_id and actor.run_id != worktree.run_id:
                raise PolicyDenied("agent run does not own this worktree")
            if actor.task_id and actor.task_id != worktree.task_id:
                raise PolicyDenied("agent task does not own this worktree")
            return
        raise PolicyDenied("actor does not own this Git worktree")

    def lock_worktree(
        self,
        worktree_id: str,
        request: GitWorktreeLockRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        worktree = self.records.get_worktree(worktree_id)
        self._authorize_worktree_actor(actor, worktree)
        repository = self._require_active_repository(worktree.repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="lock_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        with self._lock_for(repository):
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                if worktree.state is not GitWorktreeState.LOCKED:
                    self._run_ok(
                        Path(repository.canonical_root),
                        ["worktree", "lock", "--reason", request.reason, worktree.path],
                        read_only=False,
                    )
                with self.store.unit_of_work():
                    updated = self.records.update_worktree(
                        worktree.id,
                        expected_version=version,
                        current_commit=self._head(Path(worktree.path)) or worktree.current_commit,
                        state=GitWorktreeState.LOCKED,
                        lease_expires_at=worktree.lease_expires_at,
                        lock_reason=request.reason,
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=GitCleanupState.RETAINED,
                    )
                    self.records.complete_operation(operation.id, {"worktree_id": updated.id})
                    self._emit(
                        "git.worktree_locked",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={"worktree_id": updated.id, "reason": request.reason},
                    )
                return updated
            except BaseException as exc:
                self.records.fail_operation(operation.id, str(exc), recovery_required=True)
                raise

    def release_worktree(
        self,
        worktree_id: str,
        request: GitWorktreeReleaseRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        worktree = self.records.get_worktree(worktree_id)
        self._authorize_worktree_actor(actor, worktree)
        repository = self._require_active_repository(worktree.repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="release_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        with self._lock_for(repository):
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                if worktree.state not in {
                    GitWorktreeState.ACTIVE,
                    GitWorktreeState.LOCKED,
                    GitWorktreeState.RETAINED,
                }:
                    raise Conflict(f"worktree is {worktree.state.value}, not releasable")
                if worktree.branch == repository.default_branch:
                    raise PolicyDenied("protected default branch worktree may not be released")
                path = self._managed_existing_worktree_path(worktree.path)
                layout = self._layout(repository, root=path)
                if layout.primary:
                    raise PolicyDenied("protected primary worktree may not be released")
                if (
                    self._branch(path) != worktree.branch
                    or self._head(path) != worktree.current_commit
                ):
                    raise Conflict("worktree identity changed before release")
                self._require_worktree_marker(repository, worktree, layout.git_dir)
                physical_entry = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    path,
                )
                physically_locked = "locked" in physical_entry
                if (worktree.state is GitWorktreeState.ACTIVE and physically_locked) or (
                    worktree.state in {GitWorktreeState.LOCKED, GitWorktreeState.RETAINED}
                    and not physically_locked
                ):
                    raise Conflict("physical lock state changed before release")
                unmerged = self._unmerged_paths(path)
                cleanup = GitCleanupState.UNMERGED if unmerged else GitCleanupState.RETAINED
                # Released worktrees are intentionally locked against Git prune.  No branch,
                # index, conflict, or working-tree content is removed here.
                if not physically_locked:
                    self._run_ok(
                        Path(repository.canonical_root),
                        [
                            "worktree",
                            "lock",
                            "--reason",
                            f"released: {request.reason}",
                            str(path),
                        ],
                        read_only=False,
                    )
                with self.store.unit_of_work():
                    updated = self.records.update_worktree(
                        worktree.id,
                        expected_version=version,
                        current_commit=self._head(path) or worktree.current_commit,
                        state=GitWorktreeState.RETAINED,
                        lease_expires_at=None,
                        lock_reason=f"released: {request.reason}",
                        sandbox_ref=None,
                        cleanup_state=cleanup,
                    )
                    self.records.complete_operation(operation.id, {"worktree_id": updated.id})
                    self._emit(
                        "git.worktree_released",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={
                            "worktree_id": updated.id,
                            "reason": request.reason,
                            "retained": True,
                            "unmerged_paths": unmerged,
                        },
                    )
                return updated
            except BaseException as exc:
                self.records.fail_operation(operation.id, str(exc), recovery_required=True)
                raise

    def unlock_worktree(
        self,
        worktree_id: str,
        request: GitWorktreeUnlockRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        worktree = self.records.get_worktree(worktree_id)
        self._authorize_worktree_actor(actor, worktree)
        repository = self._require_active_repository(worktree.repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="unlock_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        with self._lock_for(repository):
            side_effect_started = False
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                if worktree.state is not GitWorktreeState.LOCKED:
                    raise Conflict(f"worktree is {worktree.state.value}, not locked")
                if worktree.branch == repository.default_branch:
                    raise PolicyDenied("protected default branch worktree may not be unlocked")
                path = self._managed_existing_worktree_path(worktree.path)
                layout = self._layout(repository, root=path)
                if layout.primary:
                    raise PolicyDenied("protected primary worktree may not be unlocked")
                if (
                    self._branch(path) != worktree.branch
                    or self._head(path) != worktree.current_commit
                ):
                    raise Conflict("worktree identity changed before unlock")
                self._require_worktree_marker(repository, worktree, layout.git_dir)
                physical_entry = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    path,
                )
                if "locked" not in physical_entry:
                    raise Conflict("physical worktree is not locked")
                if self._unmerged_paths(path):
                    raise Conflict("unmerged worktrees require integration-owner reconciliation")
                side_effect_started = True
                self._run_ok(
                    Path(repository.canonical_root),
                    ["worktree", "unlock", worktree.path],
                    read_only=False,
                )
                with self.store.unit_of_work():
                    updated = self.records.update_worktree(
                        worktree.id,
                        expected_version=version,
                        current_commit=self._head(path) or worktree.current_commit,
                        state=GitWorktreeState.ACTIVE,
                        lease_expires_at=_instant_after(request.ttl_seconds),
                        lock_reason=None,
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=GitCleanupState.NONE,
                    )
                    self.records.complete_operation(operation.id, {"worktree_id": updated.id})
                    self._emit(
                        "git.worktree_unlocked",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={
                            "worktree_id": updated.id,
                            "reason": request.reason,
                            "lease_expires_at": updated.lease_expires_at,
                        },
                    )
                return updated
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def move_worktree(
        self,
        worktree_id: str,
        request: GitWorktreeMoveRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        self._require_role(
            actor,
            GitActorRole.OPERATOR,
            GitActorRole.INTEGRATION_OWNER,
            GitActorRole.SYSTEM,
        )
        worktree = self.records.get_worktree(worktree_id)
        repository = self._require_active_repository(worktree.repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="move_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        root = Path(repository.canonical_root)
        with self._lock_for(repository):
            side_effect_started = False
            moved = False
            source: Path | None = None
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                if worktree.state not in {
                    GitWorktreeState.LOCKED,
                    GitWorktreeState.RETAINED,
                }:
                    raise Conflict("only locked or retained worktrees may move")
                if self._lease_is_active(worktree) or worktree.sandbox_ref is not None:
                    raise Conflict("leased or sandbox-mounted worktrees may not move")
                if worktree.branch == repository.default_branch:
                    raise PolicyDenied("protected default branch worktree may not move")
                source = self._managed_existing_worktree_path(worktree.path)
                source_layout = self._layout(repository, root=source)
                if source_layout.primary:
                    raise PolicyDenied("protected primary worktree may not move")
                if (
                    self._branch(source) != worktree.branch
                    or self._head(source) != worktree.current_commit
                ):
                    raise Conflict("worktree identity changed before move")
                self._require_worktree_marker(
                    repository,
                    worktree,
                    source_layout.git_dir,
                )
                source_entry = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    source,
                )
                target = self._safe_worktree_path(
                    repository.workspace_id,
                    "relocated",
                    request.destination_label,
                    worktree.id,
                )
                side_effect_started = True
                if "locked" in source_entry:
                    self._run_ok(
                        root,
                        ["worktree", "unlock", str(source)],
                        read_only=False,
                    )
                self._run_ok(
                    root,
                    ["worktree", "move", str(source), str(target)],
                    read_only=False,
                )
                moved = True
                self._run_ok(
                    root,
                    [
                        "worktree",
                        "lock",
                        "--reason",
                        worktree.lock_reason or "moved worktree retained",
                        str(target),
                    ],
                    read_only=False,
                )
                layout = self._layout(repository, root=target)
                if (
                    layout.primary
                    or self._branch(target) != worktree.branch
                    or self._head(target) != worktree.current_commit
                ):
                    raise Conflict("moved linked worktree identity changed")
                self._require_worktree_marker(repository, worktree, layout.git_dir)
                with self.store.unit_of_work():
                    updated = self.records.relocate_worktree(
                        worktree.id,
                        expected_version=version,
                        path=str(target),
                        current_commit=self._head(target) or worktree.current_commit,
                        state=worktree.state,
                        lease_expires_at=None,
                        lock_reason=worktree.lock_reason or "moved worktree retained",
                        sandbox_ref=None,
                        cleanup_state=worktree.cleanup_state,
                    )
                    self.records.complete_operation(
                        operation.id,
                        {
                            "worktree_id": updated.id,
                            "previous_path": str(source),
                            "path": updated.path,
                        },
                    )
                    self._emit(
                        "git.worktree_moved",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={
                            "worktree_id": updated.id,
                            "previous_path": str(source),
                            "path": updated.path,
                            "state": updated.state.value,
                        },
                    )
                return updated
            except BaseException as exc:
                if not moved and source is not None and source.exists():
                    current_entry = next(
                        (
                            item
                            for item in self._physical_worktrees(root)
                            if item.get("worktree") == str(source)
                        ),
                        None,
                    )
                    if current_entry is not None and "locked" not in current_entry:
                        with contextlib.suppress(GitReadError):
                            self._run_ok(
                                root,
                                [
                                    "worktree",
                                    "lock",
                                    "--reason",
                                    worktree.lock_reason or "move failed; retained",
                                    str(source),
                                ],
                                read_only=False,
                            )
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def remove_worktree(
        self,
        worktree_id: str,
        request: GitWorktreeRemoveRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        self._require_role(
            actor,
            GitActorRole.OPERATOR,
            GitActorRole.INTEGRATION_OWNER,
            GitActorRole.SYSTEM,
        )
        worktree = self.records.get_worktree(worktree_id)
        repository = self._require_active_repository(worktree.repository_id)
        expected_commit = _validate_exact_commit(request.expected_commit)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="remove_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        root = Path(repository.canonical_root)
        with self._lock_for(repository):
            side_effect_started = False
            path: Path | None = None
            was_locked = False
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                if worktree.state not in {
                    GitWorktreeState.RELEASED,
                    GitWorktreeState.RETAINED,
                }:
                    raise Conflict("worktree must be released before removal")
                if self._lease_is_active(worktree) or worktree.sandbox_ref is not None:
                    raise Conflict("leased or sandbox-mounted worktrees may not be removed")
                if worktree.branch == repository.default_branch:
                    raise PolicyDenied("protected default branch worktree may not be removed")
                path = self._managed_existing_worktree_path(worktree.path)
                layout = self._layout(repository, root=path)
                if layout.primary:
                    raise PolicyDenied("protected primary worktree may not be removed")
                if (
                    self._head(path) != expected_commit
                    or worktree.current_commit != expected_commit
                    or self._branch(path) != worktree.branch
                    or self._branch_tip(root, worktree.branch) != expected_commit
                ):
                    raise Conflict("worktree identity or exact HEAD changed before removal")
                self._require_worktree_marker(repository, worktree, layout.git_dir)
                physical_entry = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    path,
                )
                was_locked = "locked" in physical_entry
                if not was_locked:
                    raise Conflict("released worktree is not physically locked")
                unmerged = self._unmerged_paths(path)
                if unmerged or not self._is_retention_clean(path):
                    raise Conflict("dirty or unmerged worktrees are retained")
                if worktree.cleanup_state in {
                    GitCleanupState.UNMERGED,
                    GitCleanupState.REPAIR_REQUIRED,
                }:
                    raise Conflict("worktree cleanup state requires retention or repair")
                if self._worktree_is_integration_evidence(worktree):
                    raise PolicyDenied("integration evidence worktrees are retained")
                if self._worktree_range_has_evidence_trailer(
                    path,
                    base_commit=worktree.base_commit,
                    current_commit=expected_commit,
                ):
                    raise PolicyDenied("commit-evidence worktrees are retained")
                if not self._is_ancestor(
                    root,
                    expected_commit,
                    f"refs/heads/{repository.default_branch}",
                ):
                    raise PolicyDenied("unmerged worktree branches are retained")
                if not self._worktree_has_durable_promotion(
                    repository,
                    worktree,
                    expected_commit,
                ):
                    raise PolicyDenied("unpromoted worktree branches are retained")
                side_effect_started = True
                self._run_ok(
                    root,
                    ["worktree", "unlock", str(path)],
                    read_only=False,
                )
                self._run_ok(
                    root,
                    ["worktree", "remove", str(path)],
                    read_only=False,
                )
                physical_paths = {
                    str(item["worktree"])
                    for item in self._physical_worktrees(root)
                    if isinstance(item.get("worktree"), str)
                }
                if path.exists() or str(path) in physical_paths:
                    raise Conflict("Git did not remove the exact released worktree")
                if self._branch_tip(root, worktree.branch) != expected_commit:
                    raise Conflict("worktree branch changed during removal")
                with self.store.unit_of_work():
                    updated = self.records.update_worktree(
                        worktree.id,
                        expected_version=version,
                        current_commit=expected_commit,
                        state=GitWorktreeState.REMOVED,
                        lease_expires_at=None,
                        lock_reason=f"removed: {request.reason}",
                        sandbox_ref=None,
                        cleanup_state=GitCleanupState.RETAINED,
                    )
                    self.records.complete_operation(
                        operation.id,
                        {
                            "worktree_id": updated.id,
                            "commit": expected_commit,
                            "branch": updated.branch,
                            "branch_retained": True,
                        },
                    )
                    self._emit(
                        "git.worktree_removed",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={
                            "worktree_id": updated.id,
                            "branch": updated.branch,
                            "commit": expected_commit,
                            "reason": request.reason,
                            "branch_retained": True,
                        },
                    )
                    self._emit(
                        "git.branch_retained",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={
                            "worktree_id": updated.id,
                            "branch": updated.branch,
                            "commit": expected_commit,
                            "reason": "safe removal retains branches by default",
                        },
                    )
                return updated
            except BaseException as exc:
                if was_locked and path is not None and path.exists():
                    with contextlib.suppress(GitReadError):
                        self._run_ok(
                            root,
                            [
                                "worktree",
                                "lock",
                                "--reason",
                                worktree.lock_reason or "removal failed; retained",
                                str(path),
                            ],
                            read_only=False,
                        )
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def cleanup_worktree_branch(
        self,
        worktree_id: str,
        request: GitBranchCleanupRequest,
        *,
        actor: GitActor,
    ) -> GitBranchCleanupResult:
        self._require_role(
            actor,
            GitActorRole.OPERATOR,
            GitActorRole.INTEGRATION_OWNER,
            GitActorRole.SYSTEM,
        )
        worktree = self.records.get_worktree(worktree_id)
        repository = self._require_active_repository(worktree.repository_id)
        expected_commit = _validate_exact_commit(request.expected_commit)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="cleanup_worktree_branch",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                replay = dict(operation.result)
                replay.pop("worktree_id", None)
                return GitBranchCleanupResult.model_validate(
                    {
                        **replay,
                        "worktree": self.records.get_worktree(result_id),
                    }
                )
        root = Path(repository.canonical_root)
        with self._lock_for(repository):
            side_effect_started = False
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                path = Path(worktree.path)
                if (
                    worktree.state is not GitWorktreeState.REMOVED
                    or path.exists()
                    or path.is_symlink()
                ):
                    raise Conflict("branch cleanup requires an already removed worktree")
                if worktree.branch == repository.default_branch:
                    raise PolicyDenied("protected default branch may not be cleaned up")
                if worktree.current_commit != expected_commit:
                    raise Conflict("worktree commit changed before branch cleanup")
                tip = self._branch_tip(root, worktree.branch)
                if tip != expected_commit:
                    raise Conflict("worktree branch is absent or changed")
                expected_ref = f"refs/heads/{worktree.branch}"
                if request.disposition == "delete_if_merged":
                    if any(
                        item.get("branch") == expected_ref
                        for item in self._physical_worktrees(root)
                    ):
                        raise PolicyDenied("branches checked out by a worktree are retained")
                    if self._worktree_is_integration_evidence(worktree):
                        raise PolicyDenied("integration evidence branches are retained")
                    if self._worktree_range_has_evidence_trailer(
                        root,
                        base_commit=worktree.base_commit,
                        current_commit=expected_commit,
                    ):
                        raise PolicyDenied("commit-evidence branches are retained")
                    if not self._is_ancestor(
                        root,
                        expected_commit,
                        f"refs/heads/{repository.default_branch}",
                    ):
                        raise PolicyDenied("unmerged branches are retained")
                    if not self._worktree_has_durable_promotion(
                        repository,
                        worktree,
                        expected_commit,
                    ):
                        raise PolicyDenied("unpromoted branches are retained")
                disposition: Literal["retained", "deleted"] = "retained"
                cleanup_state = GitCleanupState.RETAINED
                event_kind = "git.branch_retained"
                if request.disposition == "delete_if_merged":
                    side_effect_started = True
                    self._run_ok(
                        root,
                        [
                            "update-ref",
                            "-d",
                            f"refs/heads/{worktree.branch}",
                            expected_commit,
                        ],
                        read_only=False,
                    )
                    if self._branch_tip(root, worktree.branch) is not None:
                        raise Conflict("exact worktree branch deletion did not complete")
                    disposition = "deleted"
                    cleanup_state = GitCleanupState.CLEANED
                    event_kind = "git.branch_deleted"
                with self.store.unit_of_work():
                    updated = self.records.update_worktree(
                        worktree.id,
                        expected_version=version,
                        current_commit=expected_commit,
                        state=GitWorktreeState.REMOVED,
                        lease_expires_at=None,
                        lock_reason=f"branch {disposition}: {request.reason}",
                        sandbox_ref=None,
                        cleanup_state=cleanup_state,
                    )
                    result_payload = {
                        "worktree_id": updated.id,
                        "disposition": disposition,
                        "branch": updated.branch,
                        "commit": expected_commit,
                    }
                    self.records.complete_operation(operation.id, result_payload)
                    self._emit(
                        event_kind,
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={**result_payload, "reason": request.reason},
                    )
                return GitBranchCleanupResult(
                    worktree=updated,
                    disposition=disposition,
                    branch=updated.branch,
                    commit=expected_commit,
                )
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def repair_worktree(
        self,
        worktree_id: str,
        request: GitWorktreeRepairRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreeView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.SYSTEM)
        worktree = self.records.get_worktree(worktree_id)
        repository = self._require_active_repository(worktree.repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="repair_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                return self.records.get_worktree(result_id)
        root = Path(repository.canonical_root)
        with self._lock_for(repository):
            side_effect_started = False
            try:
                worktree = self.records.get_worktree(worktree.id)
                version = self._require_expected(
                    worktree.version,
                    request.expected_version,
                    "worktree",
                )
                if (
                    worktree.state not in {GitWorktreeState.MISSING, GitWorktreeState.BLOCKED}
                    and worktree.cleanup_state is not GitCleanupState.REPAIR_REQUIRED
                ):
                    raise Conflict("worktree is not marked for repair")
                candidate = self._managed_existing_worktree_path(
                    request.candidate_path or worktree.path
                )
                if candidate == Path(repository.canonical_root).resolve():
                    raise PolicyDenied("protected primary worktree is not a repair candidate")
                for other in self.records.list_worktrees(repository.id):
                    if (
                        other.id != worktree.id
                        and other.state is not GitWorktreeState.REMOVED
                        and Path(other.path).resolve(strict=False) == candidate
                    ):
                        raise Conflict("repair candidate belongs to another worktree record")
                candidate_git_dir = self._candidate_linked_git_dir(repository, candidate)
                self._require_worktree_marker(
                    repository,
                    worktree,
                    candidate_git_dir,
                )
                side_effect_started = True
                self._run_ok(
                    root,
                    ["worktree", "repair", str(candidate)],
                    read_only=False,
                )
                layout = self._layout(repository, root=candidate)
                head = self._head(candidate)
                if (
                    layout.primary
                    or self._branch(candidate) != worktree.branch
                    or head != worktree.current_commit
                ):
                    raise Conflict("repaired linked worktree identity did not match its record")
                self._require_worktree_marker(repository, worktree, layout.git_dir)
                unmerged = self._unmerged_paths(candidate)
                physical_entry = next(
                    (
                        item
                        for item in self._physical_worktrees(root)
                        if item.get("worktree") == str(candidate)
                    ),
                    None,
                )
                if physical_entry is None:
                    raise Conflict("repaired worktree is absent from Git metadata")
                if "locked" not in physical_entry:
                    self._run_ok(
                        root,
                        [
                            "worktree",
                            "lock",
                            "--reason",
                            f"repaired and retained: {request.reason}",
                            str(candidate),
                        ],
                        read_only=False,
                    )
                with self.store.unit_of_work():
                    updated = self.records.relocate_worktree(
                        worktree.id,
                        expected_version=version,
                        path=str(candidate),
                        current_commit=head,
                        state=GitWorktreeState.RETAINED,
                        lease_expires_at=None,
                        lock_reason=f"repaired and retained: {request.reason}",
                        sandbox_ref=None,
                        cleanup_state=(
                            GitCleanupState.UNMERGED if unmerged else GitCleanupState.RETAINED
                        ),
                    )
                    self.records.complete_operation(operation.id, {"worktree_id": updated.id})
                    self._emit(
                        "git.worktree_repaired",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        payload={
                            "worktree_id": updated.id,
                            "path": updated.path,
                            "commit": updated.current_commit,
                            "unmerged_paths": unmerged,
                        },
                    )
                return updated
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def prune_worktrees(
        self,
        repository_id: str,
        request: GitWorktreePruneRequest,
        *,
        actor: GitActor,
    ) -> GitWorktreePruneResult:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.SYSTEM)
        repository = self._require_active_repository(repository_id)
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            operation="prune_worktrees",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            if operation.state is GitOperationState.COMPLETED:
                return GitWorktreePruneResult.model_validate(operation.result)
            self._operation_result(operation, "repository_id")
        root = Path(repository.canonical_root)
        with self._lock_for(repository):
            side_effect_started = False
            try:
                repository = self._require_active_repository(repository.id)
                self._require_expected(
                    repository.version,
                    request.expected_version,
                    "repository",
                )
                records_by_path = {
                    item.path: item for item in self.records.list_worktrees(repository.id)
                }
                candidates: list[GitWorktreeView] = []
                retained_paths: list[str] = []
                first_snapshot = self._physical_worktrees(root)
                for item in first_snapshot:
                    raw_path = item.get("worktree")
                    if "prunable" not in item or not isinstance(raw_path, str):
                        continue
                    record = self._terminal_record_for_prunable_entry(
                        repository,
                        records_by_path,
                        item,
                    )
                    if record is None:
                        retained_paths.append(raw_path)
                    else:
                        candidates.append(record)
                pruned_ids: list[str] = []
                # `git worktree prune` is repository-global. If any candidate lacks an
                # exact terminal record, retain every candidate instead of allowing Git
                # to remove unknown administrative evidence as a side effect.
                if candidates and not retained_paths:
                    second_snapshot = self._physical_worktrees(root)
                    second_prunable = [item for item in second_snapshot if "prunable" in item]
                    second_candidates = [
                        self._terminal_record_for_prunable_entry(
                            repository,
                            records_by_path,
                            item,
                        )
                        for item in second_prunable
                    ]
                    if any(record is None for record in second_candidates) or sorted(
                        record.id for record in candidates
                    ) != sorted(record.id for record in second_candidates if record is not None):
                        retained_paths.extend(
                            str(item.get("worktree"))
                            for item in second_prunable
                            if isinstance(item.get("worktree"), str)
                        )
                        candidates = []
                if candidates and not retained_paths:
                    side_effect_started = True
                    self._run_ok(
                        root,
                        ["worktree", "prune", "--expire=now", "--verbose"],
                        read_only=False,
                    )
                    remaining = {
                        str(item["worktree"])
                        for item in self._physical_worktrees(root)
                        if "prunable" in item and isinstance(item.get("worktree"), str)
                    }
                    for record in candidates:
                        if record.path in remaining:
                            raise Conflict("Git retained an approved stale worktree entry")
                        pruned_ids.append(record.id)
                elif candidates:
                    retained_paths.extend(record.path for record in candidates)
                result = GitWorktreePruneResult(
                    repository_id=repository.id,
                    operation_id=operation.id,
                    pruned_worktree_ids=sorted(pruned_ids),
                    retained_paths=sorted(set(retained_paths)),
                )
                self.records.complete_operation(operation.id, result.model_dump(mode="json"))
                self._emit(
                    "git.worktree_pruned",
                    repository=repository,
                    actor=actor,
                    aggregate_type="git_repository",
                    aggregate_id=repository.id,
                    payload=result.model_dump(mode="json"),
                )
                return result
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id,
                    str(exc),
                    recovery_required=side_effect_started,
                )
                raise

    def _locked_commit_checkout(
        self,
        worktree_id: str,
        worktree_hint: GitWorktreeView,
        repository_hint: GitRepositoryView,
        *,
        expected_version: int,
        actor: GitActor,
    ) -> tuple[GitWorktreeView, GitRepositoryView, Path, str, int]:
        """Reload and bind exact commit authority while its repository is locked."""

        worktree = self.records.get_worktree(worktree_id)
        if (
            worktree.repository_id != worktree_hint.repository_id
            or worktree.workspace_id != worktree_hint.workspace_id
            or worktree.path != worktree_hint.path
            or worktree.branch != worktree_hint.branch
            or worktree.writable != worktree_hint.writable
        ):
            raise Conflict("commit worktree binding changed before Git mutation")
        repository = self._require_active_repository(worktree.repository_id)
        if (
            repository.id != repository_hint.id
            or repository.workspace_id != repository_hint.workspace_id
            or Path(repository.canonical_root).resolve()
            != Path(repository_hint.canonical_root).resolve()
            or Path(repository.common_git_dir).resolve()
            != Path(repository_hint.common_git_dir).resolve()
        ):
            raise Conflict("commit repository lock identity changed")
        self._authorize_worktree_actor(actor, worktree)
        if not worktree.writable or actor.role is GitActorRole.REVIEWER:
            raise PolicyDenied("read-only worktrees cannot commit")
        if worktree.state is not GitWorktreeState.ACTIVE:
            raise Conflict(f"worktree is {worktree.state.value}, not active")
        version = self._require_expected(
            worktree.version,
            expected_version,
            "worktree",
        )
        path = self._managed_existing_worktree_path(worktree.path)
        layout = self._layout(repository, root=path)
        if (
            layout.primary
            or worktree.branch == repository.default_branch
            or path == Path(repository.canonical_root).resolve()
        ):
            raise PolicyDenied("agents cannot commit through the protected main worktree")
        self._require_worktree_marker(repository, worktree, layout.git_dir)
        physical = self._exact_physical_worktree_entry(repository, worktree, path)
        if "locked" in physical:
            raise Conflict("active worktree is physically locked")
        head = self._head(path)
        if head is None or head != worktree.current_commit or self._branch(path) != worktree.branch:
            raise Conflict("worktree identity or exact HEAD changed before commit")
        return worktree, repository, path, head, version

    def commit_worktree(
        self,
        worktree_id: str,
        request: GitCommitRequest,
        *,
        actor: GitActor,
    ) -> GitCommitResult:
        worktree = self.records.get_worktree(worktree_id)
        self._authorize_worktree_actor(actor, worktree)
        if not worktree.writable or actor.role is GitActorRole.REVIEWER:
            raise PolicyDenied("read-only worktrees cannot commit")
        if worktree.state is not GitWorktreeState.ACTIVE:
            raise Conflict(f"worktree is {worktree.state.value}, not active")
        repository = self._require_active_repository(worktree.repository_id)
        if worktree.branch == repository.default_branch or Path(worktree.path) == Path(
            repository.canonical_root
        ):
            raise PolicyDenied("agents cannot commit through the protected main worktree")
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            operation="commit_worktree",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "worktree_id")
            if result_id:
                current = self.records.get_worktree(result_id)
                return GitCommitResult(
                    worktree=current,
                    parent_commit=str(operation.result["parent_commit"]),
                    commit=str(operation.result["commit"]),
                    trailers=dict(operation.result.get("trailers", {})),
                )
        with self._lock_for(repository):
            side_effect_started = False
            try:
                worktree, repository, path, parent, version = self._locked_commit_checkout(
                    worktree.id,
                    worktree,
                    repository,
                    expected_version=request.expected_version,
                    actor=actor,
                )
                if request.expected_parent and parent != self._resolve_commit(
                    path, request.expected_parent
                ):
                    raise Conflict("worktree parent does not match expected_parent")
                unmerged = self._unmerged_paths(path)
                if unmerged:
                    raise Conflict(
                        "ordinary agent commits cannot consume unresolved integration state"
                    )
                normalized_paths: list[str] = []
                for item in request.paths:
                    normalized = Path(item)
                    if (
                        normalized.is_absolute()
                        or not normalized.parts
                        or any(part in {"..", ".git"} for part in normalized.parts)
                    ):
                        raise PolicyDenied("commit paths must remain inside the assigned worktree")
                    WorkspaceManager.resolve_under(path, normalized)
                    normalized_paths.append(normalized.as_posix())
                add_argv = (
                    ["add", "-A", "--", *normalized_paths]
                    if normalized_paths
                    else ["add", "-A", "--"]
                )
                (
                    rechecked_worktree,
                    rechecked_repository,
                    rechecked_path,
                    rechecked_parent,
                    rechecked_version,
                ) = self._locked_commit_checkout(
                    worktree.id,
                    worktree,
                    repository,
                    expected_version=request.expected_version,
                    actor=actor,
                )
                if (
                    rechecked_path != path
                    or rechecked_parent != parent
                    or rechecked_version != version
                ):
                    raise Conflict("commit authority changed before Git mutation")
                worktree = rechecked_worktree
                repository = rechecked_repository
                path = rechecked_path
                side_effect_started = True
                self._run_ok(path, add_argv, read_only=False)
                trailers = {
                    "Punty-Run": worktree.run_id or actor.run_id or "unscoped",
                    "Punty-Agent": worktree.agent_instance_id
                    or actor.agent_instance_id
                    or actor.actor_id,
                    "Punty-Task": worktree.task_id or actor.task_id or "unscoped",
                    "Punty-Worktree": worktree.id,
                    "Punty-Evidence": ",".join(request.evidence_refs) or "none",
                }
                commit_argv = [
                    "-c",
                    "user.name=Punty",
                    "-c",
                    "user.email=punty@localhost",
                    "commit",
                    "--no-verify",
                    "--no-gpg-sign",
                    "--cleanup=verbatim",
                    "-m",
                    request.subject,
                ]
                if request.body:
                    commit_argv.extend(["-m", request.body])
                commit_argv.extend(
                    ["-m", "\n".join(f"{key}: {value}" for key, value in trailers.items())]
                )
                self._run_ok(path, commit_argv, read_only=False)
                commit = self._head(path)
                if commit is None or commit == parent:
                    raise Conflict("Git commit did not create a new immutable commit")
                with self.store.unit_of_work():
                    updated = self.records.update_worktree(
                        worktree.id,
                        expected_version=version,
                        current_commit=commit,
                        state=GitWorktreeState.ACTIVE,
                        lease_expires_at=worktree.lease_expires_at,
                        lock_reason=None,
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=GitCleanupState.NONE,
                    )
                    result_payload = {
                        "worktree_id": updated.id,
                        "parent_commit": parent,
                        "commit": commit,
                        "trailers": trailers,
                    }
                    self.records.complete_operation(operation.id, result_payload)
                    self._emit(
                        "git.commit_created",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_worktree",
                        aggregate_id=updated.id,
                        run_id=updated.run_id,
                        task_id=updated.task_id,
                        agent_instance_id=updated.agent_instance_id,
                        payload=result_payload,
                    )
                return GitCommitResult(
                    worktree=updated,
                    parent_commit=parent,
                    commit=commit,
                    trailers=trailers,
                )
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id, str(exc), recovery_required=side_effect_started
                )
                raise

    @classmethod
    def _physical_worktrees(cls, root: Path) -> list[dict[str, str | bool]]:
        result = cls._run_ok(root, ["worktree", "list", "--porcelain", "-z"], read_only=True)
        records: list[dict[str, str | bool]] = []
        current: dict[str, str | bool] = {}
        for item in result.stdout.split("\x00"):
            if not item:
                if current:
                    records.append(current)
                    current = {}
                continue
            key, _, value = item.partition(" ")
            current[key] = value if value else True
        if current:
            records.append(current)
        return records

    def _integration_worktree(self, integration: GitIntegrationView) -> GitWorktreeView:
        identifier = integration.conflict_refs.get("worktree_id")
        if not isinstance(identifier, str):
            raise Conflict("integration has no persisted worktree identity")
        return self.records.get_worktree(identifier)

    def _locked_integration_checkout(
        self,
        integration_id: str,
        repository_hint: GitRepositoryView,
        *,
        expected_version: int | None,
        allowed_integration_states: set[GitIntegrationState],
        allowed_worktree_states: set[GitWorktreeState],
        operation: str,
        invalid_state_message: str | None = None,
        invalid_state_is_policy_denied: bool = False,
    ) -> tuple[GitIntegrationView, GitRepositoryView, GitWorktreeView, Path, str]:
        """Reload and bind exact integration authority while its repository is locked."""

        integration = self.records.get_integration(integration_id)
        if integration.repository_id != repository_hint.id:
            raise Conflict(f"{operation} integration repository identity changed")
        repository = self._require_active_repository(integration.repository_id)
        if (
            Path(repository.common_git_dir).resolve()
            != Path(repository_hint.common_git_dir).resolve()
        ):
            raise Conflict(f"{operation} repository lock identity changed")
        if integration.workspace_id != repository.workspace_id:
            raise Conflict(f"{operation} integration workspace binding changed")
        self._require_expected(integration.version, expected_version, "integration")
        if integration.state not in allowed_integration_states:
            allowed = ", ".join(sorted(state.value for state in allowed_integration_states))
            detail = invalid_state_message or (
                f"{operation} requires integration state {allowed}; "
                f"current state is {integration.state.value}"
            )
            if invalid_state_is_policy_denied:
                raise PolicyDenied(detail)
            raise Conflict(detail)

        worktree = self._integration_worktree(integration)
        if (
            worktree.repository_id != repository.id
            or worktree.workspace_id != repository.workspace_id
        ):
            raise Conflict(f"{operation} integration worktree binding changed")
        if worktree.state not in allowed_worktree_states:
            allowed = ", ".join(sorted(state.value for state in allowed_worktree_states))
            raise Conflict(
                f"{operation} requires worktree state {allowed}; "
                f"current state is {worktree.state.value}"
            )
        path = self._managed_existing_worktree_path(worktree.path)
        layout = self._layout(repository, root=path)
        if layout.primary:
            raise PolicyDenied(f"{operation} requires a linked integration worktree")
        self._require_worktree_marker(repository, worktree, layout.git_dir)
        self._exact_physical_worktree_entry(repository, worktree, path)
        head = self._head(path)
        if (
            head is None
            or head != worktree.current_commit
            or head != integration.integrated_commit
            or self._branch(path) != worktree.branch
            or self._branch_tip(Path(repository.canonical_root), worktree.branch) != head
        ):
            raise Conflict(f"{operation} integration worktree identity or exact HEAD changed")
        return integration, repository, worktree, path, head

    def _require_locked_records_unchanged(
        self,
        integration: GitIntegrationView,
        repository: GitRepositoryView,
        worktree: GitWorktreeView,
        *,
        operation: str,
    ) -> None:
        """Reject external record changes instead of adopting a newer row version."""

        current_integration = self.records.get_integration(integration.id)
        current_repository = self.records.get_repository(repository.id)
        current_worktree = self.records.get_worktree(worktree.id)
        if current_integration.version != integration.version:
            raise Conflict(f"{operation} integration changed before Git mutation")
        if current_repository.version != repository.version:
            raise Conflict(f"{operation} repository changed before Git mutation")
        if current_worktree.version != worktree.version:
            raise Conflict(f"{operation} worktree changed before Git mutation")

    def _merge_remaining(
        self,
        integration: GitIntegrationView,
        worktree: GitWorktreeView,
        *,
        actor: GitActor,
    ) -> GitIntegrationView:
        path = Path(worktree.path)
        source_refs = [dict(item) for item in integration.source_refs]
        completed = list(integration.conflict_refs.get("completed_commits", []))
        for item in source_refs:
            commit = str(item["commit"])
            if commit in completed:
                item["state"] = "integrated"
                continue
            result = self._run(
                path,
                [
                    "-c",
                    "user.name=Punty Integration",
                    "-c",
                    "user.email=punty@localhost",
                    "merge",
                    "--no-ff",
                    "--no-commit",
                    "--no-verify",
                    commit,
                ],
                read_only=False,
            )
            unmerged = self._unmerged_paths(path)
            if result.exit_code != 0:
                if unmerged:
                    item["state"] = "conflicted"
                    conflict_refs = {
                        "worktree_id": worktree.id,
                        "current_source": commit,
                        "paths": unmerged,
                        "completed_commits": completed,
                    }
                    updated = self.records.update_integration(
                        integration.id,
                        expected_version=integration.version,
                        source_refs=source_refs,
                        merge_order=integration.merge_order,
                        state=GitIntegrationState.CONFLICTED,
                        conflict_refs=conflict_refs,
                        evidence_refs=integration.evidence_refs,
                        integrated_commit=self._head(path),
                        gate_result={},
                        promotion_target=None,
                        promotion_commit=None,
                    )
                    self.records.update_worktree(
                        worktree.id,
                        expected_version=worktree.version,
                        current_commit=self._head(path) or worktree.current_commit,
                        state=GitWorktreeState.RETAINED,
                        lease_expires_at=worktree.lease_expires_at,
                        lock_reason="integration conflict retained",
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=GitCleanupState.UNMERGED,
                    )
                    self._emit(
                        "git.integration_conflicted",
                        repository=self.records.get_repository(integration.repository_id),
                        actor=actor,
                        aggregate_type="git_integration",
                        aggregate_id=integration.id,
                        payload={
                            "integration_id": integration.id,
                            "worktree_id": worktree.id,
                            "source_commit": commit,
                            "conflict_paths": unmerged,
                            "retained": True,
                        },
                    )
                    return updated
                raise _safe_error(result, path)
            merge_head = self._run(
                path,
                ["rev-parse", "--verify", "--end-of-options", "MERGE_HEAD^{commit}"],
                read_only=True,
            )
            if merge_head.exit_code == 0:
                self._run_ok(
                    path,
                    [
                        "-c",
                        "user.name=Punty Integration",
                        "-c",
                        "user.email=punty@localhost",
                        "commit",
                        "--no-verify",
                        "--no-gpg-sign",
                        "--cleanup=verbatim",
                        "-m",
                        f"Integrate {commit[:12]}",
                        "-m",
                        "\n".join(
                            (
                                f"Punty-Integration: {integration.id}",
                                f"Punty-Run: {integration.run_id or 'unscoped'}",
                                f"Punty-Source: {commit}",
                            )
                        ),
                    ],
                    read_only=False,
                )
            completed.append(commit)
            item["state"] = "integrated"
            integration = self.records.update_integration(
                integration.id,
                expected_version=integration.version,
                source_refs=source_refs,
                merge_order=integration.merge_order,
                state=GitIntegrationState.INTEGRATING,
                conflict_refs={"worktree_id": worktree.id, "completed_commits": completed},
                evidence_refs=integration.evidence_refs,
                integrated_commit=self._head(path),
                gate_result={},
                promotion_target=None,
                promotion_commit=None,
            )
            worktree = self.records.update_worktree(
                worktree.id,
                expected_version=worktree.version,
                current_commit=self._head(path) or worktree.current_commit,
                state=GitWorktreeState.ACTIVE,
                lease_expires_at=worktree.lease_expires_at,
                lock_reason=None,
                sandbox_ref=worktree.sandbox_ref,
                cleanup_state=GitCleanupState.NONE,
            )
        integrated_commit = self._head(path)
        assert integrated_commit is not None
        updated = self.records.update_integration(
            integration.id,
            expected_version=integration.version,
            source_refs=source_refs,
            merge_order=integration.merge_order,
            state=GitIntegrationState.READY,
            conflict_refs={"worktree_id": worktree.id, "completed_commits": completed},
            evidence_refs=integration.evidence_refs,
            integrated_commit=integrated_commit,
            gate_result={},
            promotion_target=None,
            promotion_commit=None,
        )
        self._emit(
            "git.integration_completed",
            repository=self.records.get_repository(integration.repository_id),
            actor=actor,
            aggregate_type="git_integration",
            aggregate_id=integration.id,
            payload={
                "integration_id": integration.id,
                "worktree_id": worktree.id,
                "integrated_commit": integrated_commit,
                "merge_order": integration.merge_order,
            },
        )
        return updated

    def create_integration(
        self,
        repository_id: str,
        request: GitIntegrationCreateRequest,
        *,
        actor: GitActor,
    ) -> GitIntegrationView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.INTEGRATION_OWNER)
        repository = self._require_active_repository(repository_id)
        root = Path(repository.canonical_root)
        # Live HEAD, never ``repository.head_commit`` — see ``allocate_worktree``.
        base = self._resolve_commit(root, request.base_commit or "HEAD")
        source_refs = [
            {
                "requested_ref": reference,
                "commit": self._resolve_commit(root, reference),
                "state": "pending",
            }
            for reference in request.source_refs
        ]
        merge_order = [str(item["commit"]) for item in source_refs]
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            operation="create_integration",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "integration_id")
            if result_id:
                return self.records.get_integration(result_id)
        integration_id = new_id("integration")
        branch = _validate_branch(f"ah/integration/{_short(request.run_id, integration_id[-10:])}")
        path = self._safe_worktree_path(
            repository.workspace_id, request.run_id or "unscoped", "integration", integration_id
        )
        worktree_id = new_id("worktree")
        integration = self.records.create_integration(
            integration_id=integration_id,
            repository_id=repository.id,
            workspace_id=repository.workspace_id,
            run_id=request.run_id,
            base_commit=base,
            source_refs=source_refs,
            merge_order=merge_order,
            state=GitIntegrationState.PREPARING,
            conflict_refs={"worktree_id": worktree_id, "completed_commits": []},
            evidence_refs=request.evidence_refs,
            integrated_commit=None,
            gate_result={},
            promotion_target=None,
            promotion_commit=None,
        )
        worktree = self.records.create_worktree(
            worktree_id=worktree_id,
            repository_id=repository.id,
            workspace_id=repository.workspace_id,
            run_id=request.run_id,
            agent_instance_id=None,
            task_id=None,
            path=str(path),
            branch=branch,
            base_commit=base,
            current_commit=base,
            state=GitWorktreeState.ALLOCATING,
            writable=True,
            lease_expires_at=None,
            lock_reason="integration owner only",
            sandbox_ref=None,
            cleanup_state=GitCleanupState.RETAINED,
        )
        with self._lock_for(repository):
            side_effect_started = False
            try:
                side_effect_started = True
                self._run_ok(
                    root,
                    ["worktree", "add", "--no-track", "-b", branch, str(path), base],
                    read_only=False,
                )
                layout = self._layout(repository, root=path)
                if layout.primary or self._branch(path) != branch or self._head(path) != base:
                    raise Conflict("integration worktree identity did not match its allocation")
                self._write_worktree_marker(repository, worktree, layout)
                worktree = self.records.update_worktree(
                    worktree.id,
                    expected_version=worktree.version,
                    current_commit=base,
                    state=GitWorktreeState.ACTIVE,
                    lease_expires_at=None,
                    lock_reason="integration owner only",
                    sandbox_ref=None,
                    cleanup_state=GitCleanupState.RETAINED,
                )
                integration = self.records.update_integration(
                    integration.id,
                    expected_version=integration.version,
                    source_refs=integration.source_refs,
                    merge_order=integration.merge_order,
                    state=GitIntegrationState.INTEGRATING,
                    conflict_refs=integration.conflict_refs,
                    evidence_refs=integration.evidence_refs,
                    integrated_commit=base,
                    gate_result={},
                    promotion_target=None,
                    promotion_commit=None,
                )
                self._emit(
                    "git.integration_started",
                    repository=repository,
                    actor=actor,
                    aggregate_type="git_integration",
                    aggregate_id=integration.id,
                    run_id=integration.run_id,
                    payload={
                        "integration_id": integration.id,
                        "worktree_id": worktree.id,
                        "base_commit": base,
                        "merge_order": merge_order,
                    },
                )
                integration = self._merge_remaining(integration, worktree, actor=actor)
                self.records.complete_operation(
                    operation.id,
                    {"integration_id": integration.id, "state": integration.state.value},
                )
                return integration
            except BaseException as exc:
                self.records.fail_operation(
                    operation.id, str(exc), recovery_required=side_effect_started
                )
                raise

    def get_integration(self, integration_id: str) -> GitIntegrationView:
        integration = self.records.get_integration(integration_id)
        require_trusted_workspace(
            self.store,
            integration.workspace_id,
            operation="Git integration projection",
        )
        return integration

    def list_integrations(self, repository_id: str) -> list[GitIntegrationView]:
        repository = self.records.get_repository(repository_id)
        require_trusted_workspace(
            self.store,
            repository.workspace_id,
            operation="Git integration projection",
        )
        return self.records.list_integrations(repository_id)

    def continue_integration(
        self,
        integration_id: str,
        request: GitIntegrationContinueRequest,
        *,
        actor: GitActor,
    ) -> GitIntegrationView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.INTEGRATION_OWNER)
        integration_hint = self.records.get_integration(integration_id)
        repository_hint = self._require_active_repository(integration_hint.repository_id)
        with self._lock_for(repository_hint):
            operation = None
            operation_created = False
            side_effect_started = False
            try:
                integration, repository, worktree, path, expected_head = (
                    self._locked_integration_checkout(
                        integration_id,
                        repository_hint,
                        expected_version=request.expected_version,
                        allowed_integration_states={GitIntegrationState.CONFLICTED},
                        allowed_worktree_states={GitWorktreeState.RETAINED},
                        operation="continue integration",
                        invalid_state_message="only a conflicted integration can continue",
                    )
                )
                if worktree.cleanup_state is not GitCleanupState.UNMERGED:
                    raise Conflict("continue integration requires retained conflict state")
                physical = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    path,
                )
                if "locked" in physical:
                    raise Conflict("conflicted integration worktree is physically locked")
                source_value = integration.conflict_refs.get("current_source")
                if not isinstance(source_value, str):
                    raise Conflict("conflicted integration has no exact current source")
                source = _validate_commit(source_value)
                if not any(item.get("commit") == source for item in integration.source_refs):
                    raise Conflict("conflicted integration source is not in its immutable plan")
                operation, created = self.records.begin_operation(
                    repository_id=repository.id,
                    worktree_id=worktree.id,
                    integration_id=integration.id,
                    operation="continue_integration",
                    idempotency_key=request.idempotency_key,
                    request=self._repository_request(request),
                )
                operation_created = created
                if not created:
                    result_id = self._operation_result(operation, "integration_id")
                    if result_id:
                        return self.records.get_integration(result_id)
                self._require_locked_records_unchanged(
                    integration,
                    repository,
                    worktree,
                    operation="continue integration",
                )
                if self._head(path) != expected_head or self._branch(path) != worktree.branch:
                    raise Conflict("integration HEAD changed before conflict continuation")
                side_effect_started = True
                self._run_ok(path, ["add", "-A", "--"], read_only=False)
                unresolved = self._unmerged_paths(path)
                if unresolved:
                    raise Conflict("integration still contains unresolved conflict paths")
                if self._head(path) != expected_head or self._branch(path) != worktree.branch:
                    raise Conflict("integration HEAD changed before resolution commit")
                self._run_ok(
                    path,
                    [
                        "-c",
                        "user.name=Punty Integration",
                        "-c",
                        "user.email=punty@localhost",
                        "commit",
                        "--no-verify",
                        "--no-gpg-sign",
                        "--cleanup=verbatim",
                        "-m",
                        request.message,
                        "-m",
                        "\n".join(
                            (
                                f"Punty-Integration: {integration.id}",
                                f"Punty-Run: {integration.run_id or 'unscoped'}",
                                f"Punty-Source: {source}",
                            )
                        ),
                    ],
                    read_only=False,
                )
                completed = list(integration.conflict_refs.get("completed_commits", []))
                completed.append(source)
                source_refs = [dict(item) for item in integration.source_refs]
                for item in source_refs:
                    if item.get("commit") == source:
                        item["state"] = "integrated"
                resolved_head = self._head(path)
                if resolved_head is None or self._branch(path) != worktree.branch:
                    raise Conflict("resolution commit did not preserve integration identity")
                with self.store.unit_of_work():
                    integration = self.records.update_integration(
                        integration.id,
                        expected_version=integration.version,
                        source_refs=source_refs,
                        merge_order=integration.merge_order,
                        state=GitIntegrationState.INTEGRATING,
                        conflict_refs={
                            "worktree_id": worktree.id,
                            "completed_commits": completed,
                        },
                        evidence_refs=[*integration.evidence_refs, *request.evidence_refs],
                        integrated_commit=resolved_head,
                        gate_result={},
                        promotion_target=None,
                        promotion_commit=None,
                    )
                    worktree = self.records.update_worktree(
                        worktree.id,
                        expected_version=worktree.version,
                        current_commit=resolved_head,
                        state=GitWorktreeState.ACTIVE,
                        lease_expires_at=worktree.lease_expires_at,
                        lock_reason="integration owner only",
                        sandbox_ref=None,
                        cleanup_state=GitCleanupState.RETAINED,
                    )
                integration = self._merge_remaining(integration, worktree, actor=actor)
                self.records.complete_operation(
                    operation.id,
                    {"integration_id": integration.id, "state": integration.state.value},
                )
                return integration
            except BaseException as exc:
                if operation is not None and operation_created:
                    self.records.fail_operation(
                        operation.id,
                        str(exc),
                        recovery_required=side_effect_started,
                    )
                raise

    def abort_integration(
        self,
        integration_id: str,
        request: GitIntegrationAbortRequest,
        *,
        actor: GitActor,
    ) -> GitIntegrationView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.INTEGRATION_OWNER)
        integration_hint = self.records.get_integration(integration_id)
        repository_hint = self._require_active_repository(integration_hint.repository_id)
        with self._lock_for(repository_hint):
            operation = None
            operation_created = False
            side_effect_started = False
            try:
                integration, repository, worktree, path, expected_head = (
                    self._locked_integration_checkout(
                        integration_id,
                        repository_hint,
                        expected_version=request.expected_version,
                        allowed_integration_states={
                            GitIntegrationState.PREPARING,
                            GitIntegrationState.INTEGRATING,
                            GitIntegrationState.CONFLICTED,
                            GitIntegrationState.READY,
                            GitIntegrationState.VERIFIED,
                            GitIntegrationState.BLOCKED,
                        },
                        allowed_worktree_states={
                            GitWorktreeState.ACTIVE,
                            GitWorktreeState.RETAINED,
                        },
                        operation="abort integration",
                    )
                )
                operation, created = self.records.begin_operation(
                    repository_id=repository.id,
                    worktree_id=worktree.id,
                    integration_id=integration.id,
                    operation="abort_integration",
                    idempotency_key=request.idempotency_key,
                    request=self._repository_request(request),
                )
                operation_created = created
                if not created:
                    result_id = self._operation_result(operation, "integration_id")
                    if result_id:
                        return self.records.get_integration(result_id)
                self._require_locked_records_unchanged(
                    integration,
                    repository,
                    worktree,
                    operation="abort integration",
                )
                physical = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    path,
                )
                if self._head(path) != expected_head or self._branch(path) != worktree.branch:
                    raise Conflict("integration HEAD changed before abort retention")
                # Logical abort only. `git merge --abort` is deliberately not used because it
                # can discard resolution work; the worktree and conflict/index are retained.
                if "locked" not in physical:
                    side_effect_started = True
                    self._run_ok(
                        Path(repository.canonical_root),
                        [
                            "worktree",
                            "lock",
                            "--reason",
                            f"aborted integration retained: {request.reason}",
                            worktree.path,
                        ],
                        read_only=False,
                    )
                if self._head(path) != expected_head or self._branch(path) != worktree.branch:
                    raise Conflict("integration HEAD changed during abort retention")
                conflict_refs = {
                    **integration.conflict_refs,
                    "aborted_reason": request.reason,
                    "retained": True,
                }
                cleanup = (
                    GitCleanupState.UNMERGED
                    if self._unmerged_paths(path)
                    else GitCleanupState.RETAINED
                )
                with self.store.unit_of_work():
                    updated = self.records.update_integration(
                        integration.id,
                        expected_version=integration.version,
                        source_refs=integration.source_refs,
                        merge_order=integration.merge_order,
                        state=GitIntegrationState.ABORTED,
                        conflict_refs=conflict_refs,
                        evidence_refs=integration.evidence_refs,
                        integrated_commit=expected_head,
                        gate_result=integration.gate_result,
                        promotion_target=None,
                        promotion_commit=None,
                    )
                    self.records.update_worktree(
                        worktree.id,
                        expected_version=worktree.version,
                        current_commit=expected_head,
                        state=GitWorktreeState.RETAINED,
                        lease_expires_at=None,
                        lock_reason=f"aborted integration retained: {request.reason}",
                        sandbox_ref=None,
                        cleanup_state=cleanup,
                    )
                    self.records.complete_operation(
                        operation.id,
                        {"integration_id": updated.id},
                    )
                    self._emit(
                        "git.integration_aborted",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_integration",
                        aggregate_id=updated.id,
                        payload={
                            "integration_id": updated.id,
                            "worktree_id": worktree.id,
                            "reason": request.reason,
                            "retained": True,
                        },
                    )
                return updated
            except BaseException as exc:
                if operation is not None and operation_created:
                    self.records.fail_operation(
                        operation.id,
                        str(exc),
                        recovery_required=side_effect_started,
                    )
                raise

    def verify_integration(
        self,
        integration_id: str,
        request: GitIntegrationVerifyRequest,
        *,
        actor: GitActor,
    ) -> GitIntegrationView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.INTEGRATION_OWNER)
        integration = self.records.get_integration(integration_id)
        if integration.state is not GitIntegrationState.READY:
            raise Conflict("integration must be ready before exact-commit verification")
        repository = self._require_active_repository(integration.repository_id)
        worktree = self._integration_worktree(integration)
        expected = _validate_commit(request.expected_commit)
        if expected != integration.integrated_commit:
            raise Conflict("verification commit does not match the integrated commit")
        operation, created = self.records.begin_operation(
            repository_id=repository.id,
            worktree_id=worktree.id,
            integration_id=integration.id,
            operation="verify_integration",
            idempotency_key=request.idempotency_key,
            request=self._repository_request(request),
        )
        if not created:
            result_id = self._operation_result(operation, "integration_id")
            if result_id:
                return self.records.get_integration(result_id)
        with self._lock_for(repository):
            try:
                self._require_role(
                    actor,
                    GitActorRole.OPERATOR,
                    GitActorRole.INTEGRATION_OWNER,
                )
                integration, repository, worktree, path, head = self._locked_integration_checkout(
                    integration.id,
                    repository,
                    expected_version=request.expected_version,
                    allowed_integration_states={GitIntegrationState.READY},
                    allowed_worktree_states={GitWorktreeState.ACTIVE},
                    operation="verification",
                )
                if expected != integration.integrated_commit or expected != head:
                    raise Conflict("verification commit does not match the integrated commit")
                physical = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    path,
                )
                if "locked" in physical or not self._is_clean(path):
                    raise Conflict(
                        "integration worktree is not an unlocked clean checkout of the exact commit"
                    )
                verification = self.verifier.verify(
                    repository_id=repository.id,
                    integration_id=integration.id,
                    worktree_path=path,
                    commit=expected,
                    evidence_refs=[*integration.evidence_refs, *request.evidence_refs],
                )
                self._require_locked_records_unchanged(
                    integration,
                    repository,
                    worktree,
                    operation="verification",
                )
                integration, repository, worktree, verified_path, verified_head = (
                    self._locked_integration_checkout(
                        integration.id,
                        repository,
                        expected_version=request.expected_version,
                        allowed_integration_states={GitIntegrationState.READY},
                        allowed_worktree_states={GitWorktreeState.ACTIVE},
                        operation="verification",
                    )
                )
                verified_physical = self._exact_physical_worktree_entry(
                    repository,
                    worktree,
                    verified_path,
                )
                if (
                    verified_head != expected
                    or "locked" in verified_physical
                    or not self._is_clean(verified_path)
                ):
                    raise Conflict("verification gate mutated the exact integration checkout")
                if verification.commit != expected:
                    raise Conflict("verification result references a different commit")
                gate_result = verification.model_dump(mode="json")
                with self.store.unit_of_work():
                    updated = self.records.update_integration(
                        integration.id,
                        expected_version=integration.version,
                        source_refs=integration.source_refs,
                        merge_order=integration.merge_order,
                        state=(
                            GitIntegrationState.VERIFIED
                            if verification.passed
                            else GitIntegrationState.READY
                        ),
                        conflict_refs=integration.conflict_refs,
                        evidence_refs=[*integration.evidence_refs, *request.evidence_refs],
                        integrated_commit=expected,
                        gate_result=gate_result,
                        promotion_target=None,
                        promotion_commit=None,
                    )
                    self.records.complete_operation(operation.id, {"integration_id": updated.id})
                    self._emit(
                        "git.integration_verified",
                        repository=repository,
                        actor=actor,
                        aggregate_type="git_integration",
                        aggregate_id=updated.id,
                        payload={
                            "integration_id": updated.id,
                            "commit": expected,
                            "passed": verification.passed,
                            "evidence_refs": verification.evidence_refs,
                        },
                    )
                return updated
            except BaseException as exc:
                self.records.fail_operation(operation.id, str(exc), recovery_required=False)
                raise

    def _main_worktree(self, repository: GitRepositoryView) -> Path:
        root = Path(repository.canonical_root)
        expected_ref = f"refs/heads/{repository.default_branch}"
        for item in self._physical_worktrees(root):
            if item.get("branch") == expected_ref and isinstance(item.get("worktree"), str):
                candidate = Path(str(item["worktree"])).resolve()
                self.workspace_manager.authorize_workspace_root(candidate)
                layout = self._layout(repository, root=candidate)
                if not layout.primary:
                    # The checked-out default branch may be linked, but promotion authority
                    # is reserved for the primary worktree to avoid hidden ownership changes.
                    continue
                return candidate
        raise Conflict("protected default branch is not checked out in the primary worktree")

    def promote_integration(
        self,
        integration_id: str,
        request: GitIntegrationPromoteRequest,
        *,
        actor: GitActor,
    ) -> GitIntegrationView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.INTEGRATION_OWNER)
        expected = _validate_commit(request.expected_commit)
        integration_hint = self.records.get_integration(integration_id)
        repository_hint = self._require_active_repository(integration_hint.repository_id)
        with self._lock_for(repository_hint):
            operation = None
            operation_created = False
            side_effect_started = False
            try:
                integration, repository, integration_worktree, source_path, source_head = (
                    self._locked_integration_checkout(
                        integration_id,
                        repository_hint,
                        expected_version=request.expected_version,
                        allowed_integration_states={GitIntegrationState.VERIFIED},
                        allowed_worktree_states={GitWorktreeState.ACTIVE},
                        operation="promote integration",
                        invalid_state_message=(
                            "only a successfully verified integration may be promoted"
                        ),
                        invalid_state_is_policy_denied=True,
                    )
                )
                target = request.target_branch or repository.default_branch
                _validate_branch(target)
                if target != repository.default_branch:
                    raise PolicyDenied("promotion target must be the protected default branch")
                if (
                    expected != source_head
                    or expected != integration.integrated_commit
                    or integration.gate_result.get("commit") != expected
                    or integration.gate_result.get("passed") is not True
                ):
                    raise Conflict(
                        "promotion does not reference the exact successfully gated commit"
                    )
                if integration_worktree.cleanup_state is not GitCleanupState.NONE:
                    raise Conflict("verified integration worktree cleanup state changed")
                source_physical = self._exact_physical_worktree_entry(
                    repository,
                    integration_worktree,
                    source_path,
                )
                if "locked" in source_physical:
                    raise Conflict("verified integration worktree is physically locked")
                operation, created = self.records.begin_operation(
                    repository_id=repository.id,
                    worktree_id=integration_worktree.id,
                    integration_id=integration.id,
                    operation="promote_integration",
                    idempotency_key=request.idempotency_key,
                    request=self._repository_request(request),
                )
                operation_created = created
                if not created:
                    result_id = self._operation_result(operation, "integration_id")
                    if result_id:
                        return self.records.get_integration(result_id)
                main_path = self._main_worktree(repository)
                if self._head(source_path) != expected or not self._is_clean(source_path):
                    raise Conflict("integration checkout changed after successful verification")
                if self._branch(main_path) != target or not self._is_clean(main_path):
                    raise Conflict("protected main worktree must be clean and on the target branch")
                old_head = self._head(main_path)
                if old_head is None:
                    raise Conflict("protected target branch has no commit")
                if repository.head_commit != old_head:
                    raise Conflict("protected target HEAD does not match its repository record")
                ancestry = self._run(
                    main_path,
                    ["merge-base", "--is-ancestor", old_head, expected],
                    read_only=True,
                )
                if ancestry.exit_code != 0:
                    raise Conflict("exact integration commit is not a fast-forward of the target")
                # Re-read every optimistic record and both exact checkouts immediately before
                # the ref-changing command. Never adopt a newer row version mid-operation.
                self._require_locked_records_unchanged(
                    integration,
                    repository,
                    integration_worktree,
                    operation="promote integration",
                )
                if (
                    self._head(source_path) != expected
                    or self._branch(source_path) != integration_worktree.branch
                    or not self._is_clean(source_path)
                ):
                    raise Conflict("integration HEAD changed before promotion")
                if (
                    self._head(main_path) != old_head
                    or self._branch(main_path) != target
                    or not self._is_clean(main_path)
                ):
                    raise Conflict("protected target changed before promotion")
                side_effect_started = True
                self._run_ok(
                    main_path,
                    ["merge", "--ff-only", "--no-edit", expected],
                    read_only=False,
                )
                if self._head(main_path) != expected:
                    raise Conflict("promotion did not leave the target at the exact gated commit")
                with self.store.unit_of_work():
                    updated_repository = self.records.update_repository(
                        repository.id,
                        expected_version=repository.version,
                        canonical_root=repository.canonical_root,
                        common_git_dir=repository.common_git_dir,
                        default_branch=repository.default_branch,
                        head_commit=expected,
                        remote_name=repository.remote_name,
                        remote_url=repository.remote_url,
                        remote_visibility=repository.remote_visibility,
                        trust_state=repository.trust_state,
                        status=repository.status,
                        provenance=repository.provenance,
                    )
                    updated = self.records.update_integration(
                        integration.id,
                        expected_version=integration.version,
                        source_refs=integration.source_refs,
                        merge_order=integration.merge_order,
                        state=GitIntegrationState.PROMOTED,
                        conflict_refs=integration.conflict_refs,
                        evidence_refs=integration.evidence_refs,
                        integrated_commit=expected,
                        gate_result=integration.gate_result,
                        promotion_target=target,
                        promotion_commit=expected,
                    )
                    self.records.complete_operation(
                        operation.id,
                        {
                            "integration_id": updated.id,
                            "target_branch": target,
                            "previous_commit": old_head,
                            "promotion_commit": expected,
                        },
                    )
                    self._emit(
                        "git.integration_promoted",
                        repository=updated_repository,
                        actor=actor,
                        aggregate_type="git_integration",
                        aggregate_id=updated.id,
                        payload={
                            "integration_id": updated.id,
                            "target_branch": target,
                            "previous_commit": old_head,
                            "promotion_commit": expected,
                            "gate_result": integration.gate_result,
                        },
                    )
                return updated
            except BaseException as exc:
                if operation is not None and operation_created:
                    self.records.fail_operation(
                        operation.id,
                        str(exc),
                        recovery_required=side_effect_started,
                    )
                raise

    def recover(self, repository_id: str, *, actor: GitActor) -> GitRecoveryView:
        self._require_role(actor, GitActorRole.OPERATOR, GitActorRole.SYSTEM)
        repository = self.records.get_repository(repository_id)
        require_active_trusted_workspace(
            self.store,
            repository.workspace_id,
            operation="Git workspace recovery",
        )
        if repository.trust_state is not GitTrustState.TRUSTED:
            raise PolicyDenied("Git repository is unavailable before workspace trust")
        self.workspace_manager.authorize_workspace_root(Path(repository.canonical_root))
        root = Path(repository.canonical_root)
        self._layout(repository)
        repaired: list[str] = []
        retained: list[str] = []
        missing: list[str] = []
        with self._lock_for(repository):
            physical = self._physical_worktrees(root)
            physical_paths = {
                str(Path(str(item["worktree"])).resolve())
                for item in physical
                if isinstance(item.get("worktree"), str)
            }
            records = self.records.list_worktrees(repository.id)
            recorded_paths = {str(Path(item.path).resolve()): item for item in records}
            for worktree in records:
                path = Path(worktree.path)
                canonical = str(path.resolve(strict=False))
                if worktree.state is GitWorktreeState.REMOVED:
                    # A terminal record intentionally outlives its filesystem path and
                    # possibly its branch. Restart reconciliation must not turn a
                    # completed cleanup back into a missing/repairable worktree.
                    if path.exists() or path.is_symlink():
                        self.records.update_worktree(
                            worktree.id,
                            expected_version=worktree.version,
                            current_commit=worktree.current_commit,
                            state=GitWorktreeState.BLOCKED,
                            lease_expires_at=None,
                            lock_reason="removed worktree path reappeared during recovery",
                            sandbox_ref=worktree.sandbox_ref,
                            cleanup_state=GitCleanupState.REPAIR_REQUIRED,
                        )
                        retained.append(worktree.id)
                    continue
                if not path.exists() or canonical not in physical_paths:
                    self.records.update_worktree(
                        worktree.id,
                        expected_version=worktree.version,
                        current_commit=worktree.current_commit,
                        state=GitWorktreeState.MISSING,
                        lease_expires_at=None,
                        lock_reason="worktree missing during recovery",
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=GitCleanupState.REPAIR_REQUIRED,
                    )
                    missing.append(worktree.id)
                    continue
                try:
                    managed_path = self._managed_existing_worktree_path(worktree.path)
                    if str(managed_path) != worktree.path:
                        raise PolicyDenied("worktree record path is not exact")
                    layout = self._layout(repository, root=managed_path)
                    if layout.primary:
                        raise PolicyDenied("protected primary worktree cannot be agent state")
                    head = self._head(managed_path)
                    if (
                        head != worktree.current_commit
                        or self._branch(managed_path) != worktree.branch
                    ):
                        raise Conflict("worktree branch or HEAD drifted from its record")
                    self._require_worktree_marker(
                        repository,
                        worktree,
                        layout.git_dir,
                    )
                    physical_entry = self._exact_physical_worktree_entry(
                        repository,
                        worktree,
                        managed_path,
                    )
                    unmerged = self._unmerged_paths(path)
                    clean = self._is_retention_clean(path)
                except (GitReadError, PolicyDenied, Conflict):
                    self.records.update_worktree(
                        worktree.id,
                        expected_version=worktree.version,
                        current_commit=worktree.current_commit,
                        state=GitWorktreeState.BLOCKED,
                        lease_expires_at=None,
                        lock_reason="unsafe metadata retained during recovery",
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=GitCleanupState.REPAIR_REQUIRED,
                    )
                    retained.append(worktree.id)
                    continue
                state = worktree.state
                cleanup = worktree.cleanup_state
                reason = worktree.lock_reason
                lease_expires_at = worktree.lease_expires_at
                physically_locked = "locked" in physical_entry
                if unmerged or not clean:
                    if not physically_locked:
                        self._run_ok(
                            root,
                            [
                                "worktree",
                                "lock",
                                "--reason",
                                "startup recovery retained material work",
                                worktree.path,
                            ],
                            read_only=False,
                        )
                    state = GitWorktreeState.RETAINED
                    cleanup = GitCleanupState.UNMERGED if unmerged else GitCleanupState.RETAINED
                    reason = (
                        "unmerged work retained during recovery"
                        if unmerged
                        else "dirty work retained during recovery"
                    )
                    lease_expires_at = None
                    retained.append(worktree.id)
                elif state is GitWorktreeState.ALLOCATING and not physically_locked:
                    state = GitWorktreeState.ACTIVE
                    cleanup = GitCleanupState.NONE
                    reason = None
                    repaired.append(worktree.id)
                elif state is GitWorktreeState.ALLOCATING:
                    state = GitWorktreeState.BLOCKED
                    cleanup = GitCleanupState.REPAIR_REQUIRED
                    reason = "allocating worktree lock state requires explicit repair"
                    lease_expires_at = None
                    retained.append(worktree.id)
                elif state in {GitWorktreeState.MISSING, GitWorktreeState.BLOCKED}:
                    state = GitWorktreeState.BLOCKED
                    cleanup = GitCleanupState.REPAIR_REQUIRED
                    reason = "explicit repair is required before reactivation"
                    lease_expires_at = None
                    retained.append(worktree.id)
                elif (state is GitWorktreeState.ACTIVE and physically_locked) or (
                    state
                    in {
                        GitWorktreeState.LOCKED,
                        GitWorktreeState.RELEASED,
                        GitWorktreeState.RETAINED,
                    }
                    and not physically_locked
                ):
                    state = GitWorktreeState.BLOCKED
                    cleanup = GitCleanupState.REPAIR_REQUIRED
                    reason = "physical lock state changed outside Git workspace authority"
                    lease_expires_at = None
                    retained.append(worktree.id)
                if (
                    state != worktree.state
                    or cleanup != worktree.cleanup_state
                    or reason != worktree.lock_reason
                    or lease_expires_at != worktree.lease_expires_at
                ):
                    self.records.update_worktree(
                        worktree.id,
                        expected_version=worktree.version,
                        current_commit=worktree.current_commit,
                        state=state,
                        lease_expires_at=lease_expires_at,
                        lock_reason=reason,
                        sandbox_ref=worktree.sandbox_ref,
                        cleanup_state=cleanup,
                    )
            orphan_paths = sorted(
                path
                for path in physical_paths - set(recorded_paths)
                if path != str(Path(repository.canonical_root).resolve())
            )
            recovered_operations: list[str] = []
            for operation in self.records.list_recoverable_operations(repository.id):
                self.records.fail_operation(
                    operation.id,
                    "startup recovery retained filesystem state for operator reconciliation",
                    recovery_required=True,
                )
                recovered_operations.append(operation.id)
            recovery = GitRecoveryView(
                repository_id=repository.id,
                repaired_worktree_ids=repaired,
                retained_worktree_ids=retained,
                missing_worktree_ids=missing,
                orphan_paths=orphan_paths,
                recovered_operation_ids=recovered_operations,
            )
            self._emit(
                "git.operation_recovered",
                repository=repository,
                actor=actor,
                aggregate_type="git_repository",
                aggregate_id=repository.id,
                payload=recovery.model_dump(mode="json"),
            )
            return recovery


__all__ = ["GitEventSink", "GitWorkspaceService"]
