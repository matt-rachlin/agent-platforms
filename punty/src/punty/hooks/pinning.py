"""Git-native immutable source pins for project-local executable Hooks."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from punty.errors import InvalidDefinition, PolicyDenied
from punty.hooks.models import HookManifest
from punty.hooks.sandbox_runner import read_handler_source
from punty.store.base import SqlStore
from punty.workspace.git import (
    GIT_READ_TIMEOUT_SECONDS,
    MAX_GIT_STDERR_BYTES,
    GitReadError,
    run_hardened_git,
)

_MAX_PIN_METADATA_BYTES = 4 * 1024


def _git(root: Path, *arguments: str, max_stdout_bytes: int) -> str:
    try:
        result = run_hardened_git(
            root,
            list(arguments),
            read_only=True,
            timeout_seconds=GIT_READ_TIMEOUT_SECONDS,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=MAX_GIT_STDERR_BYTES,
        )
    except (GitReadError, OSError, PolicyDenied) as exc:
        raise InvalidDefinition("Unable to verify the workspace Hook source pin") from exc
    if result.exit_code != 0 or result.stdout_truncated or result.stderr_truncated:
        raise InvalidDefinition("Workspace Hook handler must be tracked in the Git HEAD")
    return result.stdout


def _object_id(value: str, *, label: str) -> str:
    candidate = value.strip()
    if re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", candidate) is None:
        raise InvalidDefinition(f"Workspace Hook {label} pin is invalid")
    return candidate


def _blob_object_id(source: bytes, *, hexadecimal_length: int) -> str:
    object_bytes = f"blob {len(source)}\0".encode("ascii") + source
    if hexadecimal_length == 40:
        return hashlib.sha1(object_bytes, usedforsecurity=False).hexdigest()
    if hexadecimal_length == 64:
        return hashlib.sha256(object_bytes).hexdigest()
    raise InvalidDefinition("Workspace Hook Git object format is unsupported")


def pin_workspace_handler(
    store: SqlStore,
    manifest: HookManifest,
    workspace_id: str,
) -> HookManifest:
    """Pin a clean handler to its exact HEAD commit, blob, and source digest."""

    workspace = store.get_workspace(workspace_id)
    root = Path(workspace.root_path).resolve(strict=True)
    reference = manifest.execution.handler_ref
    path, source = read_handler_source(root, reference)
    status = _git(
        root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignore-submodules=all",
        "--",
        reference,
        max_stdout_bytes=_MAX_PIN_METADATA_BYTES,
    )
    if status.strip():
        raise InvalidDefinition("Workspace Hook handler must be clean and committed")
    commit = _object_id(
        _git(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            "HEAD^{commit}",
            max_stdout_bytes=_MAX_PIN_METADATA_BYTES,
        ),
        label="commit",
    )
    blob = _object_id(
        _git(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{commit}:{reference}",
            max_stdout_bytes=_MAX_PIN_METADATA_BYTES,
        ),
        label="blob",
    )
    if len(commit) != len(blob):
        raise InvalidDefinition("Workspace Hook Git object format changed while pinning")
    if _blob_object_id(source, hexadecimal_length=len(blob)) != blob:
        raise InvalidDefinition("Workspace Hook source does not match its Git blob")
    digest = hashlib.sha256(source).hexdigest()
    supplied = manifest.execution.handler_sha256
    if supplied is not None and supplied != digest:
        raise InvalidDefinition("Workspace Hook supplied handler digest does not match Git")
    execution = manifest.execution.model_copy(
        update={
            "handler_sha256": digest,
            "handler_git_blob": blob,
            "handler_git_commit": commit,
        }
    )
    provenance = {
        **manifest.provenance,
        "source_pin": {
            "path": str(path.relative_to(root)),
            "git_commit": commit,
            "git_blob": blob,
            "sha256": digest,
        },
    }
    return manifest.model_copy(update={"execution": execution, "provenance": provenance})
