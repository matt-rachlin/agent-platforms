from __future__ import annotations

import os
import shutil

from punty.tools.models import ToolConsentProjection, ToolManifest
from punty.tools.native_catalog import native_extension_tools


def builtin_tools() -> list[ToolManifest]:
    podman_sandbox = shutil.which("podman") is not None and os.getenv(
        "PUNTY_PODMAN_EXECUTOR_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    common_output = {"type": "object", "additionalProperties": True}
    tools = [
        ToolManifest(
            name="workspace.list",
            version="1.0.0",
            title="List workspace files",
            description="List files below an authorized workspace path.",
            source="native",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            filesystem_scope={"read": ["workspace:**"], "write": []},
            trust="untrusted",
        ),
        ToolManifest(
            name="workspace.read",
            version="1.0.0",
            title="Read workspace file",
            description="Read a UTF-8 file from the authorized workspace.",
            source="native",
            input_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            filesystem_scope={"read": ["workspace:**"], "write": []},
            trust="untrusted",
        ),
        ToolManifest(
            name="workspace.shared_list",
            version="1.0.0",
            title="List shared workspace files",
            description=(
                "List files in the run's managed shared workspace. Use this to discover "
                "work published by other agents; it does not list the caller's isolated workspace."
            ),
            source="native",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 4096}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            filesystem_scope={"read": ["shared_workspace:**"], "write": []},
            trust="untrusted",
        ),
        ToolManifest(
            name="workspace.shared_read",
            version="1.0.0",
            title="Read shared workspace file",
            description=(
                "Read one UTF-8 file from the run's managed shared workspace (maximum 2 MB). "
                "Use workspace.read for files in the caller's isolated workspace."
            ),
            source="native",
            input_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 4096}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            filesystem_scope={"read": ["shared_workspace:**"], "write": []},
            trust="untrusted",
        ),
        ToolManifest(
            name="workspace.promote",
            version="1.0.0",
            title="Publish file to shared workspace",
            description=(
                "Atomically copy one regular file (maximum 2 MB) from the caller's isolated "
                "workspace into the managed shared workspace. Set overwrite explicitly; "
                "symbolic links and traversal paths are refused."
            ),
            source="native",
            input_schema={
                "type": "object",
                "required": ["source_path", "target_path", "overwrite"],
                "properties": {
                    "source_path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "target_path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "overwrite": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=5,
            filesystem_scope={"read": ["workspace:**"], "write": ["shared_workspace:**"]},
            consent_projection=ToolConsentProjection(
                target_type="workspace_path",
                selector_paths=("target_path",),
                fingerprint_paths=("source_path", "overwrite"),
                target_label="Primary workspace target path",
                review_summary="Review the exact primary-workspace target path.",
            ),
            trust="untrusted",
            enabled=False,
            metadata={
                "capability_health": "unavailable",
                "unavailable_reason": (
                    "Agent-to-primary writes must use linked-worktree commit and governed integration"
                ),
            },
        ),
        ToolManifest(
            name="workspace.write",
            version="1.0.0",
            title="Write workspace file",
            description="Write a UTF-8 file under an authorized agent workspace.",
            source="native",
            input_schema={
                "type": "object",
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "content": {"type": "string", "maxLength": 2_000_000},
                },
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="workspace_write",
            idempotency="idempotent_by_arguments",
            retry_safe=True,
            timeout_seconds=5,
            filesystem_scope={"read": ["workspace:**"], "write": ["workspace:**"]},
            consent_projection=ToolConsentProjection(
                target_type="workspace_path",
                selector_paths=("path",),
                fingerprint_paths=("content",),
                target_label="Workspace file path",
                review_summary="Review the exact workspace path before authorizing the write.",
            ),
            trust="untrusted",
        ),
        ToolManifest(
            name="shell.exec",
            version="1.0.0",
            title="Execute command",
            description="Execute an argument-vector command only in the configured, validated rootless Podman sandbox.",
            source="native",
            input_schema={
                "type": "object",
                "required": ["argv"],
                "additionalProperties": False,
                "properties": {
                    "argv": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "cwd": {"type": "string"},
                    "env": {"type": "object", "additionalProperties": {"type": "string"}},
                },
            },
            # Sandbox commands return their stdout/stderr on ExecutionResult rather
            # than duplicating it in structured_value.
            output_schema={"type": "null"},
            execution_backend="sandbox",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=30,
            resource_profile={"cpu": 2, "memory_mb": 2048, "pids": 128},
            filesystem_scope={"read": ["workspace:**"], "write": ["workspace:**"]},
            network_scope={"profile": "deny"},
            consent_projection=ToolConsentProjection(
                target_type="command",
                selector_paths=("argv.0",),
                fingerprint_paths=("argv", "cwd", "env"),
                target_label="Sandbox command executable",
                review_summary=(
                    "Review the sandbox executable, request fingerprint, and workspace "
                    "authority before authorizing the command."
                ),
            ),
            trust="untrusted",
            enabled=podman_sandbox,
            metadata={
                "capability_health": "available" if podman_sandbox else "unavailable",
                "execution_isolation": "validated_rootless_podman_required",
            },
        ),
        ToolManifest(
            name="git.diff",
            version="1.0.0",
            title="Inspect Git diff",
            description="Return a bounded current worktree diff from the authorized repository.",
            source="native",
            input_schema={
                "type": "object",
                "properties": {
                    "staged": {"type": "boolean"},
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "context": {"type": "integer", "minimum": 0, "maximum": 20},
                },
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "required": ["result"],
                "properties": {"result": {}},
                "additionalProperties": False,
            },
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=10,
            filesystem_scope={"read": ["workspace:**"], "write": []},
            trust="untrusted",
            metadata={
                "handler": "git.diff",
                "requirements": ["git"],
                "capability_health": "available",
            },
        ),
        ToolManifest(
            name="test.run",
            version="1.0.0",
            title="Run project tests",
            description="Run a bounded fixed-argv pytest command inside the configured network-denied sandbox.",
            source="native",
            input_schema={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "maxItems": 100,
                        "items": {"type": "string", "minLength": 1, "maxLength": 4096},
                    },
                    "keyword": {"type": "string", "minLength": 1, "maxLength": 500},
                    "max_failures": {"type": "integer", "minimum": 1, "maximum": 100},
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300},
                },
                "additionalProperties": False,
            },
            output_schema={"type": "null"},
            execution_backend="sandbox",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=300,
            resource_profile={"cpu": 2, "memory_mb": 2048, "pids": 128},
            filesystem_scope={"read": ["workspace:**"], "write": ["workspace:**"]},
            network_scope={"profile": "deny"},
            consent_projection=ToolConsentProjection(
                target_type="workspace",
                context="workspace",
                fingerprint_paths=("paths", "keyword"),
                target_label="Workspace test target",
                review_summary="Review the workspace and exact test request fingerprint.",
            ),
            trust="untrusted",
            metadata={
                "sandbox_adapter": "test_runner",
                "capability_health": "available" if podman_sandbox else "unavailable",
                "execution_isolation": "validated_rootless_podman_required",
            },
            enabled=podman_sandbox,
        ),
        ToolManifest(
            name="hook.execute",
            version="1.0.0",
            title="Execute sandboxed Hook",
            description=(
                "Run one project Hook through a fixed structured runner in the "
                "validated rootless Podman sandbox."
            ),
            source="native",
            input_schema={
                "type": "object",
                "required": ["handler_ref", "hook", "context", "policy"],
                "properties": {
                    "handler_ref": {"type": "string", "minLength": 1, "maxLength": 300},
                    "hook": {
                        "type": "object",
                        "required": [
                            "hook_id",
                            "version",
                            "lifecycle_point",
                            "kind",
                            "handler_sha256",
                            "handler_git_blob",
                            "handler_git_commit",
                        ],
                        "properties": {
                            "hook_id": {"type": "string"},
                            "version": {"type": "string"},
                            "lifecycle_point": {"type": "string"},
                            "kind": {"type": "string"},
                            "handler_sha256": {
                                "type": "string",
                                "pattern": "^[a-f0-9]{64}$",
                            },
                            "handler_git_blob": {
                                "type": "string",
                                "pattern": "^[a-f0-9]{40,64}$",
                            },
                            "handler_git_commit": {
                                "type": "string",
                                "pattern": "^[a-f0-9]{40,64}$",
                            },
                        },
                        "additionalProperties": False,
                    },
                    "context": {"type": "object"},
                    "policy": {"type": "object"},
                },
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "required": ["decision"],
                "properties": {
                    "decision": {"enum": ["continue", "deny", "approval_required", "retry"]},
                    "patch": {"type": "array"},
                    "annotations": {"type": "object"},
                    "messages": {"type": "array", "items": {"type": "string"}},
                    "artifact_refs": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                    "evidence_refs": {"type": "array", "items": {"type": "string"}},
                    "approval_id": {"type": ["string", "null"]},
                },
                "additionalProperties": False,
            },
            execution_backend="sandbox",
            side_effect="read_only",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=300,
            resource_profile={"cpu": 1, "memory_mb": 512, "pids": 64},
            filesystem_scope={"read": ["workspace:**"], "write": []},
            network_scope={"profile": "deny"},
            trust="untrusted",
            metadata={
                "sandbox_adapter": "hook_runner",
                "platform_internal": True,
                "audit_output_policy": "structural_only",
                "capability_health": "available" if podman_sandbox else "unavailable",
                "execution_isolation": "validated_rootless_podman_required",
            },
            enabled=podman_sandbox,
        ),
        ToolManifest(
            name="agent.catalog",
            version="1.0.0",
            title="Search agent catalog",
            description="Inspect available agent definitions.",
            source="native",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            trust="untrusted",
        ),
        ToolManifest(
            name="agent.spawn",
            version="1.0.0",
            title="Delegate to child agent",
            description=(
                "Delegate one explicit task to a real, least-authority leaf agent. The "
                "runtime waits for the child and returns its result for parent synthesis. "
                "Call this tool more than once in the same response for bounded parallel work."
            ),
            source="native",
            input_schema={
                "type": "object",
                "required": ["name", "purpose", "task", "requested_tools"],
                "properties": {
                    "name": {
                        "type": "string",
                        "pattern": "^[a-z][a-z0-9-]{2,47}$",
                        "description": "Short semantic name; the runtime adds a unique suffix.",
                    },
                    "title": {"type": "string", "minLength": 1, "maxLength": 120},
                    "purpose": {"type": "string", "minLength": 1, "maxLength": 2_000},
                    "base_template": {
                        "type": "string",
                        "pattern": "^[a-z][a-z0-9-]{2,63}$",
                        "description": "Optional active agent definition to use as the base.",
                    },
                    "instructions": {"type": "string", "minLength": 1, "maxLength": 20_000},
                    "task": {
                        "type": "object",
                        "required": ["title", "instructions"],
                        "properties": {
                            "title": {"type": "string", "minLength": 1, "maxLength": 200},
                            "instructions": {"type": "string", "minLength": 1, "maxLength": 50_000},
                        },
                        "additionalProperties": False,
                    },
                    "requested_tools": {
                        "type": "array",
                        "maxItems": 24,
                        "uniqueItems": True,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "not": {"const": "agent.spawn"},
                        },
                    },
                    "requested_side_effect": {
                        "enum": ["read_only", "workspace_write"],
                        "default": "read_only",
                    },
                    "requested_network": {"const": False, "default": False},
                },
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=15,
            consent_projection=ToolConsentProjection(
                target_type="run",
                context="run",
                fingerprint_paths=("name", "requested_tools", "requested_side_effect"),
                target_label="Run receiving a child agent",
                review_summary="Review the run and bounded child-agent authority request.",
            ),
            trust="untrusted",
        ),
        ToolManifest(
            name="task.list",
            version="1.0.0",
            title="Read run task board",
            description=(
                "List the durable tasks for the current run. Use this while planning or "
                "reviewing so proposed work accounts for the live task board."
            ),
            source="native",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            trust="untrusted",
        ),
        ToolManifest(
            name="task.manage",
            version="1.0.0",
            title="Manage run tasks",
            description=(
                "Create, inspect, organize, and safely remove durable tasks within the current "
                "run. Keep non-trivial execution work assigned and its state current as it "
                "progresses."
            ),
            source="native",
            input_schema={
                "type": "object",
                "oneOf": [
                    {
                        "type": "object",
                        "required": ["action"],
                        "properties": {"action": {"const": "list"}},
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "task_id"],
                        "properties": {
                            "action": {"const": "get"},
                            "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
                        },
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "task_id"],
                        "properties": {
                            "action": {"const": "delete"},
                            "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
                        },
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "title"],
                        "properties": {
                            "action": {"const": "create"},
                            "title": {"type": "string", "minLength": 1, "maxLength": 200},
                            "description": {"type": "string", "maxLength": 20_000},
                        },
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "task_id", "state"],
                        "properties": {
                            "action": {"const": "update_state"},
                            "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
                            "state": {
                                "enum": [
                                    "queued",
                                    "assigned",
                                    "running",
                                    "blocked",
                                    "completed",
                                    "failed",
                                    "cancelled",
                                ]
                            },
                            "assignee_agent_instance_id": {
                                "type": ["string", "null"],
                                "maxLength": 200,
                            },
                        },
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "task_id", "assignee_agent_instance_id"],
                        "properties": {
                            "action": {"const": "assign"},
                            "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
                            "assignee_agent_instance_id": {
                                "type": ["string", "null"],
                                "maxLength": 200,
                            },
                        },
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "task_id", "depends_on_task_id"],
                        "properties": {
                            "action": {"enum": ["link", "unlink"]},
                            "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
                            "depends_on_task_id": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                        },
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "required": ["action", "task_ids"],
                        "properties": {
                            "action": {"const": "reorder"},
                            "task_ids": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 1000,
                                "uniqueItems": True,
                                "items": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 200,
                                },
                            },
                        },
                        "additionalProperties": False,
                    },
                ],
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="workspace_write",
            # ``create`` has no caller-supplied idempotency key, so a transport
            # retry can create a second durable task.  The multi-action tool must
            # therefore inherit the least-safe semantics of any action it exposes.
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=5,
            consent_projection=ToolConsentProjection(
                target_type="run",
                context="run",
                operation_path="action",
                fingerprint_paths=("task_id", "task_ids", "title"),
                target_label="Run task board",
                review_summary="Review the exact task-board action and request fingerprint.",
            ),
            trust="untrusted",
        ),
        ToolManifest(
            name="memory.search",
            version="1.0.0",
            title="Search memory",
            description="Search authorized durable memory namespaces.",
            source="native",
            input_schema={
                "type": "object",
                "required": ["query"],
                "properties": {"query": {"type": "string"}, "namespace": {"type": "string"}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            trust="untrusted",
        ),
        ToolManifest(
            name="artifact.state",
            version="1.0.0",
            title="Read interactive artifact state",
            description="Read the current values and user interaction history for an artifact in this run.",
            source="native",
            input_schema={
                "type": "object",
                "required": ["artifact_id"],
                "properties": {"artifact_id": {"type": "string"}},
                "additionalProperties": False,
            },
            output_schema=common_output,
            execution_backend="in_process",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=5,
            trust="untrusted",
        ),
    ] + native_extension_tools()
    return [
        tool
        for tool in tools
        if all(
            shutil.which(str(binary)) is not None
            for binary in tool.metadata.get("requirements", [])
        )
    ]
