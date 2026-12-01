"""Capability-aware manifests for harness-owned native and sandbox tools.

In-process entries are backed by a concrete ``native_handlers`` adapter. Tools that
parse hostile formats or execute model-produced code are instead translated to fixed
worker commands and exposed only when the validated rootless Podman backend is enabled.
A host binary alone never makes one of those tools agent-callable.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from typing import Any, Literal

from punty.tools.models import ToolConsentProjection, ToolManifest

JsonSchema = dict[str, Any]
SideEffect = Literal[
    "read_only",
    "workspace_write",
    "external_read",
    "external_write",
    "host_control",
    "credentialed_action",
    "destructive",
]
ConsentTargetType = Literal[
    "workspace_path",
    "workspace",
    "run",
    "agent",
    "task",
    "schedule",
    "process",
    "command",
    "external_destination",
    "external_account",
    "external_entity",
    "ref",
]


def _object(
    properties: dict[str, JsonSchema] | None = None,
    required: Iterable[str] = (),
    *,
    one_of: list[JsonSchema] | None = None,
) -> JsonSchema:
    schema: JsonSchema = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    required_items = list(required)
    if required_items:
        schema["required"] = required_items
    if one_of is not None:
        schema["oneOf"] = one_of
    return schema


STRICT_RESULT: JsonSchema = {
    "type": "object",
    "required": ["result"],
    "properties": {"result": {}},
    "additionalProperties": False,
}

PATH: JsonSchema = {"type": "string", "minLength": 1, "maxLength": 4096}
LIMIT: JsonSchema = {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100}
BOOL: JsonSchema = {"type": "boolean"}
TEXT: JsonSchema = {"type": "string", "maxLength": 2_000_000}


def _native_consent_projection(
    name: str,
    side_effect: SideEffect,
) -> ToolConsentProjection | None:
    if side_effect in {"read_only", "external_read"}:
        return None
    exact: dict[str, tuple[ConsentTargetType, str]] = {
        "workspace.mkdir": ("workspace_path", "path"),
        "workspace.move": ("workspace_path", "target_path"),
        "workspace.copy": ("workspace_path", "target_path"),
        "workspace.trash": ("workspace_path", "path"),
        "archive.create": ("workspace_path", "target_path"),
        "archive.extract": ("workspace_path", "target_path"),
        "artifact.update": ("ref", "artifact_id"),
        "artifact.export": ("workspace_path", "path"),
        "memory.delete": ("ref", "memory_id"),
        "agent.message": ("agent", "recipient_agent_instance_id"),
        "agent.cancel": ("agent", "agent_instance_id"),
        "process.start": ("command", "argv.0"),
        "process.input": ("process", "process_id"),
        "process.stop": ("process", "process_id"),
        "document.compose": ("workspace_path", "path"),
        "chart.render": ("workspace_path", "target_path"),
    }
    selected = exact.get(name)
    operation_path = "action" if name in {"schedule.manage", "memory.manage"} else None
    if selected is not None:
        target_type, selector_path = selected
        return ToolConsentProjection(
            target_type=target_type,
            selector_paths=(selector_path,),
            operation_path=operation_path,
            fingerprint_paths=("action", "operation", "content", "reason", "argv"),
            target_label=f"Affected target for {name}",
            review_summary="Review the exact target and bounded native Tool authority.",
        )
    context: Literal["workspace", "run"] = (
        "run" if name.startswith(("agent.", "task.")) else "workspace"
    )
    return ToolConsentProjection(
        target_type=context,
        context=context,
        operation_path=operation_path,
        fingerprint_paths=(
            "action",
            "operation",
            "path",
            "target_path",
            "artifact_id",
            "schedule_id",
        ),
        target_label=f"Affected {context} for {name}",
        review_summary="Review the affected authority context and exact request fingerprint.",
    )


def _tool(
    name: str,
    title: str,
    description: str,
    input_schema: JsonSchema,
    *,
    side_effect: SideEffect = "read_only",
    timeout: int = 15,
    requirements: tuple[str, ...] = (),
    network: str = "deny",
    capability_health: Literal["available", "degraded", "unavailable"] = "available",
    metadata: dict[str, Any] | None = None,
    enabled: bool = True,
) -> ToolManifest | None:
    missing = [binary for binary in requirements if shutil.which(binary) is None]
    if missing:
        return None
    write = ["workspace:**"] if side_effect == "workspace_write" else []
    return ToolManifest(
        name=name,
        version="1.0.0",
        title=title,
        description=description,
        source="native",
        input_schema=input_schema,
        output_schema=STRICT_RESULT,
        execution_backend="in_process",
        side_effect=side_effect,
        idempotency=("idempotent" if side_effect == "read_only" else "unknown"),
        retry_safe=side_effect == "read_only",
        timeout_seconds=timeout,
        filesystem_scope={"read": ["workspace:**"], "write": write},
        network_scope={"profile": network},
        consent_projection=_native_consent_projection(name, side_effect),
        trust="untrusted",
        enabled=enabled,
        metadata={
            "handler": name,
            "requirements": list(requirements),
            "capability_health": capability_health,
            "instruction_authority": "content_only",
            **(metadata or {}),
        },
    )


def native_extension_tools() -> list[ToolManifest]:
    """Return operational native tools supported on this host."""

    path_pair = {
        "source_path": PATH,
        "target_path": PATH,
        "overwrite": BOOL,
    }
    artifact_content = {
        "name": {"type": "string", "minLength": 1, "maxLength": 255},
        "media_type": {"type": "string", "minLength": 1, "maxLength": 255},
        "content": TEXT,
        "encoding": {"enum": ["utf-8", "base64"], "default": "utf-8"},
        "metadata": {"type": "object", "additionalProperties": True},
    }
    timing_schema: JsonSchema = {
        "oneOf": [
            _object(
                {"kind": {"const": "once"}, "run_at": {"type": "string", "maxLength": 64}},
                ["kind", "run_at"],
            ),
            _object(
                {
                    "kind": {"const": "interval"},
                    "every": {"type": "integer", "minimum": 1, "maximum": 527_040},
                    "unit": {"enum": ["minutes", "hours", "days"]},
                    "start_at": {"type": ["string", "null"], "maxLength": 64},
                },
                ["kind", "every", "unit"],
            ),
            _object(
                {
                    "kind": {"const": "daily"},
                    "local_time": {"type": "string", "minLength": 4, "maxLength": 8},
                    "timezone": {"type": "string", "minLength": 1, "maxLength": 128},
                },
                ["kind", "local_time", "timezone"],
            ),
        ]
    }
    schedule_fields: dict[str, JsonSchema] = {
        "title": {"type": "string", "minLength": 1, "maxLength": 200},
        "prompt": {"type": "string", "minLength": 1, "maxLength": 100_000},
        "mode": {"enum": ["discuss", "plan", "execute", "review"]},
        "agent_definition_id": PATH,
        "model_profile": {"type": "string", "minLength": 1, "maxLength": 200},
        "model_selection": {"type": ["string", "null"], "minLength": 1, "maxLength": 300},
        "budget_usd": {"type": "number", "minimum": 0, "maximum": 100_000},
        "enabled": BOOL,
        "schedule": timing_schema,
    }
    podman_configured = bool(
        shutil.which("podman")
        and os.getenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    unsafe_local_execution = os.getenv(
        "PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    unsafe_local_health: Literal["degraded", "unavailable"] = (
        "degraded" if unsafe_local_execution else "unavailable"
    )
    unsafe_local_metadata = {
        "execution_isolation": "api_host_explicit_unsafe_operator_opt_in",
        "operator_opt_in_env": "PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION",
        "production_safe": False,
    }
    container_reference_schema: JsonSchema = {
        "type": "string",
        "maxLength": 350,
        "pattern": (
            r"^(?![\s\S]*[\x00-\x20\x7f])"
            r"(?!(?:containers-storage|docker|docker-archive|dir|oci|oci-archive):)"
            r"[A-Za-z0-9][A-Za-z0-9._/-]{0,220}(?::[A-Za-z0-9_.-]{1,128})?$"
        ),
    }
    tools = [
        _tool(
            "workspace.stat",
            "Inspect workspace path",
            "Return bounded metadata and a SHA-256 digest for an authorized path.",
            _object({"path": PATH}, ["path"]),
        ),
        _tool(
            "workspace.search",
            "Search workspace text",
            "Search bounded UTF-8 workspace files with literal or regular-expression matching.",
            _object(
                {
                    "query": {"type": "string", "minLength": 1, "maxLength": 10_000},
                    "path": PATH,
                    "glob": {"type": "string", "minLength": 1, "maxLength": 500},
                    "regex": BOOL,
                    "case_sensitive": BOOL,
                    "limit": LIMIT,
                },
                ["query"],
            ),
        ),
        _tool(
            "workspace.patch",
            "Apply text patch",
            "Atomically apply bounded standard unified-diff hunks or exact-match replacements to one authorized file, optionally guarded by its expected digest.",
            {
                "oneOf": [
                    _object(
                        {
                            "path": PATH,
                            "expected_sha256": {
                                "type": "string",
                                "pattern": "^[0-9a-f]{64}$",
                            },
                            "unified_diff": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 2_000_000,
                            },
                        },
                        ["path", "unified_diff"],
                    ),
                    _object(
                        {
                            "path": PATH,
                            "expected_sha256": {
                                "type": "string",
                                "pattern": "^[0-9a-f]{64}$",
                            },
                            "replacements": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 100,
                                "items": _object(
                                    {
                                        "old": TEXT,
                                        "new": TEXT,
                                        "count": {
                                            "type": "integer",
                                            "minimum": 1,
                                            "maximum": 10000,
                                        },
                                    },
                                    ["old", "new"],
                                ),
                            },
                        },
                        ["path", "replacements"],
                    ),
                ]
            },
            side_effect="workspace_write",
        ),
        _tool(
            "workspace.mkdir",
            "Create workspace directory",
            "Create an authorized directory tree without following symbolic links.",
            _object({"path": PATH, "exist_ok": BOOL}, ["path"]),
            side_effect="workspace_write",
        ),
        _tool(
            "workspace.move",
            "Move workspace path",
            "Move one authorized file or directory without implicit overwrite.",
            _object(path_pair, ["source_path", "target_path", "overwrite"]),
            side_effect="workspace_write",
        ),
        _tool(
            "workspace.copy",
            "Copy workspace path",
            "Copy one bounded authorized file or directory without following symbolic links.",
            _object(path_pair, ["source_path", "target_path", "overwrite"]),
            side_effect="workspace_write",
        ),
        _tool(
            "workspace.trash",
            "Move path to workspace trash",
            "Move one path into the recoverable .harness/trash area; this does not permanently delete it.",
            _object({"path": PATH}, ["path"]),
            side_effect="workspace_write",
        ),
        _tool(
            "archive.inspect",
            "Inspect archive",
            "List bounded ZIP or TAR archive members without extracting them.",
            _object({"path": PATH, "limit": LIMIT}, ["path"]),
        ),
        _tool(
            "archive.create",
            "Create archive",
            "Create a ZIP or TAR.GZ archive from explicitly authorized workspace paths.",
            _object(
                {
                    "paths": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 500,
                        "uniqueItems": True,
                        "items": PATH,
                    },
                    "target_path": PATH,
                    "format": {"enum": ["zip", "tar.gz"]},
                    "overwrite": BOOL,
                },
                ["paths", "target_path", "format", "overwrite"],
            ),
            side_effect="workspace_write",
            timeout=60,
        ),
        _tool(
            "archive.extract",
            "Extract archive",
            "Safely extract a bounded ZIP or TAR archive below an authorized target directory.",
            _object(
                {"path": PATH, "target_path": PATH, "overwrite": BOOL},
                ["path", "target_path", "overwrite"],
            ),
            side_effect="workspace_write",
            timeout=60,
        ),
        _tool(
            "artifact.list",
            "List artifacts",
            "List artifacts owned by the current run or workspace.",
            _object({"scope": {"enum": ["run", "workspace"]}}),
        ),
        _tool(
            "artifact.read",
            "Read artifact",
            "Read bounded text or base64 artifact content after ownership validation.",
            _object({"artifact_id": PATH}, ["artifact_id"]),
        ),
        _tool(
            "artifact.create",
            "Create artifact",
            "Create an immutable artifact record from bounded text or base64 content.",
            _object(artifact_content, ["name", "media_type", "content"]),
            side_effect="workspace_write",
        ),
        _tool(
            "artifact.update",
            "Version artifact",
            "Create a new immutable artifact version linked to an existing artifact.",
            _object({"artifact_id": PATH, **artifact_content}, ["artifact_id", "content"]),
            side_effect="workspace_write",
        ),
        _tool(
            "artifact.compare",
            "Compare artifacts",
            "Produce a bounded unified diff for two text artifacts.",
            _object(
                {
                    "left_artifact_id": PATH,
                    "right_artifact_id": PATH,
                    "context": {"type": "integer", "minimum": 0, "maximum": 20},
                },
                ["left_artifact_id", "right_artifact_id"],
            ),
        ),
        _tool(
            "artifact.export",
            "Export artifact",
            "Copy an artifact into the authorized workspace with explicit overwrite behavior.",
            _object(
                {"artifact_id": PATH, "path": PATH, "overwrite": BOOL},
                ["artifact_id", "path", "overwrite"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "widget.create",
            "Create interactive widget",
            "Validate and create a host-rendered interactive choice widget artifact.",
            _object(
                {
                    "name": artifact_content["name"],
                    "manifest": {"type": "object", "additionalProperties": True},
                },
                ["name", "manifest"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "widget.update",
            "Version interactive widget",
            "Validate and create a new version of an interactive widget artifact.",
            _object(
                {
                    "artifact_id": PATH,
                    "name": artifact_content["name"],
                    "manifest": {"type": "object", "additionalProperties": True},
                },
                ["artifact_id", "manifest"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "memory.list",
            "List workspace memory",
            "List bounded durable memories, optionally filtered by namespace and state.",
            _object(
                {
                    "query": {"type": "string", "maxLength": 10_000},
                    "namespace": {"type": "string", "maxLength": 200},
                    "limit": LIMIT,
                }
            ),
        ),
        _tool(
            "memory.create",
            "Propose memory",
            "Create a durable memory candidate with source references.",
            _object(
                {
                    "namespace": {"type": "string", "minLength": 1, "maxLength": 200},
                    "kind": {"type": "string", "minLength": 1, "maxLength": 100},
                    "content": {"type": "string", "minLength": 1, "maxLength": 100_000},
                    "source_refs": {
                        "type": "array",
                        "maxItems": 100,
                        "items": {"type": "string", "maxLength": 4096},
                    },
                    "metadata": {"type": "object", "additionalProperties": True},
                },
                ["namespace", "kind", "content"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "memory.update",
            "Update memory",
            "Edit a workspace memory or perform the explicit accept/archive state transition.",
            {
                "oneOf": [
                    _object(
                        {
                            "action": {"const": "update"},
                            "memory_id": PATH,
                            "namespace": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                            "kind": {"type": "string", "minLength": 1, "maxLength": 100},
                            "content": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 100_000,
                            },
                            "state": {"enum": ["candidate", "accepted", "archived"]},
                        },
                        ["memory_id", "namespace", "kind", "content", "state"],
                    ),
                    _object(
                        {
                            "action": {"enum": ["accept", "archive"]},
                            "memory_id": PATH,
                        },
                        ["action", "memory_id"],
                    ),
                ]
            },
            side_effect="workspace_write",
        ),
        _tool(
            "memory.delete",
            "Remove memory",
            "Remove one memory after active-workspace ownership validation.",
            _object({"memory_id": PATH}, ["memory_id"]),
            side_effect="destructive",
        ),
        _tool(
            "context.inspect",
            "Inspect context manifests",
            "Inspect context manifests created for the current run.",
            _object({"context_id": PATH, "limit": LIMIT}),
        ),
        _tool(
            "context.search",
            "Search context manifests",
            "Search current-run context manifest content.",
            _object(
                {"query": {"type": "string", "minLength": 1, "maxLength": 10_000}, "limit": LIMIT},
                ["query"],
            ),
        ),
        _tool(
            "context.add_source",
            "Propose context source",
            "Extract an authorized workspace document or text artifact into reviewable candidate memory; it is never injected before acceptance.",
            {
                "oneOf": [
                    _object(
                        {
                            "path": PATH,
                            "label": {"type": "string", "maxLength": 500},
                            "namespace": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                            "max_chars": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100_000,
                            },
                        },
                        ["path"],
                    ),
                    _object(
                        {
                            "artifact_id": PATH,
                            "label": {"type": "string", "maxLength": 500},
                            "namespace": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 200,
                            },
                            "max_chars": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100_000,
                            },
                        },
                        ["artifact_id"],
                    ),
                ]
            },
            side_effect="workspace_write",
            metadata={"parser_isolation": "stdlib_bounded_text_only"},
        ),
        _tool(
            "conversation.search",
            "Search conversation",
            "Search durable messages and agent messages inside the current run.",
            _object(
                {"query": {"type": "string", "minLength": 1, "maxLength": 10_000}, "limit": LIMIT},
                ["query"],
            ),
        ),
        _tool(
            "conversation.read",
            "Read conversation",
            "Read a bounded current-run conversation transcript from canonical events and agent messages.",
            _object({"limit": LIMIT}),
        ),
        _tool(
            "run.inspect",
            "Inspect active run",
            "Inspect the current run, task summary, costs, and state.",
            _object({}),
        ),
        _tool(
            "team.status",
            "Inspect active teams",
            "Inspect teams and member states in the current run.",
            _object({}),
        ),
        _tool(
            "execution.inspect",
            "Inspect executions",
            "Inspect bounded execution jobs in the current run.",
            _object({"state": {"type": "string", "maxLength": 100}, "limit": LIMIT}),
        ),
        _tool(
            "schedule.inspect",
            "Inspect schedules",
            "List schedules for the active workspace or inspect one schedule by ID.",
            _object({"schedule_id": PATH, "include_archived": BOOL}),
        ),
        _tool(
            "schedule.manage",
            "Manage schedule",
            "Create, update, pause, resume, archive, or immediately dispatch a schedule through the validated scheduling service.",
            {
                "oneOf": [
                    _object(
                        {"action": {"const": "create"}, **schedule_fields},
                        ["action", "title", "prompt", "agent_definition_id", "schedule"],
                    ),
                    _object(
                        {
                            "action": {"const": "update"},
                            "schedule_id": PATH,
                            "changes": _object(schedule_fields),
                        },
                        ["action", "schedule_id", "changes"],
                    ),
                    _object(
                        {
                            "action": {"enum": ["pause", "resume", "archive", "run_now"]},
                            "schedule_id": PATH,
                        },
                        ["action", "schedule_id"],
                    ),
                ]
            },
            side_effect="host_control",
            timeout=60,
        ),
        _tool(
            "agent.inspect",
            "Inspect run agents",
            "Inspect current-run agent instances and their effective tool grants.",
            _object({"agent_instance_id": PATH}),
        ),
        _tool(
            "agent.message",
            "Message agent",
            "Queue a durable message to a current-run agent; delivery is handled by the runtime message bus.",
            _object(
                {
                    "recipient_agent_instance_id": PATH,
                    "message_type": {
                        "enum": [
                            "request",
                            "reply",
                            "delegate",
                            "inform",
                            "challenge",
                            "review",
                            "handoff",
                            "broadcast",
                            "final",
                        ]
                    },
                    "content": {"type": "string", "minLength": 1, "maxLength": 200_000},
                    "task_id": PATH,
                },
                ["recipient_agent_instance_id", "message_type", "content"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "agent.wait",
            "Wait for agent",
            "Wait up to 30 seconds for a current-run agent to reach a terminal state.",
            _object(
                {
                    "agent_instance_id": PATH,
                    "timeout_seconds": {"type": "number", "minimum": 0, "maximum": 30},
                },
                ["agent_instance_id"],
            ),
            timeout=35,
        ),
        _tool(
            "agent.cancel",
            "Cancel idle agent",
            "Cancel a created or waiting current-run agent. Running agents require the runtime cancellation path.",
            _object(
                {
                    "agent_instance_id": PATH,
                    "reason": {"type": "string", "maxLength": 2_000},
                },
                ["agent_instance_id"],
            ),
            side_effect="host_control",
        ),
        _tool(
            "code.search",
            "Search source code",
            "Search source text with language-aware file filtering and bounded context.",
            _object(
                {
                    "query": {"type": "string", "minLength": 1, "maxLength": 10_000},
                    "path": PATH,
                    "language": {
                        "enum": [
                            "any",
                            "python",
                            "javascript",
                            "typescript",
                            "json",
                            "yaml",
                            "markdown",
                            "rust",
                            "go",
                        ]
                    },
                    "regex": BOOL,
                    "limit": LIMIT,
                },
                ["query"],
            ),
        ),
        _tool(
            "code.symbols",
            "Index code symbols",
            "Extract bounded definitions from Python ASTs and conservative text fallbacks.",
            _object({"path": PATH, "query": {"type": "string", "maxLength": 500}, "limit": LIMIT}),
        ),
        _tool(
            "code.references",
            "Find code references",
            "Find exact identifier references with definition labels across bounded source files.",
            _object(
                {
                    "symbol": {
                        "type": "string",
                        "pattern": "^[A-Za-z_$][A-Za-z0-9_$]{0,255}$",
                    },
                    "path": PATH,
                    "language": {
                        "enum": [
                            "any",
                            "python",
                            "javascript",
                            "typescript",
                            "json",
                            "yaml",
                            "markdown",
                            "rust",
                            "go",
                        ]
                    },
                    "limit": LIMIT,
                },
                ["symbol"],
            ),
        ),
        _tool(
            "code.diagnostics",
            "Check source diagnostics",
            "Parse Python, JSON, and YAML files and return concrete syntax diagnostics.",
            _object({"path": PATH, "limit": LIMIT}),
        ),
        _tool(
            "git.status",
            "Inspect Git status",
            "Return porcelain status and branch metadata for the workspace repository.",
            _object({}),
            requirements=("git",),
        ),
        _tool(
            "git.log",
            "Inspect Git history",
            "Return bounded structured Git commit history.",
            _object({"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "path": PATH}),
            requirements=("git",),
        ),
        _tool(
            "git.show",
            "Inspect Git object",
            "Show a bounded commit or file revision without changing the worktree.",
            _object(
                {"revision": {"type": "string", "minLength": 1, "maxLength": 500}, "path": PATH},
                ["revision"],
            ),
            requirements=("git",),
        ),
        _tool(
            "git.blame",
            "Inspect Git blame",
            "Return bounded porcelain blame for one workspace file.",
            _object(
                {
                    "path": PATH,
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                ["path"],
            ),
            requirements=("git",),
        ),
        _tool(
            "git.branches",
            "List Git branches",
            "List local and remote branch references without checkout.",
            _object({}),
            requirements=("git",),
        ),
        _tool(
            "git.stage",
            "Stage Git paths",
            "Stage explicitly named workspace paths; no wildcard expansion or deletion mode.",
            _object(
                {
                    "paths": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 200,
                        "uniqueItems": True,
                        "items": PATH,
                    }
                },
                ["paths"],
            ),
            side_effect="workspace_write",
            requirements=("git",),
        ),
        _tool(
            "git.commit",
            "Create local Git commit",
            "Create a local commit from the existing index; never pushes or rewrites history.",
            _object(
                {"message": {"type": "string", "minLength": 1, "maxLength": 10_000}}, ["message"]
            ),
            side_effect="workspace_write",
            requirements=("git",),
        ),
        _tool(
            "container.inspect",
            "Inspect local container image",
            "Return curated non-secret metadata for a local image through the configured rootless Podman backend; it never pulls.",
            _object(
                {"image": container_reference_schema},
                ["image"],
            ),
            capability_health="available" if podman_configured else "unavailable",
            metadata={
                "execution_isolation": "rootless_podman",
                "runtime_requirements": ["configured_podman_backend"],
            },
            enabled=podman_configured,
        ),
        _tool(
            "container.build",
            "Build local container image",
            "Build a workspace Containerfile with rootless Podman, network denied, pulls disabled, hooks disabled, and no host volumes.",
            _object(
                {
                    "context_path": PATH,
                    "containerfile": PATH,
                    "tag": container_reference_schema,
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 600,
                    },
                },
                ["tag"],
            ),
            side_effect="host_control",
            timeout=600,
            capability_health="available" if podman_configured else "unavailable",
            metadata={
                "execution_isolation": "rootless_podman_build_network_none",
                "runtime_requirements": ["configured_podman_backend"],
            },
            enabled=podman_configured,
        ),
        _tool(
            "container.test",
            "Test local container image",
            "Run a bounded argv inside a local image using rootless Podman with no network, read-only rootfs, no capabilities, and fixed resource limits.",
            _object(
                {
                    "image": container_reference_schema,
                    "command": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 200,
                        "items": {"type": "string", "maxLength": 10_000},
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 300,
                    },
                },
                ["image", "command"],
            ),
            side_effect="host_control",
            timeout=300,
            capability_health="available" if podman_configured else "unavailable",
            metadata={
                "execution_isolation": "rootless_podman_run_network_none",
                "runtime_requirements": ["configured_podman_backend"],
            },
            enabled=podman_configured,
        ),
        _tool(
            "process.start",
            "Start background process",
            "Start an allowlisted argument-vector process rooted in the workspace.",
            _object(
                {
                    "argv": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 200,
                        "items": {"type": "string", "maxLength": 10_000},
                    },
                    "cwd": PATH,
                    "env": {
                        "type": "object",
                        "maxProperties": 100,
                        "additionalProperties": {"type": "string", "maxLength": 10_000},
                    },
                },
                ["argv"],
            ),
            side_effect="host_control",
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "process.status",
            "Inspect process",
            "Inspect one or all processes started by this native executor.",
            _object({"process_id": PATH}),
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "process.logs",
            "Read process logs",
            "Read bounded stdout and stderr tails for a managed process.",
            _object(
                {
                    "process_id": PATH,
                    "max_bytes": {"type": "integer", "minimum": 1, "maximum": 2_000_000},
                },
                ["process_id"],
            ),
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "process.input",
            "Write process input",
            "Write bounded UTF-8 input to a managed process stdin.",
            _object(
                {
                    "process_id": PATH,
                    "content": {"type": "string", "maxLength": 100_000},
                    "close": BOOL,
                },
                ["process_id", "content"],
            ),
            side_effect="host_control",
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "process.stop",
            "Stop process",
            "Terminate one process started by this executor, escalating to kill after a short timeout.",
            _object({"process_id": PATH}, ["process_id"]),
            side_effect="host_control",
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "test.discover",
            "Discover project tests",
            "Discover bounded pytest, unittest, and JavaScript test declarations without executing them.",
            _object({"path": PATH, "limit": LIMIT}),
        ),
        _tool(
            "quality.run",
            "Run quality check",
            "Run one allowlisted quality command (pytest, ruff, mypy, npm test/check, or compileall).",
            _object(
                {
                    "check": {
                        "enum": ["pytest", "ruff", "mypy", "npm-test", "npm-check", "compileall"]
                    },
                    "paths": {"type": "array", "maxItems": 100, "items": PATH},
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300},
                },
                ["check"],
            ),
            side_effect="host_control",
            timeout=300,
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "document.extract",
            "Extract document text",
            "Extract bounded text from UTF-8 text, source, structured-text, or HTML files using stdlib-only parsers.",
            _object(
                {
                    "path": PATH,
                    "max_chars": {"type": "integer", "minimum": 1, "maximum": 2_000_000},
                },
                ["path"],
            ),
            metadata={"parser_isolation": "stdlib_bounded_text_only"},
        ),
        ToolManifest(
            name="document.ocr",
            version="1.0.0",
            title="OCR document image",
            description=(
                "Extract bounded text from one raster image with Tesseract inside the "
                "configured rootless Podman worker. PDF conversion is intentionally not "
                "performed by the API host."
            ),
            source="native",
            input_schema=_object(
                {
                    "path": PATH,
                    "language": {"enum": ["eng"]},
                },
                ["path"],
            ),
            output_schema=STRICT_RESULT,
            execution_backend="sandbox",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=120,
            resource_profile={"cpu": 2, "memory_mb": 2048, "pids": 64, "disk_mb": 512},
            filesystem_scope={"read": ["workspace:**"], "write": []},
            network_scope={"profile": "deny"},
            trust="untrusted",
            metadata={
                "sandbox_adapter": "media_runner",
                "media_action": "ocr",
                "capability_health": "available" if podman_configured else "unavailable",
                "parser_isolation": "validated_rootless_podman_worker",
                "runtime_requirements": [
                    "configured_podman_backend",
                    "tesseract",
                    "punty.tools.media_runner",
                ],
            },
            enabled=podman_configured,
        ),
        _tool(
            "document.compare",
            "Compare documents",
            "Extract and compare two stdlib-supported text documents with a bounded unified diff.",
            _object(
                {
                    "left_path": PATH,
                    "right_path": PATH,
                    "context": {"type": "integer", "minimum": 0, "maximum": 20},
                },
                ["left_path", "right_path"],
            ),
            metadata={"parser_isolation": "stdlib_bounded_text_only"},
        ),
        _tool(
            "document.compose",
            "Compose document",
            "Create a bounded Markdown document without invoking an external document parser.",
            _object(
                {
                    "content": TEXT,
                    "path": PATH,
                    "format": {"const": "markdown"},
                    "overwrite": BOOL,
                },
                ["content", "path", "format", "overwrite"],
            ),
            side_effect="workspace_write",
            timeout=60,
            metadata={"parser_isolation": "stdlib_text_write_only"},
        ),
        _tool(
            "spreadsheet.query",
            "Query spreadsheet",
            "Read bounded CSV or TSV rows with filtering, sorting, and projection.",
            _object(
                {
                    "path": PATH,
                    "columns": {
                        "type": "array",
                        "maxItems": 200,
                        "items": {"type": "string", "maxLength": 500},
                    },
                    "where": _object(
                        {
                            "column": {"type": "string", "maxLength": 500},
                            "operator": {
                                "enum": ["eq", "ne", "contains", "gt", "gte", "lt", "lte"]
                            },
                            "value": {},
                        },
                        ["column", "operator", "value"],
                    ),
                    "sort_by": {"type": "string", "maxLength": 500},
                    "descending": BOOL,
                    "limit": LIMIT,
                },
                ["path"],
            ),
            metadata={"parser_isolation": "stdlib_csv_only"},
        ),
        _tool(
            "spreadsheet.transform",
            "Transform spreadsheet",
            "Select, rename, and filter CSV-compatible data into a new CSV file.",
            _object(
                {
                    "path": PATH,
                    "target_path": PATH,
                    "columns": {
                        "type": "array",
                        "maxItems": 200,
                        "items": {"type": "string", "maxLength": 500},
                    },
                    "rename": {
                        "type": "object",
                        "maxProperties": 200,
                        "additionalProperties": {"type": "string", "maxLength": 500},
                    },
                    "where": _object(
                        {
                            "column": {"type": "string", "maxLength": 500},
                            "operator": {
                                "enum": ["eq", "ne", "contains", "gt", "gte", "lt", "lte"]
                            },
                            "value": {},
                        },
                        ["column", "operator", "value"],
                    ),
                    "overwrite": BOOL,
                },
                ["path", "target_path", "overwrite"],
            ),
            side_effect="workspace_write",
            metadata={"parser_isolation": "stdlib_csv_only"},
        ),
        _tool(
            "spreadsheet.edit",
            "Edit spreadsheet cells",
            "Apply explicit A1 cell or formula edits to CSV, TSV, or XLSX and write a new workbook without evaluating formulas.",
            _object(
                {
                    "path": PATH,
                    "target_path": PATH,
                    "sheet": {"type": "string", "minLength": 1, "maxLength": 255},
                    "edits": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 1000,
                        "items": {
                            "oneOf": [
                                _object(
                                    {
                                        "cell": {
                                            "type": "string",
                                            "pattern": "^[A-Za-z]{1,3}[1-9][0-9]{0,6}$",
                                        },
                                        "value": {"type": ["string", "number", "boolean", "null"]},
                                    },
                                    ["cell", "value"],
                                ),
                                _object(
                                    {
                                        "cell": {
                                            "type": "string",
                                            "pattern": "^[A-Za-z]{1,3}[1-9][0-9]{0,6}$",
                                        },
                                        "formula": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 10_000,
                                        },
                                    },
                                    ["cell", "formula"],
                                ),
                            ]
                        },
                    },
                    "overwrite": BOOL,
                },
                ["path", "target_path", "edits", "overwrite"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "data.profile",
            "Profile dataset",
            "Compute null, distinct, numeric, and sample statistics for CSV or JSON records.",
            _object(
                {"path": PATH, "limit": {"type": "integer", "minimum": 1, "maximum": 100_000}},
                ["path"],
            ),
        ),
        _tool(
            "data.query",
            "Query dataset",
            "Run one read-only SELECT statement against a bounded CSV or JSON dataset in an in-memory SQLite database.",
            _object(
                {
                    "path": PATH,
                    "sql": {"type": "string", "minLength": 1, "maxLength": 100_000},
                    "limit": LIMIT,
                },
                ["path", "sql"],
            ),
        ),
        _tool(
            "data.transform",
            "Transform dataset",
            "Apply a bounded declarative filter/project/rename transformation and write JSON or CSV.",
            _object(
                {
                    "path": PATH,
                    "target_path": PATH,
                    "format": {"enum": ["json", "csv"]},
                    "columns": {
                        "type": "array",
                        "maxItems": 200,
                        "items": {"type": "string", "maxLength": 500},
                    },
                    "rename": {
                        "type": "object",
                        "maxProperties": 200,
                        "additionalProperties": {"type": "string", "maxLength": 500},
                    },
                    "where": _object(
                        {
                            "column": {"type": "string", "maxLength": 500},
                            "operator": {
                                "enum": ["eq", "ne", "contains", "gt", "gte", "lt", "lte"]
                            },
                            "value": {},
                        },
                        ["column", "operator", "value"],
                    ),
                    "overwrite": BOOL,
                },
                ["path", "target_path", "format", "overwrite"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "chart.render",
            "Render data chart",
            "Render a self-contained accessible SVG bar, line, or scatter chart from inline values or a dataset.",
            _object(
                {
                    "path": PATH,
                    "target_path": PATH,
                    "kind": {"enum": ["bar", "line", "scatter"]},
                    "x_column": {"type": "string", "minLength": 1, "maxLength": 500},
                    "y_column": {"type": "string", "minLength": 1, "maxLength": 500},
                    "title": {"type": "string", "maxLength": 500},
                    "overwrite": BOOL,
                },
                ["path", "target_path", "kind", "x_column", "y_column", "overwrite"],
            ),
            side_effect="workspace_write",
        ),
        _tool(
            "corpus.index",
            "Index workspace corpus",
            "Extract and chunk explicitly selected workspace documents into a local, inspectable JSON corpus index.",
            _object(
                {
                    "paths": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 500,
                        "uniqueItems": True,
                        "items": PATH,
                    },
                    "index_name": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,100}$"},
                    "chunk_chars": {"type": "integer", "minimum": 200, "maximum": 20_000},
                },
                ["paths", "index_name"],
            ),
            side_effect="workspace_write",
            timeout=120,
            metadata={"parser_isolation": "stdlib_bounded_text_only"},
        ),
        _tool(
            "corpus.search",
            "Search workspace corpus",
            "Rank corpus chunks with deterministic token-frequency scoring and exact source offsets.",
            _object(
                {
                    "index_name": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,100}$"},
                    "query": {"type": "string", "minLength": 1, "maxLength": 10_000},
                    "limit": LIMIT,
                },
                ["index_name", "query"],
            ),
        ),
        _tool(
            "experiment.run",
            "Run recorded experiment",
            "Run one bounded quality check and persist reproducible timing, revision, metadata, and command evidence.",
            _object(
                {
                    "name": {"type": "string", "minLength": 1, "maxLength": 200},
                    "check": {
                        "enum": ["pytest", "ruff", "mypy", "npm-test", "npm-check", "compileall"]
                    },
                    "paths": {"type": "array", "maxItems": 100, "items": PATH},
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300},
                    "metadata": {"type": "object", "additionalProperties": True},
                },
                ["name", "check"],
            ),
            side_effect="host_control",
            timeout=300,
            capability_health=unsafe_local_health,
            metadata=unsafe_local_metadata,
            enabled=unsafe_local_execution,
        ),
        _tool(
            "experiment.compare",
            "Compare experiments",
            "Compare two durable workspace experiment records and their exit, timing, revision, and output evidence.",
            _object(
                {
                    "left_experiment_id": {
                        "type": "string",
                        "pattern": "^experiment_[0-9a-f]{20}$",
                    },
                    "right_experiment_id": {
                        "type": "string",
                        "pattern": "^experiment_[0-9a-f]{20}$",
                    },
                },
                ["left_experiment_id", "right_experiment_id"],
            ),
        ),
        ToolManifest(
            name="media.inspect",
            version="1.0.0",
            title="Inspect media",
            description=(
                "Return curated format and stream metadata from FFprobe running inside "
                "the configured rootless Podman worker; embedded tags are omitted."
            ),
            source="native",
            input_schema=_object({"path": PATH}, ["path"]),
            output_schema=STRICT_RESULT,
            execution_backend="sandbox",
            side_effect="read_only",
            idempotency="idempotent",
            retry_safe=True,
            timeout_seconds=60,
            resource_profile={"cpu": 1, "memory_mb": 1024, "pids": 64, "disk_mb": 256},
            filesystem_scope={"read": ["workspace:**"], "write": []},
            network_scope={"profile": "deny"},
            trust="untrusted",
            metadata={
                "sandbox_adapter": "media_runner",
                "media_action": "inspect",
                "capability_health": "available" if podman_configured else "unavailable",
                "parser_isolation": "validated_rootless_podman_worker",
                "runtime_requirements": [
                    "configured_podman_backend",
                    "ffprobe",
                    "punty.tools.media_runner",
                ],
            },
            enabled=podman_configured,
        ),
        ToolManifest(
            name="media.transform",
            version="1.0.0",
            title="Transform media",
            description=(
                "Transcode MP4/WebM, extract WAV audio or a thumbnail, or losslessly trim "
                "media with a fixed FFmpeg command inside the rootless Podman worker."
            ),
            source="native",
            input_schema=_object(
                {
                    "path": PATH,
                    "target_path": PATH,
                    "operation": {"enum": ["transcode", "audio", "thumbnail", "trim"]},
                    "start_seconds": {"type": "number", "minimum": 0, "maximum": 86400},
                    "duration_seconds": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 86400,
                    },
                    "width": {"type": "integer", "minimum": 16, "maximum": 7680},
                    "height": {"type": "integer", "minimum": 16, "maximum": 4320},
                    "overwrite": BOOL,
                },
                ["path", "target_path", "operation", "overwrite"],
            ),
            output_schema=STRICT_RESULT,
            execution_backend="sandbox",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=300,
            resource_profile={"cpu": 2, "memory_mb": 2048, "pids": 128, "disk_mb": 1024},
            filesystem_scope={"read": ["workspace:**"], "write": ["workspace:**"]},
            network_scope={"profile": "deny"},
            trust="untrusted",
            metadata={
                "sandbox_adapter": "media_runner",
                "media_action": "transform",
                "capability_health": "available" if podman_configured else "unavailable",
                "parser_isolation": "validated_rootless_podman_worker",
                "runtime_requirements": [
                    "configured_podman_backend",
                    "ffmpeg",
                    "punty.tools.media_runner",
                ],
            },
            enabled=podman_configured,
        ),
        ToolManifest(
            name="video.frames",
            version="1.0.0",
            title="Extract video frames",
            description=(
                "Extract at most 100 bounded JPEG frames with fixed FFmpeg filters and "
                "protocol controls inside the rootless Podman worker."
            ),
            source="native",
            input_schema=_object(
                {
                    "path": PATH,
                    "target_dir": PATH,
                    "start_seconds": {"type": "number", "minimum": 0, "maximum": 86400},
                    "interval_seconds": {
                        "type": "number",
                        "minimum": 0.1,
                        "maximum": 3600,
                    },
                    "max_frames": {"type": "integer", "minimum": 1, "maximum": 100},
                    "width": {"type": "integer", "minimum": 16, "maximum": 7680},
                    "height": {"type": "integer", "minimum": 16, "maximum": 4320},
                    "overwrite": BOOL,
                },
                ["path", "target_dir", "overwrite"],
            ),
            output_schema=STRICT_RESULT,
            execution_backend="sandbox",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=300,
            resource_profile={"cpu": 2, "memory_mb": 2048, "pids": 128, "disk_mb": 1024},
            filesystem_scope={"read": ["workspace:**"], "write": ["workspace:**"]},
            network_scope={"profile": "deny"},
            trust="untrusted",
            metadata={
                "sandbox_adapter": "media_runner",
                "media_action": "frames",
                "capability_health": "available" if podman_configured else "unavailable",
                "parser_isolation": "validated_rootless_podman_worker",
                "runtime_requirements": [
                    "configured_podman_backend",
                    "ffmpeg",
                    "punty.tools.media_runner",
                ],
            },
            enabled=podman_configured,
        ),
        ToolManifest(
            name="notebook.execute",
            version="1.0.0",
            title="Execute Python notebook",
            description=(
                "Execute bounded JSON code cells in one Python process inside the configured "
                "sandbox and write a new notebook with captured outputs. Raw argv is never accepted."
            ),
            source="native",
            input_schema=_object(
                {
                    "path": PATH,
                    "output_path": PATH,
                    "kernel": {"const": "python"},
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 300,
                    },
                    "parameters": {
                        "type": "object",
                        "maxProperties": 1000,
                        "additionalProperties": True,
                    },
                    "overwrite": BOOL,
                },
                ["path"],
            ),
            output_schema=STRICT_RESULT,
            execution_backend="sandbox",
            side_effect="workspace_write",
            idempotency="unknown",
            retry_safe=False,
            timeout_seconds=300,
            resource_profile={"cpu": 1, "memory_mb": 1024, "pids": 64},
            filesystem_scope={"read": ["workspace:**"], "write": ["workspace:**"]},
            network_scope={"profile": "deny"},
            trust="untrusted",
            metadata={
                "sandbox_adapter": "notebook_runner",
                "capability_health": "available" if podman_configured else "unavailable",
                "execution_isolation": "validated_rootless_podman_required",
                "runtime_requirements": ["python3", "punty.tools.notebook_runner"],
            },
            enabled=podman_configured,
        ),
        _tool(
            "secrets.list_refs",
            "List credential references",
            "List only declared credential reference names and configured status for explicitly granted connections; values are never decrypted or returned.",
            _object({"connection_id": PATH}),
        ),
        ToolManifest(
            name="secrets.use_lease",
            version="1.0.0",
            title="Validate credential lease",
            description=(
                "Bind one configured, declared credential reference to this governed "
                "connector invocation, prove it is usable, then discard it without exposing its value."
            ),
            source="native",
            input_schema=_object(
                {
                    "connection_id": PATH,
                    "ref": {
                        "type": "string",
                        "pattern": "^[A-Z][A-Z0-9_]{0,127}$",
                    },
                },
                ["connection_id", "ref"],
            ),
            output_schema={
                "type": "object",
                "required": [
                    "bound",
                    "ref",
                    "connection_id",
                    "lease_scope",
                    "value_exposed",
                ],
                "properties": {
                    "bound": {"const": True},
                    "ref": {"type": "string"},
                    "connection_id": {"type": "string"},
                    "lease_scope": {"type": "string"},
                    "value_exposed": {"const": False},
                },
                "additionalProperties": False,
            },
            execution_backend="connector",
            side_effect="credentialed_action",
            idempotency="idempotent_by_arguments",
            retry_safe=False,
            timeout_seconds=10,
            network_scope={"profile": "deny"},
            trust="untrusted",
            adapter="secret-lease",
            transport_config={"connection_argument": True},
            metadata={
                "connection_required": True,
                "capability_health": "available",
                "credential_values_exposed": False,
            },
        ),
    ]
    return [tool for tool in tools if tool is not None]


__all__ = ["native_extension_tools"]
