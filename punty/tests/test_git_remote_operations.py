from __future__ import annotations

import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from punty.api.routers.workspace_git import fetch_workspace_remote
from punty.app_state import AppState
from punty.domain import ProblemDetails
from punty.errors import Conflict, PolicyDenied
from punty.events.models import EventAppend
from punty.events.vocabulary import EventVocabulary
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitHostedRemoteCreateRequest,
    GitIntegrationState,
    GitRemoteConfigureRequest,
    GitRemoteFetchRequest,
    GitRemotePushRequest,
    GitRemoteVisibility,
    GitRepositoryCreateRequest,
    GitVerificationResult,
)
from punty.workspace.git_provider import (
    GitCredentialFetchResult,
    GitCredentialPushResult,
    HostedRemote,
)
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager

SECRET_SENTINEL = "GIT_BROKER_SECRET_SENTINEL_81e7"


def _git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )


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
        )


class FakeCredentialBroker:
    """Network-free broker double which keeps its credential private to the host object."""

    def __init__(self) -> None:
        self._credential = SECRET_SENTINEL
        self.fetch_calls: list[dict[str, Any]] = []
        self.push_calls: list[dict[str, Any]] = []
        self.fail_fetch = False
        self.result_endpoint_override: str | None = None
        self.delay_seconds = 0.0
        self.active_fetches = 0
        self.max_active_fetches = 0
        self._activity_lock = threading.Lock()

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
        call = {
            "workspace_id": workspace_id,
            "repository_id": repository_id,
            "repository_root": str(repository_root),
            "remote_name": remote_name,
            "remote_endpoint": remote_endpoint,
            "refspec": refspec,
            "expected_commit": expected_commit,
            "idempotency_key": idempotency_key,
            "actor": actor.model_dump(mode="json"),
        }
        self.fetch_calls.append(call)
        with self._activity_lock:
            self.active_fetches += 1
            self.max_active_fetches = max(self.max_active_fetches, self.active_fetches)
        try:
            if self.delay_seconds:
                time.sleep(self.delay_seconds)
            if self.fail_fetch:
                raise RuntimeError(f"broker failed with credential {self._credential}")
            tracking_ref = refspec.split(":", 1)[1]
            _git(repository_root, "update-ref", tracking_ref, expected_commit)
            return GitCredentialFetchResult(
                remote_name=remote_name,
                remote_endpoint=self.result_endpoint_override or remote_endpoint,
                refspec=refspec,
                commit=expected_commit,
            )
        finally:
            with self._activity_lock:
                self.active_fetches -= 1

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
        self.push_calls.append(
            {
                "workspace_id": workspace_id,
                "repository_id": repository_id,
                "repository_root": str(repository_root),
                "remote_name": remote_name,
                "remote_endpoint": remote_endpoint,
                "refspec": refspec,
                "expected_commit": expected_commit,
                "idempotency_key": idempotency_key,
                "actor": actor.model_dump(mode="json"),
            }
        )
        return GitCredentialPushResult(
            remote_name=remote_name,
            remote_endpoint=self.result_endpoint_override or remote_endpoint,
            refspec=refspec,
            commit=expected_commit,
        )


class RecordingPrivateRemoteProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def create_private_repository(
        self,
        *,
        workspace_id: str,
        repository_id: str,
        repository_name: str,
        idempotency_key: str,
        actor: GitActor,
    ) -> HostedRemote:
        self.calls.append(
            {
                "workspace_id": workspace_id,
                "repository_id": repository_id,
                "repository_name": repository_name,
                "idempotency_key": idempotency_key,
                "actor": actor.model_dump(mode="json"),
            }
        )
        return HostedRemote(
            provider="recording",
            name=repository_name,
            clone_url=f"https://example.invalid/{repository_name}.git",
            visibility=GitRemoteVisibility.PRIVATE,
            evidence_ref="provider:create:recording",
        )


def _operator() -> GitActor:
    return GitActor(role=GitActorRole.OPERATOR, actor_id="operator_remote_test")


def _service(
    sqlite_store: Any,
    tmp_path: Path,
    *,
    broker: FakeCredentialBroker | None,
    events: RecordingEvents,
    remote_provider: RecordingPrivateRemoteProvider | None = None,
) -> GitWorkspaceService:
    return GitWorkspaceService(
        store=sqlite_store,
        workspace_manager=WorkspaceManager(tmp_path / "managed", (tmp_path,)),
        worktree_root=tmp_path / "state" / "worktrees",
        event_sink=events,
        remote_provider=remote_provider,
        credential_broker=broker,
        verifier=PassingVerifier(),
    )


def test_stale_hosted_remote_request_never_reaches_provider(
    sqlite_store: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = RecordingEvents()
    provider = RecordingPrivateRemoteProvider()
    service = _service(
        sqlite_store,
        tmp_path,
        broker=None,
        events=events,
        remote_provider=provider,
    )
    repository = _private_repository(
        service,
        sqlite_store,
        tmp_path / "stale-hosted-remote",
    )
    stale_version = repository.version
    first_read = threading.Event()
    failures: list[BaseException] = []
    original_get = service.records.get_repository

    def intercept_get(repository_id: str) -> Any:
        value = original_get(repository_id)
        if threading.current_thread().name == "stale-hosted-create":
            first_read.set()
        return value

    monkeypatch.setattr(service.records, "get_repository", intercept_get)

    def stale_create() -> None:
        try:
            service.create_hosted_remote(
                repository.id,
                GitHostedRemoteCreateRequest(
                    provider="recording",
                    repository_name="must-not-be-created",
                    confirmed=True,
                    expected_version=stale_version,
                    idempotency_key="stale-hosted-provider-call",
                ),
                actor=_operator(),
            )
        except BaseException as exc:
            failures.append(exc)

    repository_lock = service._lock_for(repository)
    with repository_lock:
        worker = threading.Thread(target=stale_create, name="stale-hosted-create")
        worker.start()
        assert first_read.wait(timeout=5)
        service.records.update_repository(
            repository.id,
            expected_version=repository.version,
            canonical_root=repository.canonical_root,
            common_git_dir=repository.common_git_dir,
            default_branch=repository.default_branch,
            head_commit=repository.head_commit,
            remote_name=repository.remote_name,
            remote_url=repository.remote_url,
            remote_visibility=repository.remote_visibility,
            trust_state=repository.trust_state,
            status=repository.status,
            provenance=repository.provenance,
        )
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], Conflict)
    assert "repository version changed" in str(failures[0])
    assert provider.calls == []


def _private_repository(
    service: GitWorkspaceService,
    store: Any,
    root: Path,
) -> Any:
    root.mkdir(parents=True)
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    workspace = store.create_workspace("remote-operation-test", str(root))
    repository = service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            confirm_non_empty=True,
            idempotency_key=f"register-{workspace.id}",
        ),
        actor=_operator(),
    )
    return service.configure_remote(
        repository.id,
        GitRemoteConfigureRequest(
            name="origin",
            url="https://example.invalid/private.git",
            visibility=GitRemoteVisibility.PRIVATE,
            confirmed=True,
            expected_version=repository.version,
            idempotency_key=f"remote-{workspace.id}",
        ),
        actor=_operator(),
    )


def _record_promoted_head(service: GitWorkspaceService, repository: Any) -> str:
    head = _git(Path(repository.canonical_root), "rev-parse", "HEAD").stdout.strip()
    service.records.create_integration(
        integration_id=f"gitint_remote_{head[:12]}",
        repository_id=repository.id,
        workspace_id=repository.workspace_id,
        run_id=None,
        base_commit=head,
        source_refs=[],
        merge_order=[],
        state=GitIntegrationState.PROMOTED,
        conflict_refs={},
        evidence_refs=["artifact_exact_gate"],
        integrated_commit=head,
        gate_result={"commit": head, "passed": True},
        promotion_target=repository.default_branch,
        promotion_commit=head,
    )
    return head


def test_fetch_and_push_are_exact_idempotent_and_credential_isolated(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")
    head = _record_promoted_head(service, repository)

    fetch_request = GitRemoteFetchRequest(
        remote_name="origin",
        remote_ref="refs/heads/main",
        tracking_ref="refs/remotes/origin/main",
        expected_commit=head,
        confirmed=True,
        expected_version=repository.version,
        idempotency_key="fetch-exact-remote-key",
    )
    fetched = service.fetch_remote(repository.id, fetch_request, actor=_operator())
    assert service.fetch_remote(repository.id, fetch_request, actor=_operator()) == fetched
    assert fetched.fetched_commit == head
    assert len(broker.fetch_calls) == 1
    with pytest.raises(Conflict, match="idempotency"):
        service.fetch_remote(
            repository.id,
            fetch_request.model_copy(
                update={
                    "remote_ref": "refs/heads/other",
                    "tracking_ref": "refs/remotes/origin/other",
                }
            ),
            actor=_operator(),
        )
    assert len(broker.fetch_calls) == 1

    push_request = GitRemotePushRequest(
        remote_name="origin",
        source_commit=head,
        target_ref="refs/heads/main",
        confirmed=True,
        expected_version=repository.version,
        idempotency_key="push-exact-remote-key",
    )
    pushed = service.push_remote(repository.id, push_request, actor=_operator())
    assert service.push_remote(repository.id, push_request, actor=_operator()) == pushed
    assert pushed.pushed_commit == head
    assert len(broker.push_calls) == 1
    with pytest.raises(Conflict, match="idempotency"):
        service.push_remote(
            repository.id,
            push_request.model_copy(update={"target_ref": "refs/heads/other"}),
            actor=_operator(),
        )
    assert len(broker.push_calls) == 1

    kinds = [event.event_kind for event in events.items]
    for kind in ("git.fetch_requested", "git.fetched", "git.push_requested", "git.pushed"):
        assert kinds.count(kind) == 1
    for call in [*broker.fetch_calls, *broker.push_calls]:
        assert set(call) == {
            "workspace_id",
            "repository_id",
            "repository_root",
            "remote_name",
            "remote_endpoint",
            "refspec",
            "expected_commit",
            "idempotency_key",
            "actor",
        }
        assert call["remote_endpoint"] == "https://example.invalid/private.git"
        assert "credential" not in json.dumps(call).lower()

    with sqlite_store.read_connection() as connection:
        operation_rows = sqlite_store.fetchall(
            connection,
            "SELECT request_json,result_json,error FROM git_operations ORDER BY created_at,id",
        )
    durable = json.dumps(
        {
            "operations": [dict(row) for row in operation_rows],
            "events": [event.model_dump(mode="json") for event in events.items],
        },
        default=str,
    )
    assert SECRET_SENTINEL not in durable


def test_confirmed_remote_binding_removes_imported_endpoint_overrides(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    root = tmp_path / "imported-workspace"
    root.mkdir(parents=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Remote import test")
    _git(root, "config", "user.email", "remote-import@example.invalid")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "--", "tracked.txt")
    _git(root, "commit", "-m", "Initial import")
    _git(root, "remote", "add", "origin", "https://example.invalid/private.git")
    _git(
        root,
        "config",
        "--add",
        "remote.origin.pushurl",
        "https://other.invalid/b.git",
    )
    workspace = sqlite_store.create_workspace("malicious-import", str(root))
    repository = service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            mode="import",
            trust_confirmed=True,
            idempotency_key="register-malicious-import-key",
        ),
        actor=_operator(),
    )
    assert repository.remote_visibility is GitRemoteVisibility.UNKNOWN

    rebound = service.configure_remote(
        repository.id,
        GitRemoteConfigureRequest(
            name="origin",
            url="https://example.invalid/private.git",
            visibility=GitRemoteVisibility.PRIVATE,
            confirmed=True,
            expected_version=repository.version,
            idempotency_key="remote-reconfirm-canonical-key",
        ),
        actor=_operator(),
    )

    assert rebound.remote_url == "https://example.invalid/private.git"
    assert service._remote_config_values(root, "origin", "url") == [
        "https://example.invalid/private.git"
    ]
    assert service._remote_config_values(root, "origin", "pushurl") == []


@pytest.mark.parametrize(
    ("setting", "arguments"),
    [
        (
            "replaced-url",
            (
                "config",
                "remote.origin.url",
                f"https://drift.invalid/{SECRET_SENTINEL}.git",
            ),
        ),
        (
            "additional-url",
            (
                "config",
                "--add",
                "remote.origin.url",
                f"https://drift.invalid/{SECRET_SENTINEL}.git",
            ),
        ),
        (
            "push-override",
            (
                "config",
                "--add",
                "remote.origin.pushurl",
                f"https://drift.invalid/{SECRET_SENTINEL}.git",
            ),
        ),
        (
            "redundant-push-override",
            (
                "config",
                "--add",
                "remote.origin.pushurl",
                "https://example.invalid/private.git",
            ),
        ),
    ],
)
def test_remote_endpoint_drift_fails_before_broker_dispatch(
    sqlite_store: Any,
    tmp_path: Path,
    setting: str,
    arguments: tuple[str, ...],
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(
        service,
        sqlite_store,
        tmp_path / f"workspace-{setting}",
    )
    head = _record_promoted_head(service, repository)
    _git(Path(repository.canonical_root), *arguments)

    with pytest.raises(PolicyDenied, match="endpoint identity changed") as fetch_error:
        service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=head,
                confirmed=True,
                expected_version=repository.version,
                idempotency_key=f"fetch-endpoint-drift-{setting}",
            ),
            actor=_operator(),
        )
    with pytest.raises(PolicyDenied, match="endpoint identity changed") as push_error:
        service.push_remote(
            repository.id,
            GitRemotePushRequest(
                source_commit=head,
                target_ref="refs/heads/main",
                confirmed=True,
                expected_version=repository.version,
                idempotency_key=f"push-endpoint-drift-{setting}",
            ),
            actor=_operator(),
        )

    assert broker.fetch_calls == []
    assert broker.push_calls == []
    assert SECRET_SENTINEL not in str(fetch_error.value)
    assert SECRET_SENTINEL not in str(push_error.value)
    with sqlite_store.read_connection() as connection:
        operations = sqlite_store.fetchall(
            connection,
            "SELECT request_json,result_json,error FROM git_operations "
            "WHERE idempotency_key LIKE ? ORDER BY created_at,id",
            ("%-endpoint-drift-%",),
        )
    durable = json.dumps(
        {
            "operations": [dict(row) for row in operations],
            "events": [event.model_dump(mode="json") for event in events.items],
        },
        default=str,
    )
    assert SECRET_SENTINEL not in durable


def test_broker_must_attest_the_exact_persisted_endpoint_identity(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    broker.result_endpoint_override = "https://other.invalid/private.git"
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")

    with pytest.raises(Conflict, match="indeterminate"):
        service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=repository.head_commit or "",
                confirmed=True,
                expected_version=repository.version,
                idempotency_key="fetch-inexact-endpoint-attestation-key",
            ),
            actor=_operator(),
        )

    assert len(broker.fetch_calls) == 1
    operation = service.records.list_recoverable_operations(repository.id)[-1]
    assert operation.state.value == "recovery_required"
    assert operation.error is not None and "indeterminate" in operation.error


@pytest.mark.parametrize(
    ("config_key", "config_value"),
    [
        ("url.https://redirect.invalid/.insteadOf", "https://example.invalid/"),
        ("url.https://redirect.invalid/.pushInsteadOf", "https://example.invalid/"),
        ("http.proxy", "http://127.0.0.1:9"),
        ("remote.origin.proxy", "http://127.0.0.1:9"),
        ("remote.origin.uploadpack", "malicious-upload-pack"),
        ("remote.origin.receivepack", "malicious-receive-pack"),
    ],
)
def test_repository_network_routing_config_is_inert_before_broker_dispatch(
    sqlite_store: Any,
    tmp_path: Path,
    config_key: str,
    config_value: str,
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")
    root = Path(repository.canonical_root)
    _git(root, "config", config_key, config_value)

    with pytest.raises(PolicyDenied, match="network-routing settings"):
        service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=repository.head_commit or "",
                confirmed=True,
                expected_version=repository.version,
                idempotency_key="fetch-hostile-network-config-key",
            ),
            actor=_operator(),
        )

    assert broker.fetch_calls == []


def test_repository_credential_helper_cannot_execute_before_broker_dispatch(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")
    root = Path(repository.canonical_root)
    marker = tmp_path / "credential-helper-executed"
    helper = tmp_path / "credential-helper"
    helper.write_text(
        f"#!/bin/sh\nprintf executed > {marker}\nexit 1\n",
        encoding="utf-8",
    )
    helper.chmod(0o700)
    _git(root, "config", "credential.helper", f"!{helper}")

    with pytest.raises(PolicyDenied, match="network-routing settings"):
        service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=repository.head_commit or "",
                confirmed=True,
                expected_version=repository.version,
                idempotency_key="fetch-hostile-credential-helper-key",
            ),
            actor=_operator(),
        )

    assert broker.fetch_calls == []
    assert not marker.exists()


def test_disabled_broker_and_unpromoted_main_fail_closed_before_network(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    events = RecordingEvents()
    disabled = _service(sqlite_store, tmp_path, broker=None, events=events)
    repository = _private_repository(disabled, sqlite_store, tmp_path / "disabled")
    head = repository.head_commit or ""
    request = GitRemoteFetchRequest(
        remote_ref="refs/heads/main",
        tracking_ref="refs/remotes/origin/main",
        expected_commit=head,
        confirmed=True,
        expected_version=repository.version,
        idempotency_key="fetch-disabled-broker-key",
    )
    with pytest.raises(PolicyDenied, match="credential broker is not configured"):
        disabled.fetch_remote(repository.id, request, actor=_operator())

    broker = FakeCredentialBroker()
    other_events = RecordingEvents()
    service = _service(sqlite_store, tmp_path / "other", broker=broker, events=other_events)
    unpromoted = _private_repository(
        service,
        sqlite_store,
        tmp_path / "other" / "workspace",
    )
    with pytest.raises(PolicyDenied, match="explicit operator confirmation"):
        service.fetch_remote(
            unpromoted.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=unpromoted.head_commit or "",
                expected_version=unpromoted.version,
                idempotency_key="fetch-unconfirmed-key",
            ),
            actor=_operator(),
        )
    with sqlite_store.read_connection() as connection:
        unconfirmed = sqlite_store.fetchone(
            connection,
            "SELECT id FROM git_operations WHERE idempotency_key=?",
            ("fetch-unconfirmed-key",),
        )
    assert unconfirmed is None
    assert broker.fetch_calls == []
    with pytest.raises(PolicyDenied, match="verified-and-promoted"):
        service.push_remote(
            unpromoted.id,
            GitRemotePushRequest(
                source_commit=unpromoted.head_commit or "",
                target_ref="refs/heads/main",
                confirmed=True,
                expected_version=unpromoted.version,
                idempotency_key="push-unpromoted-main-key",
            ),
            actor=_operator(),
        )
    assert broker.push_calls == []


def test_distinct_remote_operations_are_serialized_by_repository_lock(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    broker.delay_seconds = 0.05
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")
    head = repository.head_commit or ""

    def fetch(key: str) -> str:
        result = service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=head,
                confirmed=True,
                expected_version=repository.version,
                idempotency_key=key,
            ),
            actor=_operator(),
        )
        return result.operation_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        operation_ids = list(
            executor.map(fetch, ["fetch-concurrent-key-a", "fetch-concurrent-key-b"])
        )

    assert len(set(operation_ids)) == 2
    assert len(broker.fetch_calls) == 2
    assert broker.max_active_fetches == 1


@pytest.mark.parametrize(
    "bad_branch",
    [
        "topic:dst",
        "topic*",
        "topic?",
        "topic[1]",
        "topic^",
        "topic~1",
        "topic\\escape",
        "topic..escape",
        "topic space",
        "topic.lock",
        "a/.hidden/b",
        "a/b.lock/c",
        "@",
        "topic\nother",
    ],
)
def test_remote_requests_reject_refspec_metacharacters(bad_branch: str) -> None:
    commit = "a" * 40
    with pytest.raises(ValidationError):
        GitRemoteFetchRequest(
            remote_ref=f"refs/heads/{bad_branch}",
            tracking_ref=f"refs/remotes/origin/{bad_branch}",
            expected_commit=commit,
            confirmed=True,
            expected_version=1,
            idempotency_key="fetch-invalid-ref-key",
        )
    with pytest.raises(ValidationError):
        GitRemotePushRequest(
            source_commit=commit,
            target_ref=f"refs/heads/{bad_branch}",
            confirmed=True,
            expected_version=1,
            idempotency_key="push-invalid-ref-key",
        )


@pytest.mark.parametrize("remote_name", ["origin.lock", "origin..backup"])
def test_remote_requests_reject_names_that_form_unsafe_tracking_refs(
    remote_name: str,
) -> None:
    commit = "a" * 40
    with pytest.raises(ValidationError, match="remote_name"):
        GitRemoteFetchRequest(
            remote_name=remote_name,
            remote_ref="refs/heads/main",
            tracking_ref=f"refs/remotes/{remote_name}/main",
            expected_commit=commit,
            confirmed=True,
            expected_version=1,
            idempotency_key="fetch-invalid-remote-key",
        )
    with pytest.raises(ValidationError, match="remote_name"):
        GitRemotePushRequest(
            remote_name=remote_name,
            source_commit=commit,
            target_ref="refs/heads/main",
            confirmed=True,
            expected_version=1,
            idempotency_key="push-invalid-remote-key",
        )


def test_remote_requests_reject_forged_tracking_refs_and_credential_fields() -> None:
    commit = "a" * 40
    with pytest.raises(ValidationError, match="tracking_ref"):
        GitRemoteFetchRequest(
            remote_ref="refs/heads/main",
            tracking_ref="refs/heads/main",
            expected_commit=commit,
            confirmed=True,
            expected_version=1,
            idempotency_key="fetch-forged-track-key",
        )
    with pytest.raises(ValidationError):
        GitRemotePushRequest.model_validate(
            {
                "source_commit": commit,
                "target_ref": "refs/heads/main",
                "confirmed": True,
                "expected_version": 1,
                "idempotency_key": "push-credential-field-key",
                "credential": SECRET_SENTINEL,
            }
        )


@pytest.mark.asyncio
async def test_broker_exception_secret_is_absent_from_operation_event_and_api(
    sqlite_store: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = FakeCredentialBroker()
    broker.fail_fetch = True
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")
    head = repository.head_commit or ""
    request = GitRemoteFetchRequest.model_validate(
        {
            "remote_name": "origin",
            "remote_ref": "refs/heads/main",
            "tracking_ref": "refs/remotes/origin/main",
            "expected_commit": head,
            "confirmed": True,
            "expected_version": repository.version,
            "idempotency_key": "fetch-secret-failure-key",
        }
    )

    async def inline_to_thread(function: Any, *arguments: Any) -> Any:
        return function(*arguments)

    monkeypatch.setattr(
        "punty.api.routers.workspace_git.asyncio.to_thread",
        inline_to_thread,
    )
    app = cast(
        AppState,
        SimpleNamespace(
            settings=SimpleNamespace(auth_required=True),
            git=service,
            store=sqlite_store,
            hooks=None,
        ),
    )
    with pytest.raises(Conflict, match="indeterminate") as caught:
        await fetch_workspace_remote(repository.workspace_id, request, app)
    api_problem = ProblemDetails(
        title=caught.value.title,
        status=caught.value.status_code,
        detail=caught.value.detail,
        code=caught.value.code,
        instance=f"/api/v1/workspaces/{repository.workspace_id}/git/fetch",
        extra=caught.value.extra,
    ).model_dump(mode="json")
    assert api_problem["status"] == 409
    with sqlite_store.read_connection() as connection:
        rows = sqlite_store.fetchall(
            connection,
            "SELECT id,state,request_json,result_json,error FROM git_operations ORDER BY created_at,id",
        )
    failed = next(row for row in rows if row["error"] is not None)
    assert failed["state"] == "recovery_required"
    recovery = service.recover_all(actor=_operator())
    assert str(failed["id"]) in recovery[0].recovered_operation_ids
    assert service.records.get_operation(str(failed["id"])).state.value == "recovery_required"
    evidence = json.dumps(
        {
            "response": api_problem,
            "operations": [dict(row) for row in rows],
            "events": [event.model_dump(mode="json") for event in events.items],
        },
        default=str,
    )
    assert SECRET_SENTINEL not in evidence


def test_preflight_remote_url_secret_is_never_persisted_or_sent_to_broker(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    repository = _private_repository(service, sqlite_store, tmp_path / "workspace")
    _git(
        Path(repository.canonical_root),
        "config",
        "remote.origin.url",
        f"https://user:{SECRET_SENTINEL}@example.invalid/private.git",
    )

    with pytest.raises(PolicyDenied, match="endpoint identity changed") as caught:
        service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=repository.head_commit or "",
                confirmed=True,
                expected_version=repository.version,
                idempotency_key="fetch-secret-url-key",
            ),
            actor=_operator(),
        )
    assert broker.fetch_calls == []
    with sqlite_store.read_connection() as connection:
        rows = sqlite_store.fetchall(
            connection,
            "SELECT request_json,result_json,error FROM git_operations ORDER BY created_at,id",
        )
    evidence = json.dumps(
        {
            "response": str(caught.value),
            "operations": [dict(row) for row in rows],
            "events": [event.model_dump(mode="json") for event in events.items],
        },
        default=str,
    )
    assert SECRET_SENTINEL not in evidence


def test_service_rejects_public_visibility_even_with_a_configured_broker(
    sqlite_store: Any,
    tmp_path: Path,
) -> None:
    broker = FakeCredentialBroker()
    events = RecordingEvents()
    service = _service(sqlite_store, tmp_path, broker=broker, events=events)
    root = tmp_path / "public"
    root.mkdir(parents=True)
    workspace = sqlite_store.create_workspace("public-remote", str(root))
    repository = service.register_workspace(
        workspace.id,
        GitRepositoryCreateRequest(
            trust_confirmed=True,
            idempotency_key="register-public-remote-key",
        ),
        actor=_operator(),
    )
    repository = service.configure_remote(
        repository.id,
        GitRemoteConfigureRequest(
            url="https://example.invalid/public.git",
            visibility=GitRemoteVisibility.PUBLIC,
            confirmed=True,
            expected_version=repository.version,
            idempotency_key="configure-public-remote-key",
        ),
        actor=_operator(),
    )
    with pytest.raises(PolicyDenied, match="private visibility"):
        service.fetch_remote(
            repository.id,
            GitRemoteFetchRequest(
                remote_ref="refs/heads/main",
                tracking_ref="refs/remotes/origin/main",
                expected_commit=repository.head_commit or "",
                confirmed=True,
                expected_version=repository.version,
                idempotency_key="fetch-public-remote-key",
            ),
            actor=_operator(),
        )
    assert broker.fetch_calls == []


def test_remote_api_and_event_contracts_are_closed_and_secret_free(
    harness_env: Path,
) -> None:
    del harness_env
    from punty.api.app import create_app

    document = create_app().openapi()
    schemas = document["components"]["schemas"]
    operations = {
        "/api/v1/workspaces/{workspace_id}/git/fetch": (
            "GitRemoteFetchRequest",
            "GitRemoteFetchResult",
        ),
        "/api/v1/workspaces/{workspace_id}/git/push": (
            "GitRemotePushRequest",
            "GitRemotePushResult",
        ),
    }
    for path, (request_name, result_name) in operations.items():
        operation = document["paths"][path]["post"]
        assert operation["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": f"#/components/schemas/{request_name}"
        }
        assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
            "$ref": f"#/components/schemas/{result_name}"
        }
        request_properties = set(schemas[request_name]["properties"])
        assert request_properties.isdisjoint(
            {"url", "remote_url", "credential", "credentials", "token", "actor"}
        )

    vocabulary = EventVocabulary(Path("schemas/event-vocabulary.json"))
    assert {
        "git.fetch_requested",
        "git.fetched",
        "git.push_requested",
        "git.pushed",
    } <= vocabulary.kinds
