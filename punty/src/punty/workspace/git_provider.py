"""Host-only provider and exact-commit verification boundaries.

Implementations own credentials and network access.  They return metadata and evidence
only; secret values are never accepted by or returned to the Git workspace service.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from punty.domain import StrictModel
from punty.errors import PolicyDenied
from punty.workspace.git_models import GitActor, GitRemoteVisibility, GitVerificationResult


class HostedRemote(StrictModel):
    provider: str
    name: str
    clone_url: str
    web_url: str | None = None
    visibility: GitRemoteVisibility
    evidence_ref: str


class PrivateRemoteProvider(Protocol):
    """Credential-isolated hosted repository provider."""

    def create_private_repository(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_name: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> HostedRemote: ...


class GitCredentialFetchResult(StrictModel):
    """Secret-free result returned by the host credential broker."""

    remote_name: str
    remote_endpoint: str
    refspec: str
    commit: str


class GitCredentialPushResult(StrictModel):
    """Secret-free result returned by the host credential broker."""

    remote_name: str
    remote_endpoint: str
    refspec: str
    commit: str


class HostGitCredentialBroker(Protocol):
    """Host-only network boundary whose implementation owns all Git credentials.

    The workspace authority supplies canonical local identity, exact refs, and the
    credential-free endpoint identity persisted at operator confirmation. It never
    supplies a credential-bearing URL or secret value; an implementation must resolve
    credentials from its own host credential helper or secrets service and echo the exact
    endpoint identity in its result. Implementations must use ``remote_endpoint`` as the
    literal destination under host-owned configuration with local repository configuration
    disabled; ``remote_name`` is an audited identity and must never select the destination.
    """

    def fetch(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_root: Path,
        remote_name: str,
        remote_endpoint: str,
        refspec: str,
        expected_commit: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> GitCredentialFetchResult: ...

    def push(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_root: Path,
        remote_name: str,
        remote_endpoint: str,
        refspec: str,
        expected_commit: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> GitCredentialPushResult: ...


class ExactCommitVerifier(Protocol):
    """Run a configured gate against one immutable commit checkout."""

    def verify(
        self,
        *,
        repository_id: str,
        integration_id: str,
        worktree_path: Path,
        commit: str,
        evidence_refs: list[str],
    ) -> GitVerificationResult: ...


class DisabledPrivateRemoteProvider:
    def create_private_repository(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_name: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> HostedRemote:
        del workspace_id, repository_id, repository_name, idempotency_key, actor
        raise PolicyDenied("hosted Git provider is not configured")


class DisabledHostGitCredentialBroker:
    """Fail-closed deployment default for network Git operations."""

    def fetch(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_root: Path,
        remote_name: str,
        remote_endpoint: str,
        refspec: str,
        expected_commit: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> GitCredentialFetchResult:
        del (
            workspace_id,
            repository_id,
            repository_root,
            remote_name,
            remote_endpoint,
            refspec,
            expected_commit,
            idempotency_key,
            actor,
        )
        raise PolicyDenied("host Git credential broker is not configured")

    def push(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_root: Path,
        remote_name: str,
        remote_endpoint: str,
        refspec: str,
        expected_commit: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> GitCredentialPushResult:
        del (
            workspace_id,
            repository_id,
            repository_root,
            remote_name,
            remote_endpoint,
            refspec,
            expected_commit,
            idempotency_key,
            actor,
        )
        raise PolicyDenied("host Git credential broker is not configured")


class DisabledExactCommitVerifier:
    def verify(
        self,
        *,
        repository_id: str,
        integration_id: str,
        worktree_path: Path,
        commit: str,
        evidence_refs: list[str],
    ) -> GitVerificationResult:
        del repository_id, integration_id, worktree_path, commit, evidence_refs
        raise PolicyDenied("exact-commit verification gate is not configured")


__all__ = [
    "DisabledExactCommitVerifier",
    "DisabledHostGitCredentialBroker",
    "DisabledPrivateRemoteProvider",
    "ExactCommitVerifier",
    "GitCredentialFetchResult",
    "GitCredentialPushResult",
    "HostGitCredentialBroker",
    "HostedRemote",
    "PrivateRemoteProvider",
]
