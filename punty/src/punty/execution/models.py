from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field

from punty.domain import StrictModel


class ExecutionState(StrEnum):
    QUEUED = "queued"
    ADMITTED = "admitted"
    PROVISIONING = "provisioning"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    COLLECTING = "collecting"
    CLEANING = "cleaning"
    CLOSED = "closed"


class ResourceLimits(StrictModel):
    cpu: float = 1.0
    memory_mb: int = 1024
    pids: int = 128
    disk_mb: int = 2048
    timeout_seconds: int = 30
    gpu: str | None = None


class WorkspaceMount(StrictModel):
    source: str
    target: str = "/workspace"
    access: str = "read_write"
    worktree_id: str | None = None


class ExecutionEnvelope(StrictModel):
    schema_version: int = 1
    execution_id: str
    tool_call_id: str
    workspace_id: str
    run_id: str
    agent_instance_id: str
    tool_name: str
    tool_version: str
    arguments: dict[str, Any]
    backend: str
    sandbox_profile: str
    workspace_mount: WorkspaceMount
    network_profile: str = "deny"
    secret_refs: list[str] = Field(default_factory=list)
    resources: ResourceLimits = Field(default_factory=ResourceLimits)
    deadline: str | None = None
    correlation_id: str
    causation_id: str | None = None
    audit_output_policy: Literal["full", "structural_only"] = "full"
    metadata: dict[str, Any] = Field(default_factory=dict)


class FileChange(StrictModel):
    path: str
    change: str
    sha256: str | None = None
    size_bytes: int | None = None


class ExecutionResult(StrictModel):
    schema_version: int = 1
    execution_id: str
    tool_call_id: str
    status: ExecutionState
    exit_code: int | None = None
    structured_value: Any = None
    stdout: str = ""
    stderr: str = ""
    file_changes: list[FileChange] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
    trust: str = "untrusted"
    started_at: str
    completed_at: str
    duration_ms: int
    resource_usage: dict[str, Any] = Field(default_factory=dict)
    error: dict[str, Any] | None = None


def execution_result_for_audit(
    result: ExecutionResult,
    audit_output_policy: object,
) -> ExecutionResult:
    """Return a durable/event-safe view while retaining raw data only in memory."""

    if audit_output_policy != "structural_only":
        return result
    return result.model_copy(
        update={
            "structured_value": None,
            "stdout": "",
            "stderr": "",
            "file_changes": [],
            "artifacts": [],
            "resource_usage": {"output_redacted": True},
            "error": (
                None
                if result.error is None
                else {"code": str(result.error.get("code", "hook_execution_failed"))}
            ),
        }
    )


def _structural_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _encoded_bytes(value: Any) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    )


def execution_envelope_projection(
    envelope: ExecutionEnvelope | dict[str, Any],
) -> dict[str, Any]:
    """Return the public/canonical structural view of a protected envelope."""

    raw = (
        envelope.model_dump(mode="json")
        if isinstance(envelope, ExecutionEnvelope)
        else dict(envelope)
    )
    arguments = raw.get("arguments")
    metadata = raw.get("metadata")
    secret_refs = raw.get("secret_refs")
    workspace_mount = raw.get("workspace_mount")
    resources = raw.get("resources")
    return {
        "schema_version": raw.get("schema_version", 1),
        "execution_id": raw.get("execution_id"),
        "tool_call_id": raw.get("tool_call_id"),
        "workspace_id": raw.get("workspace_id"),
        "run_id": raw.get("run_id"),
        "agent_instance_id": raw.get("agent_instance_id"),
        "tool_name": raw.get("tool_name"),
        "tool_version": raw.get("tool_version"),
        "backend": raw.get("backend"),
        "sandbox_profile": raw.get("sandbox_profile"),
        "network_profile": raw.get("network_profile"),
        "workspace_access": (
            workspace_mount.get("access") if isinstance(workspace_mount, dict) else None
        ),
        "worktree_id": (
            workspace_mount.get("worktree_id") if isinstance(workspace_mount, dict) else None
        ),
        "argument_field_count": len(arguments) if isinstance(arguments, dict) else 0,
        "argument_bytes": _encoded_bytes(arguments),
        "arguments_sha256": _structural_sha256(arguments),
        "secret_ref_count": len(secret_refs) if isinstance(secret_refs, list) else 0,
        "resource_limits": resources if isinstance(resources, dict) else {},
        "metadata_field_count": len(metadata) if isinstance(metadata, dict) else 0,
        "metadata_sha256": _structural_sha256(metadata),
        "deadline_present": raw.get("deadline") is not None,
        "audit_output_policy": raw.get("audit_output_policy", "full"),
    }


def execution_result_projection(
    result: ExecutionResult | dict[str, Any],
) -> dict[str, Any]:
    """Return result evidence containing only identifiers, status, hashes, and counts."""

    raw = result.model_dump(mode="json") if isinstance(result, ExecutionResult) else dict(result)
    structured = raw.get("structured_value")
    raw_stdout = raw.get("stdout")
    raw_stderr = raw.get("stderr")
    stdout = raw_stdout if isinstance(raw_stdout, str) else ""
    stderr = raw_stderr if isinstance(raw_stderr, str) else ""
    changes = raw.get("file_changes")
    artifacts = raw.get("artifacts")
    usage = raw.get("resource_usage")
    error = raw.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    return {
        "schema_version": raw.get("schema_version", 1),
        "execution_id": raw.get("execution_id"),
        "tool_call_id": raw.get("tool_call_id"),
        "status": raw.get("status"),
        "exit_code": raw.get("exit_code"),
        "trust": raw.get("trust"),
        "started_at": raw.get("started_at"),
        "completed_at": raw.get("completed_at"),
        "duration_ms": raw.get("duration_ms"),
        "structured_value_present": structured is not None,
        "structured_value_bytes": _encoded_bytes(structured),
        "structured_value_sha256": _structural_sha256(structured),
        "stdout_bytes": len(stdout.encode("utf-8")),
        "stdout_sha256": hashlib.sha256(stdout.encode("utf-8")).hexdigest(),
        "stderr_bytes": len(stderr.encode("utf-8")),
        "stderr_sha256": hashlib.sha256(stderr.encode("utf-8")).hexdigest(),
        "file_change_count": len(changes) if isinstance(changes, list) else 0,
        "file_changes_sha256": _structural_sha256(changes),
        "artifact_count": len(artifacts) if isinstance(artifacts, list) else 0,
        "artifacts_sha256": _structural_sha256(artifacts),
        "resource_usage_field_count": len(usage) if isinstance(usage, dict) else 0,
        "resource_usage_sha256": _structural_sha256(usage),
        "error_present": error is not None,
        "error_code": str(error_code)[:120] if error_code is not None else None,
        "error_sha256": _structural_sha256(error),
    }


def execution_job_projection(job: dict[str, Any]) -> dict[str, Any]:
    """Project an internal execution row for API and model inspection."""

    envelope = job.get("envelope")
    result = job.get("result")
    return {
        "id": job.get("id"),
        "workspace_id": job.get("workspace_id"),
        "run_id": job.get("run_id"),
        "agent_instance_id": job.get("agent_instance_id"),
        "tool_call_id": job.get("tool_call_id"),
        "tool_name": job.get("tool_name"),
        "backend": job.get("backend"),
        "state": job.get("state"),
        "envelope": execution_envelope_projection(envelope if isinstance(envelope, dict) else {}),
        "result": execution_result_projection(result) if isinstance(result, dict) else None,
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
    }
