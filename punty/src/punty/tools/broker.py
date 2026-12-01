from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import jsonschema

from punty.domain import (
    AgentInstanceView,
    AgentState,
    ApprovalAuthoritySummary,
    ApprovalIntent,
    ApprovalResource,
    ApprovalState,
    ApprovalTarget,
    RunState,
    RunView,
    approval_request_sha256,
    approval_requested_event_payload,
)
from punty.errors import Conflict, NotFound, PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.execution.manager import ExecutionManager
from punty.execution.models import (
    ExecutionEnvelope,
    ExecutionResult,
    ExecutionState,
    ResourceLimits,
    WorkspaceMount,
    execution_envelope_projection,
    execution_result_for_audit,
    execution_result_projection,
)
from punty.hooks.enforcement import require_hook_continuation
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.hooks.service import HookService
from punty.ids import event_causation_id, new_id
from punty.models.redaction import redact, redact_text
from punty.policy.engine import PolicyEngine, attenuate_grants
from punty.policy.models import GrantSet
from punty.store.base import SqlStore
from punty.store.executor import offload, offload_in_transaction
from punty.time import iso_now
from punty.tools.models import (
    ToolConsentProjection,
    ToolInvocationView,
    ToolManifest,
    ToolRequest,
    WorkspacePlatformToolRequest,
    reject_sensitive_tool_arguments,
    validate_tool_value,
)
from punty.tools.platform import ToolPlatformService
from punty.tools.registry import ToolRegistry
from punty.workspace.authority import require_active_trusted_workspace
from punty.workspace.git_models import (
    GitRepositoryStatus,
    GitTrustState,
    GitWorktreeState,
)
from punty.workspace.git_repository import GitWorkspaceRepository

_SELECTOR_MISSING = object()


def _causal_link(
    raw_cause: str | None,
    payload: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    """Split a general cause reference into an event link plus payload provenance.

    ``EventAppend.causation_id`` is a link *into the journal*: only an ``evt_`` id may
    travel there. Producers legitimately hold other kinds of cause — a ``modelreq_``
    request id from the model gateway, a ``turn_`` id from the runtime, a Hook context's
    own cause — and forwarding those raw made every such append fail validation, which
    silently disabled run-scoped sandboxed Hook dispatch. Keep the reference as
    ``payload.cause_ref`` (the pattern established in ``memory/store.py``) so nothing is
    lost, and leave ``causation_id`` empty when it cannot be traversed.
    """

    linked = event_causation_id(raw_cause)
    if raw_cause is not None and linked is None:
        payload = {**payload, "cause_ref": raw_cause}
    return linked, payload


def _is_hook_runner(manifest: ToolManifest) -> bool:
    """Identify the fixed platform-internal project Hook execution port."""

    return manifest.metadata.get("sandbox_adapter") == "hook_runner"


def _require_safe_display_text(value: str, *, label: str) -> None:
    if redact_text(value) != value:
        raise PolicyDenied(f"{label} resembles credential material")


def _selector_value(arguments: dict[str, Any], path: str) -> Any:
    value: Any = arguments
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part, _SELECTOR_MISSING)
        elif isinstance(value, list) and part.isdigit():
            index = int(part)
            value = value[index] if index < len(value) else _SELECTOR_MISSING
        else:
            return _SELECTOR_MISSING
        if value is _SELECTOR_MISSING:
            return value
    return value


def _safe_selector_text(value: Any, *, path: str) -> str:
    if not isinstance(value, str | int | float | bool):
        raise PolicyDenied(f"Approval target selector {path!r} is not a bounded scalar")
    text = str(value).strip()
    if (
        not text
        or len(text) > 300
        or any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in text)
    ):
        raise PolicyDenied(f"Approval target selector {path!r} is not safe to display")
    if redact_text(text) != text:
        raise PolicyDenied(f"Approval target selector {path!r} resembles credential material")
    return text


def _fallback_consent_projection(
    manifest_name: str,
    arguments: dict[str, Any],
) -> ToolConsentProjection | None:
    """Conservative compatibility for standard, schema-named target references."""

    choices = (
        ("confirm_resource_id", "external_entity"),
        ("resource_id", "external_entity"),
        ("agent_instance_id", "agent"),
        ("recipient_agent_instance_id", "agent"),
        ("schedule_id", "schedule"),
        ("process_id", "process"),
        ("target_path", "workspace_path"),
        ("path", "workspace_path"),
        ("destination", "external_destination"),
        ("url", "external_destination"),
        ("connection_id", "external_account"),
        ("argv.0", "command"),
    )
    for path, target_type in choices:
        if _selector_value(arguments, path) is not _SELECTOR_MISSING:
            operation_path = (
                "operation"
                if isinstance(arguments.get("operation"), str)
                else "action"
                if isinstance(arguments.get("action"), str)
                else None
            )
            return ToolConsentProjection(
                target_type=target_type,  # type: ignore[arg-type]
                selector_paths=(path,),
                operation_path=operation_path,
                fingerprint_paths=("connection_id", "argv"),
                target_label=f"Affected target for {manifest_name}",
                review_summary=(
                    "Review the exact affected target and bounded authority before "
                    "authorizing this Tool execution."
                ),
            )
    return None


def _compile_tool_approval_target(
    manifest: ToolManifest,
    request: ToolRequest,
) -> tuple[ApprovalTarget, str]:
    projection = manifest.consent_projection
    if (
        projection is None
        and manifest.package_id is None
        and manifest.source in {"native", "builtin", "builtin-connector"}
    ):
        projection = _fallback_consent_projection(manifest.name, request.arguments)
    if projection is None:
        raise PolicyDenied(
            f"Tool {manifest.name!r} requires approval but has no complete safe "
            "consent target projection"
        )
    _require_safe_display_text(
        projection.review_summary,
        label="Tool consent review summary",
    )
    _require_safe_display_text(
        projection.target_label,
        label="Tool consent target label",
    )
    selected: dict[str, Any] = {}
    if projection.context is not None:
        context_values = {
            "workspace": request.workspace_id,
            "run": request.run_id,
            "agent": request.agent_instance_id,
        }
        selected[f"context.{projection.context}"] = context_values[projection.context]
    else:
        for path in projection.selector_paths:
            value = _selector_value(request.arguments, path)
            if value is _SELECTOR_MISSING:
                raise PolicyDenied(
                    f"Tool {manifest.name!r} approval target selector {path!r} is missing"
                )
            selected[path] = value
    display = " · ".join(_safe_selector_text(value, path=path) for path, value in selected.items())
    if len(display) > 500:
        raise PolicyDenied("Approval target projection exceeds its display bound")
    operation: str | None = None
    if projection.operation_path is not None:
        value = _selector_value(request.arguments, projection.operation_path)
        if value is _SELECTOR_MISSING:
            raise PolicyDenied("Approval target operation selector is missing")
        operation = _safe_selector_text(value, path=projection.operation_path)
    fingerprinted = dict(selected)
    for path in projection.fingerprint_paths:
        value = _selector_value(request.arguments, path)
        if value is not _SELECTOR_MISSING:
            fingerprinted[path] = value
    return (
        ApprovalTarget(
            type=projection.target_type,
            id=display,
            label=projection.target_label,
            operation=operation,
            selector_sha256=approval_request_sha256(fingerprinted),
        ),
        projection.review_summary,
    )


class ToolBroker:
    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        registry: ToolRegistry,
        policy: PolicyEngine,
        execution: ExecutionManager,
        sandbox_backend: str = "podman",
        platform: ToolPlatformService | None = None,
        hooks: HookService | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.registry = registry
        self.policy = policy
        self.execution = execution
        self.sandbox_backend = sandbox_backend
        self.platform = platform
        self.hooks = hooks
        self._git_records = GitWorkspaceRepository(store)
        self._continuation_dispatcher: Callable[[ToolInvocationView], Awaitable[None]] | None = None

    def bind_continuation_dispatcher(
        self, dispatcher: Callable[[ToolInvocationView], Awaitable[None]]
    ) -> None:
        self._continuation_dispatcher = dispatcher

    def _read_authority_snapshot(
        self,
        request: ToolRequest,
        grants: GrantSet,
    ) -> tuple[Any, Any, GrantSet]:
        """Resolve run, workspace trust, caller and live grants from one snapshot."""

        with self.store.unit_of_work():
            run = self.store.get_run(request.run_id)
            if request.workspace_id != run.workspace_id:
                raise PolicyDenied("Tool request workspace is outside the current run")
            require_active_trusted_workspace(
                self.store,
                run.workspace_id,
                operation="tool execution",
            )
            caller = self.store.get_agent_instance(request.agent_instance_id)
            if caller.run_id != run.id:
                raise PolicyDenied("Tool caller is outside the current run")
            self._require_live_run_and_agent(run, caller)
            # The broker never trusts a caller-supplied GrantSet as authority. Runtime
            # grants may further attenuate the current instance lineage, but cannot
            # mint a tool/connection/scope the live definitions and ceiling omit.
            return run, caller, attenuate_grants(grants, self._current_agent_grants(caller.id))

    async def authorize(
        self,
        request: ToolRequest,
        grants: GrantSet,
        *,
        _platform_internal: bool = False,
    ) -> tuple[ExecutionEnvelope | None, dict[str, object]]:
        # The authority read is taken as one consistent snapshot, off the event loop.
        # These are four separate reads feeding a single authorization decision; taken
        # individually they can disagree — workspace trust could be revoked between
        # reading the run and recomputing grants — so the decision would be made from
        # a state that never existed. One transaction closes that window, and
        # offloading the block rather than each call keeps it closed, because
        # SqlStore's transaction is thread-local.
        run, caller, grants = await offload_in_transaction(
            self.store, self._read_authority_snapshot, request, grants
        )
        manifest = self.registry.get(request.tool_name)
        if _platform_internal:
            if manifest.metadata.get("platform_internal") is not True:
                raise PolicyDenied(
                    f"Tool {manifest.name!r} is not a platform-internal execution port"
                )
            grants = grants.model_copy(update={"tools": {*grants.tools, manifest.name}})
        if not manifest.enabled:
            raise PolicyDenied(f"Tool {manifest.name!r} is disabled")
        if manifest.execution_backend == "sandbox" and self.sandbox_backend != "podman":
            raise PolicyDenied(
                f"Tool {manifest.name!r} requires the validated Podman sandbox; "
                "the local development executor is not an isolation boundary"
            )
        if not _is_hook_runner(manifest):
            # A Hook runner reads the workspace repository root it was pinned against
            # and never touches the caller's linked worktree, so it is deliberately not
            # coupled to that worktree's lease. Run/agent liveness and workspace trust
            # are still enforced above.
            self._require_linked_worktree_authority(
                request,
                caller,
                workspace_path=caller.workspace_path,
                worktree_id=caller.worktree_id,
                require_writable=bool(
                    manifest.filesystem_scope.get("write") and grants.writable_paths
                ),
            )
        # This must precede tool.requested, approval, and invocation persistence.
        # Credential values belong only in the encrypted connection vault. A
        # credential-bearing call deliberately leaves no durable trace at all, so it is
        # not given a refusal event.
        reject_sensitive_tool_arguments(request.arguments)
        try:
            validate_tool_value(request.arguments, manifest.input_schema)
        except jsonschema.ValidationError as error:
            # The credential screen above has already passed, so the refusal reason is
            # safe to record. Without this a schema-invalid model call left no evidence
            # anywhere: the operator saw only a failed run.
            await self._decision_event(
                request,
                "tool.denied",
                f"tool arguments do not satisfy the input schema: {error.message}"[:500],
            )
            raise
        encoded_arguments = json.dumps(
            request.arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        request_sha256 = approval_request_sha256(request.model_dump(mode="json"))
        await self._dispatch_hooks(
            LifecyclePoint.TOOL_BEFORE_AUTHORIZE,
            request,
            {
                "tool_call_id": request.tool_call_id,
                "tool": manifest.name,
                "version": manifest.version,
                "side_effect": manifest.side_effect,
                "execution_backend": manifest.execution_backend,
                "arguments": request.arguments,
            },
            operation=f"authorization of tool {manifest.name!r}",
        )
        requested_cause, requested_payload = _causal_link(
            request.causation_id,
            {
                "tool": manifest.name,
                "version": manifest.version,
                "side_effect": manifest.side_effect,
                "execution_backend": manifest.execution_backend,
                "argument_field_count": len(request.arguments),
                "argument_bytes": len(encoded_arguments),
                "request_sha256": request_sha256,
                **(
                    {"provider_call_id": request.provider_call_id}
                    if request.provider_call_id
                    else {}
                ),
            },
        )
        await self.journal.append(
            EventAppend(
                event_kind="tool.requested",
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=request.agent_instance_id,
                aggregate=AggregateRef(type="tool_call", id=request.tool_call_id),
                actor=Actor(type="agent", id=request.agent_instance_id),
                payload=requested_payload,
                correlation_id=request.correlation_id,
                causation_id=requested_cause,
            )
        )
        needs_network = manifest.network_scope.get("profile", "deny") != "deny" or (
            manifest.execution_backend in {"connector", "http", "mcp"}
            and manifest.side_effect
            in {"external_read", "external_write", "credentialed_action", "destructive"}
        )
        decision = self.policy.evaluate_tool(
            grants, manifest.name, manifest.side_effect, needs_network
        )
        if not decision.allowed and not decision.requires_approval:
            await self._decision_event(request, "tool.denied", decision.reason)
            return None, {
                "allowed": False,
                "requires_approval": False,
                "reason": decision.reason,
            }
        envelope = self._envelope(request, grants, caller.workspace_path, caller.worktree_id)
        if decision.requires_approval:
            # Important: an approvalable policy decision is not authorization. The
            # envelope is persisted for later resumption and is never executed here.
            await self._decision_event(request, "tool.approval_required", decision.reason)
            return envelope, {
                "allowed": False,
                "policy_allowed": decision.allowed,
                "requires_approval": True,
                "reason": decision.reason,
            }
        await self._decision_event(request, "tool.authorized", decision.reason)
        return envelope, {
            "allowed": True,
            "requires_approval": False,
            "reason": decision.reason,
        }

    def _envelope(
        self,
        request: ToolRequest,
        grants: GrantSet,
        workspace_path: str | None,
        worktree_id: str | None = None,
    ) -> ExecutionEnvelope:
        manifest = self.registry.get(request.tool_name)
        if _is_hook_runner(manifest):
            # A project Hook handler is validated and pinned against the workspace
            # repository HEAD (punty.hooks.pinning), so it must execute against
            # that same root. An agent's linked worktree is a divergent per-agent branch
            # checkout in which the pinned blob is usually absent, which made every
            # run-scoped sandboxed Hook fail before its handler could even be read.
            # Hook execution is read-only and is never reachable from agent capability
            # (platform_internal tools are excluded from the global grant ceiling).
            workspace_path = self.store.get_workspace(request.workspace_id).root_path
            worktree_id = None
        if workspace_path is None:
            raise RuntimeError("Agent instance has no workspace path")
        resources = manifest.resource_profile
        dynamic = manifest.execution_backend in {"connector", "http", "mcp"}
        arguments = request.arguments
        adapter_metadata: dict[str, Any] = {}
        timeout_seconds = manifest.timeout_seconds
        if manifest.metadata.get("sandbox_adapter") == "notebook_runner":
            source = str(request.arguments["path"])
            source_path = PurePosixPath(source)
            output = str(
                request.arguments.get("output_path")
                or source_path.with_name(f"{source_path.stem}.executed.ipynb")
            )
            parameters_json = json.dumps(
                request.arguments.get("parameters", {}),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if len(parameters_json.encode()) > 100_000:
                raise ValueError("notebook parameters exceed the 100 KB transport limit")
            argv = [
                "python3",
                "-m",
                "punty.tools.notebook_runner",
                "--input",
                source,
                "--output",
                output,
                "--parameters-json",
                parameters_json,
            ]
            if bool(request.arguments.get("overwrite", False)):
                argv.append("--overwrite")
            arguments = {"argv": argv, "cwd": ".", "env": {}}
            adapter_metadata = {
                "sandbox_adapter": "notebook_runner",
                "structured_stdout_prefix": "PUNTY_NOTEBOOK_RESULT=",
                "requested_notebook_path": source,
                "output_notebook_path": output,
            }
            timeout_seconds = min(
                manifest.timeout_seconds,
                int(request.arguments.get("timeout_seconds", manifest.timeout_seconds)),
            )
        elif manifest.metadata.get("sandbox_adapter") == "media_runner":
            action = manifest.metadata.get("media_action")
            if action not in {"ocr", "inspect", "transform", "frames"}:
                raise RuntimeError(f"Tool {manifest.name!r} has an invalid media adapter action")
            media_request = {"action": action, **request.arguments}
            request_json = json.dumps(
                media_request,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if len(request_json.encode()) > 100_000:
                raise ValueError("media request exceeds the 100 KB transport limit")
            arguments = {
                "argv": [
                    "python3",
                    "-m",
                    "punty.tools.media_runner",
                    "--request-json",
                    request_json,
                ],
                "cwd": ".",
                "env": {},
            }
            adapter_metadata = {
                "sandbox_adapter": "media_runner",
                "media_action": action,
                "structured_stdout_prefix": "PUNTY_MEDIA_RESULT=",
            }
        elif manifest.metadata.get("sandbox_adapter") == "test_runner":
            argv = [
                "python3",
                "-m",
                "pytest",
                "-q",
                f"--maxfail={int(request.arguments.get('max_failures', 1))}",
            ]
            if request.arguments.get("keyword") is not None:
                argv.extend(["-k", str(request.arguments["keyword"])])
            argv.extend(str(item) for item in request.arguments.get("paths", []))
            arguments = {"argv": argv, "cwd": ".", "env": {}}
            adapter_metadata = {
                "sandbox_adapter": "test_runner",
                "requested_test_paths": [str(item) for item in request.arguments.get("paths", [])],
            }
            timeout_seconds = min(
                manifest.timeout_seconds,
                int(request.arguments.get("timeout_seconds", manifest.timeout_seconds)),
            )
        elif manifest.metadata.get("sandbox_adapter") == "hook_runner":
            request_json = json.dumps(
                request.arguments,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if len(request_json.encode("utf-8")) > 250_000:
                raise ValueError("Hook runner request exceeds the 250 KB transport limit")
            arguments = {
                "argv": [
                    "python3",
                    "-I",
                    "-S",
                    "/opt/punty-runner/hook_runner.py",
                    "--request-json",
                    request_json,
                ],
                "cwd": ".",
                "env": {},
            }
            adapter_metadata = {
                "sandbox_adapter": "hook_runner",
                "structured_stdout_prefix": "PUNTY_HOOK_RESULT=",
            }
        return ExecutionEnvelope(
            execution_id=new_id("exec"),
            tool_call_id=request.tool_call_id,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            agent_instance_id=request.agent_instance_id,
            tool_name=manifest.name,
            tool_version=manifest.version,
            arguments=arguments,
            backend=(
                "connector"
                if dynamic
                else self.sandbox_backend
                if manifest.execution_backend == "sandbox"
                else "native"
            ),
            sandbox_profile=(
                "governed-connector"
                if dynamic
                else "fedora-agent-v1"
                if manifest.execution_backend == "sandbox" and self.sandbox_backend == "podman"
                else "sandbox-unavailable"
                if manifest.execution_backend == "sandbox"
                else "in-process-adapter"
            ),
            workspace_mount=WorkspaceMount(
                source=workspace_path,
                worktree_id=worktree_id,
                access=(
                    "read_write"
                    if manifest.filesystem_scope.get("write") and grants.writable_paths
                    else "read_only"
                ),
            ),
            network_profile=manifest.network_scope.get(
                "profile", "connection_allowlist" if dynamic else "deny"
            ),
            # Secret references are names only. ConnectorExecutor resolves ciphertext
            # internally; neither this envelope nor its event contains plaintext.
            secret_refs=manifest.secret_dependencies,
            resources=ResourceLimits(
                cpu=float(resources.get("cpu", 1)),
                memory_mb=int(resources.get("memory_mb", 1024)),
                pids=int(resources.get("pids", 128)),
                timeout_seconds=timeout_seconds,
            ),
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
            audit_output_policy=(
                "structural_only"
                if manifest.metadata.get("audit_output_policy") == "structural_only"
                else "full"
            ),
            metadata={
                "manifest_source": manifest.source,
                "side_effect": manifest.side_effect,
                "effective_grants": grants.model_dump(mode="json"),
                **adapter_metadata,
            },
        )

    async def invoke(self, request: ToolRequest, grants: GrantSet) -> dict[str, Any]:
        return await self._invoke(request, grants, platform_internal=False)

    async def invoke_platform_tool(self, request: ToolRequest) -> dict[str, Any]:
        """Invoke a native internal port without exposing it as agent capability.

        The caller/run/workspace lineage is still revalidated and all ordinary Tool
        Broker schema, event, policy, and sandbox controls remain in force.
        """

        manifest = self.registry.get(request.tool_name)
        if manifest.metadata.get("platform_internal") is not True:
            raise PolicyDenied(f"Tool {manifest.name!r} is not a platform-internal execution port")
        return await self._invoke(
            request,
            self._current_agent_grants(request.agent_instance_id),
            platform_internal=True,
        )

    async def invoke_workspace_platform_tool(
        self,
        request: WorkspacePlatformToolRequest,
    ) -> dict[str, Any]:
        """Broker a workspace-scoped platform sandbox without a fabricated Agent.

        This narrow port exists for project Hook execution before a run/agent exists.
        It accepts only the fixed, network-denied, read-only internal Hook runner and
        records structural Tool and execution evidence at workspace scope.
        """

        if request.actor_id != "hook_service":
            raise PolicyDenied("workspace platform tool actor is not authorized")
        workspace = require_active_trusted_workspace(
            self.store,
            request.workspace_id,
            operation="workspace platform tool execution",
        )
        manifest = self.registry.get(request.tool_name)
        if (
            manifest.name != "hook.execute"
            or manifest.metadata.get("platform_internal") is not True
            or manifest.metadata.get("sandbox_adapter") != "hook_runner"
            or manifest.execution_backend != "sandbox"
            or manifest.side_effect != "read_only"
            or manifest.network_scope.get("profile", "deny") != "deny"
            or manifest.secret_dependencies
        ):
            raise PolicyDenied("workspace platform port accepts only the fixed Hook runner")
        if not manifest.enabled:
            raise PolicyDenied("workspace Hook runner is disabled")
        if self.sandbox_backend != "podman":
            raise PolicyDenied("workspace Hooks require the validated Podman sandbox")
        reject_sensitive_tool_arguments(request.arguments)
        validate_tool_value(request.arguments, manifest.input_schema)
        encoded_arguments = json.dumps(
            request.arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        await self._workspace_platform_tool_event(
            "tool.requested",
            request,
            {
                "tool": manifest.name,
                "version": manifest.version,
                "argument_field_count": len(request.arguments),
                "argument_bytes": len(encoded_arguments),
                "workspace_service": True,
            },
        )
        grants = GrantSet(
            tools={manifest.name},
            max_side_effect="read_only",
            allow_network=False,
            readable_paths={"workspace:**"},
            writable_paths=set(),
        )
        internal = ToolRequest(
            tool_call_id=request.tool_call_id,
            workspace_id=request.workspace_id,
            run_id=f"platform_workspace_{request.workspace_id}",
            agent_instance_id=request.actor_id,
            tool_name=request.tool_name,
            arguments=request.arguments,
            correlation_id=request.correlation_id,
            causation_id=request.causation_id,
        )
        envelope = self._envelope(
            internal,
            grants,
            workspace.root_path,
        ).model_copy(update={"audit_output_policy": "structural_only"})
        await self._workspace_platform_tool_event(
            "tool.authorized",
            request,
            {
                "tool": manifest.name,
                "version": manifest.version,
                "backend": envelope.backend,
                "network_profile": envelope.network_profile,
                "workspace_access": envelope.workspace_mount.access,
                "workspace_service": True,
            },
        )
        result = await self.execution.execute_workspace_service(
            envelope,
            actor_id=request.actor_id,
        )
        return {
            "decision": {
                "allowed": True,
                "requires_approval": False,
                "authority": "workspace_service",
            },
            "envelope": {
                "execution_id": envelope.execution_id,
                "backend": envelope.backend,
                "sandbox_profile": envelope.sandbox_profile,
            },
            "result": result.model_dump(mode="json"),
        }

    async def _workspace_platform_tool_event(
        self,
        kind: str,
        request: WorkspacePlatformToolRequest,
        payload: dict[str, Any],
    ) -> None:
        cause, event_payload = _causal_link(request.causation_id, payload)
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=request.workspace_id,
                aggregate=AggregateRef(type="tool_call", id=request.tool_call_id),
                actor=Actor(type="system", id=request.actor_id),
                payload=event_payload,
                correlation_id=request.correlation_id,
                causation_id=cause,
            )
        )

    async def _invoke(
        self,
        request: ToolRequest,
        grants: GrantSet,
        *,
        platform_internal: bool,
    ) -> dict[str, Any]:
        envelope, decision = await self.authorize(
            request,
            grants,
            _platform_internal=platform_internal,
        )
        if envelope is None:
            return {"decision": decision, "result": None}
        if decision.get("requires_approval"):
            invocation = await self._queue_for_approval(request, envelope)
            return {
                "decision": {
                    **decision,
                    "approval_id": invocation.approval_id,
                    "invocation_id": invocation.id,
                    "resumable": True,
                },
                "envelope": None,
                "result": None,
            }
        result = await self._execute_authorized(request, envelope)
        await self._record_managed_task_event(request, result)
        return {
            "decision": decision,
            # Exact arguments, host mount sources, secret-reference names, and the
            # effective GrantSet remain protected in the execution/invocation store.
            # Model-facing Tool outcomes receive only this structural projection.
            "envelope": execution_envelope_projection(envelope),
            "result": result.model_dump(mode="json"),
        }

    async def _queue_for_approval(
        self,
        request: ToolRequest,
        envelope: ExecutionEnvelope,
    ) -> Any:
        manifest = self.registry.get(request.tool_name)
        _require_safe_display_text(manifest.title, label="Tool approval title")
        invocation_id = new_id("toolinv")
        affected_target, review_summary = _compile_tool_approval_target(manifest, request)
        effective_grants = GrantSet.model_validate(envelope.metadata.get("effective_grants", {}))
        selected_connection = request.arguments.get("connection_id")
        connection_refs = tuple(
            sorted(
                {
                    value
                    for value in (selected_connection, manifest.connection_id)
                    if isinstance(value, str) and value
                }
            )
        )
        authority = ApprovalAuthoritySummary(
            tools=(manifest.name,),
            max_side_effect=manifest.side_effect,
            allow_network=(
                effective_grants.allow_network
                and manifest.network_scope.get("profile", "deny") != "deny"
            ),
            readable_scopes=tuple(sorted(manifest.filesystem_scope.get("read", []))),
            writable_scopes=tuple(sorted(manifest.filesystem_scope.get("write", []))),
            connection_refs=connection_refs,
            network_scope=str(manifest.network_scope.get("profile", "deny")),
        )
        intent = ApprovalIntent(
            producer="tool_broker",
            kind="tool_execution",
            continuation_kind="tool",
            continuation_id=invocation_id,
            actor_type="agent",
            actor_id=request.agent_instance_id,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            agent_instance_id=request.agent_instance_id,
            action="tool.execute",
            resource=ApprovalResource(
                type="tool",
                id=manifest.name,
                name=manifest.title,
                version=manifest.version,
                operation="tool.execute",
                side_effect=manifest.side_effect,
                authority_class=(
                    manifest.required_authority.value
                    if manifest.required_authority is not None
                    else "manifest_policy"
                ),
                invocation_id=invocation_id,
                affected_target=affected_target,
                authority=authority,
            ),
            request_sha256=approval_request_sha256(request.model_dump(mode="json")),
        )
        # Offloaded whole: the approval, its tool invocation and the
        # approval.requested event must commit together, and the transaction that
        # binds them is thread-local.
        invocation, event = await offload_in_transaction(
            self.store,
            self._queue_approval_atomically,
            request,
            envelope,
            manifest,
            intent,
            invocation_id,
            review_summary,
        )
        await self.journal.hub.publish(event)
        return invocation

    def _queue_approval_atomically(
        self,
        request: ToolRequest,
        envelope: ExecutionEnvelope,
        manifest: Any,
        intent: ApprovalIntent,
        invocation_id: str,
        review_summary: str,
    ) -> tuple[Any, Any]:
        """Synchronous body of :meth:`_queue_for_approval`; one thread, one commit."""

        with self.store.unit_of_work():
            approval = self.store.create_approval(
                request.workspace_id,
                request.run_id,
                "tool_execution",
                f"Approve {manifest.title}",
                f"{review_summary} Authorize one exact {manifest.side_effect} "
                f"execution of {manifest.name} by this agent.",
                intent.model_dump(mode="json"),
                continuation_kind="tool",
                continuation_id=invocation_id,
            )
            invocation = self.store.create_tool_invocation(
                invocation_id=invocation_id,
                tool_call_id=request.tool_call_id,
                workspace_id=request.workspace_id,
                run_id=request.run_id,
                agent_instance_id=request.agent_instance_id,
                tool_name=request.tool_name,
                approval_id=approval.id,
                request=request.model_dump(mode="json"),
                envelope=envelope.model_dump(mode="json"),
            )
            event = self.journal.append_sync(
                EventAppend(
                    event_kind="approval.requested",
                    workspace_id=request.workspace_id,
                    run_id=request.run_id,
                    agent_instance_id=request.agent_instance_id,
                    aggregate=AggregateRef(type="approval", id=approval.id),
                    actor=Actor(type="system", id="tool_broker"),
                    payload=approval_requested_event_payload(approval, intent),
                    correlation_id=request.correlation_id,
                    causation_id=self._tool_call_causation(request),
                )
            )
        # Returned rather than assigned to an outer optional, which is what made the
        # previous ``assert event is not None`` necessary; an assert is stripped
        # under python -O, so the narrowing is now structural.
        return invocation, event

    async def resume(self, invocation_id: str) -> dict[str, Any]:
        invocation = await offload(self.store.get_tool_invocation, invocation_id)
        if invocation.state in {"succeeded", "failed", "denied"}:
            await self._dispatch_continuation(invocation)
            return (await offload(self.store.get_tool_invocation, invocation_id)).model_dump(
                mode="json"
            )
        if invocation.state == "running":
            invocation = await self._recover_running_invocation(invocation)
            if invocation.state == "awaiting_approval":
                return await self.resume(invocation.id)
            await self._dispatch_continuation(invocation)
            return (await offload(self.store.get_tool_invocation, invocation_id)).model_dump(
                mode="json"
            )
        if invocation.approval_id is None:
            raise Conflict("Tool invocation has no approval")
        approval = await offload(self.store.get_approval, invocation.approval_id)
        if approval.state is ApprovalState.PENDING:
            raise Conflict("Tool invocation cannot resume before its approval is decided")
        request = ToolRequest.model_validate(invocation.request)
        if approval.state is not ApprovalState.APPROVED:
            denied = self.store.deny_tool_invocation(invocation_id)
            await self._dispatch_continuation(denied)
            return (await offload(self.store.get_tool_invocation, invocation_id)).model_dump(
                mode="json"
            )
        envelope = ExecutionEnvelope.model_validate(
            await offload(self.store.get_tool_invocation_envelope, invocation_id)
        )
        try:
            self._reauthorize_resume(request, envelope)
        except Exception as reauthorization_error:  # authority may be revoked while pending
            reason = self._resume_denial_reason(reauthorization_error)
            revoked = self.store.revoke_tool_invocation(invocation_id, reason)
            await self._decision_event(request, "tool.denied", reason)
            await self._dispatch_continuation(revoked)
            return (await offload(self.store.get_tool_invocation, invocation_id)).model_dump(
                mode="json"
            )
        self.store.claim_tool_invocation(
            invocation_id,
            lease_seconds=envelope.resources.timeout_seconds + 300,
        )
        try:
            result = await self._execute_authorized(request, envelope)
            await self._record_managed_task_event(request, result)
            error = (
                None
                if result.status is ExecutionState.SUCCEEDED
                else str((result.error or {}).get("message", "tool execution failed"))
            )
            finished = self.store.finish_tool_invocation(
                invocation_id, result=result.model_dump(mode="json"), error=error
            )
        except Exception as exception:
            finished = self.store.finish_tool_invocation(
                invocation_id,
                result=None,
                error=redact_text(f"{type(exception).__name__}: {str(exception)[:1000]}"),
            )
        await self._dispatch_continuation(finished)
        return (await offload(self.store.get_tool_invocation, invocation_id)).model_dump(
            mode="json"
        )

    async def _recover_running_invocation(
        self, invocation: ToolInvocationView
    ) -> ToolInvocationView:
        if invocation.lease_expires_at is None:
            raise Conflict("Running tool invocation has no recoverable execution lease")
        expires = datetime.fromisoformat(invocation.lease_expires_at.replace("Z", "+00:00"))
        if expires > datetime.now(UTC):
            raise Conflict("Tool invocation is already running under an active lease")
        envelope = ExecutionEnvelope.model_validate(
            await offload(self.store.get_tool_invocation_envelope, invocation.id)
        )
        job = await offload(self.store.get_execution_job, envelope.execution_id)
        if job is None:
            # ExecutionManager commits its job before invoking any backend. Missing
            # job state is therefore durable proof the side effect never started.
            return self.store.reset_stale_tool_invocation(invocation.id)
        result_payload = job.get("result")
        terminal = {"succeeded", "failed", "cancelled", "timed_out", "closed"}
        if job["state"] in terminal and isinstance(result_payload, dict):
            request = ToolRequest.model_validate(invocation.request)
            result = await self._validated_result(
                request, ExecutionResult.model_validate(result_payload)
            )
            error = (
                None
                if result.status is ExecutionState.SUCCEEDED
                else str((result.error or {}).get("message", "tool execution failed"))
            )
            return self.store.finish_tool_invocation(
                invocation.id, result=result.model_dump(mode="json"), error=error
            )
        # A backend may have completed the write before a worker crash. Never retry
        # that indeterminate boundary without provider-enforced idempotency.
        return self.store.fail_stale_tool_invocation(
            invocation.id,
            "execution lease expired with an indeterminate backend state; the governed "
            "write was not repeated automatically",
        )

    async def _dispatch_continuation(self, invocation: ToolInvocationView) -> None:
        dispatcher = self._continuation_dispatcher
        if dispatcher is None or invocation.approval_id is None:
            return
        owner = new_id("lease")
        if not self.store.claim_tool_continuation(invocation.id, owner=owner, lease_seconds=120):
            return
        try:
            request = ToolRequest.model_validate(invocation.request)
            envelope = ExecutionEnvelope.model_validate(
                await offload(self.store.get_tool_invocation_envelope, invocation.id)
            )
            self._require_current_execution_lineage(
                request,
                envelope,
                operation="tool continuation",
            )
        except (Conflict, NotFound, PolicyDenied, ValueError):
            # The terminal Tool outcome remains durable, but any missing, terminal,
            # or malformed current authority cancels the follow-up model turn.
            # Acknowledge the inbox item deterministically so recovery never retries
            # content access after the operator or lifecycle has withdrawn authority.
            self.store.finish_tool_continuation(invocation.id, owner=owner)
            return
        completed = asyncio.Event()

        async def dispatch() -> None:
            try:
                await dispatcher(invocation)
            finally:
                completed.set()

        async def heartbeat() -> None:
            while not completed.is_set():
                try:
                    await asyncio.wait_for(completed.wait(), timeout=30)
                except TimeoutError:
                    self.store.renew_tool_continuation(invocation.id, owner, lease_seconds=120)

        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(dispatch())
                tasks.create_task(heartbeat())
        except Exception:
            self.store.mark_tool_continuation_indeterminate(invocation.id, owner=owner)
            raise
        self.store.finish_tool_continuation(invocation.id, owner=owner)

    async def recover(self, *, limit: int = 100) -> None:
        """Recover expired writes and pending review continuations after restart."""

        for invocation in await offload(self.store.list_recoverable_tool_invocations, limit):
            if invocation.continuation_state == "dispatching":
                self.store.mark_tool_continuation_indeterminate(invocation.id)
                continue
            await self.resume(invocation.id)

    def _reauthorize_resume(self, request: ToolRequest, envelope: ExecutionEnvelope) -> GrantSet:
        run, caller = self._require_current_execution_lineage(
            request,
            envelope,
            operation="tool approval resumption",
        )
        grants = self._current_agent_grants(caller.id)
        stored_grants = GrantSet.model_validate(envelope.metadata.get("effective_grants", {}))
        # An approval can never enlarge the authority captured when it was
        # requested. Recompile the live grant, then attenuate it by that frozen
        # snapshot so later definition/global changes can only revoke access.
        grants = attenuate_grants(grants, stored_grants)
        manifest = self.registry.get(request.tool_name)
        if not manifest.enabled or manifest.version != envelope.tool_version:
            raise PolicyDenied("tool manifest was disabled, removed, or version-changed")
        if manifest.side_effect != envelope.metadata.get("side_effect"):
            raise PolicyDenied("tool side-effect authority changed after approval")
        try:
            validate_tool_value(request.arguments, manifest.input_schema)
        except jsonschema.ValidationError as error:
            raise PolicyDenied(
                "stored Tool arguments no longer satisfy the current manifest schema"
            ) from error
        needs_network = manifest.network_scope.get("profile", "deny") != "deny" or (
            manifest.execution_backend in {"connector", "http", "mcp"}
            and manifest.side_effect
            in {"external_read", "external_write", "credentialed_action", "destructive"}
        )
        decision = self.policy.evaluate_tool(
            grants, manifest.name, manifest.side_effect, needs_network
        )
        # Approval is precisely the authorization for approvalable policy gaps
        # (for example an external write or one-off network egress). Hard denials
        # such as a removed tool/grant still have requires_approval=False.
        if not decision.allowed and not decision.requires_approval:
            raise PolicyDenied(decision.reason)
        if manifest.package_id is not None:
            package = self.store.get_tool_package(manifest.package_id)
            if not package.enabled or package.health_status.value in {
                "unhealthy",
                "unavailable",
            }:
                raise PolicyDenied("tool package is disabled or unhealthy")
        if self.platform is not None:
            connection, _ = self.platform.resolve_connection(
                manifest,
                request.arguments,
                workspace_id=run.workspace_id,
                grants=grants,
                decrypt_secrets=False,
            )
            if connection is not None and connection.public.health_status.value in {
                "unhealthy",
                "unavailable",
            }:
                raise PolicyDenied("tool connection is unhealthy or unavailable")
            server_id = manifest.transport_config.get("server_id")
            if isinstance(server_id, str):
                server = self.store.get_mcp_server(server_id)
                if (
                    not server.enabled
                    or server_id not in grants.mcp_servers
                    or server.health_status.value not in {"healthy", "degraded"}
                ):
                    raise PolicyDenied("MCP server is disabled, unhealthy, or no longer granted")
        return grants

    def _require_current_execution_lineage(
        self,
        request: ToolRequest,
        envelope: ExecutionEnvelope,
        *,
        operation: str,
    ) -> tuple[RunView, AgentInstanceView]:
        run = self.store.get_run(request.run_id)
        if run.workspace_id != request.workspace_id or envelope.workspace_id != run.workspace_id:
            raise PolicyDenied("stored invocation workspace no longer matches its run")
        require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation=operation,
        )
        caller = self.store.get_agent_instance(request.agent_instance_id)
        if caller.run_id != run.id:
            raise PolicyDenied("stored invocation caller is outside its run")
        self._require_live_run_and_agent(run, caller)
        if _is_hook_runner(self.registry.get(request.tool_name)):
            # Hook envelopes are bound to the workspace repository root, so revalidate
            # that exact identity rather than a linked worktree the Hook never uses.
            workspace = self.store.get_workspace(run.workspace_id)
            if (
                envelope.workspace_mount.source != workspace.root_path
                or envelope.workspace_mount.worktree_id is not None
                or envelope.workspace_mount.access != "read_only"
            ):
                raise PolicyDenied(
                    "stored Hook execution envelope no longer matches its workspace root"
                )
            return run, caller
        self._require_linked_worktree_authority(
            request,
            caller,
            workspace_path=envelope.workspace_mount.source,
            worktree_id=envelope.workspace_mount.worktree_id,
            require_writable=envelope.workspace_mount.access == "read_write",
        )
        return run, caller

    @staticmethod
    def _resume_denial_reason(error: Exception) -> str:
        if isinstance(error, PolicyDenied):
            detail = redact_text(str(error)).strip()
            if detail:
                return f"approval became unusable: {detail[:600]}"
        return "approval became unusable: current Tool authority could not be revalidated"

    @staticmethod
    def _require_live_run_and_agent(
        run: RunView,
        caller: AgentInstanceView,
    ) -> None:
        if run.state in {
            RunState.COMPLETED,
            RunState.FAILED,
            RunState.CANCEL_REQUESTED,
            RunState.CANCELLED,
        }:
            raise PolicyDenied("tool execution run is terminal or cancelling")
        if caller.state in {
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.EXPIRED,
        }:
            raise PolicyDenied("tool execution agent is terminal")

    def _require_linked_worktree_authority(
        self,
        request: ToolRequest,
        caller: AgentInstanceView,
        *,
        workspace_path: str | None,
        worktree_id: str | None,
        require_writable: bool,
    ) -> None:
        caller_worktree_id = caller.worktree_id
        if caller_worktree_id is None:
            if worktree_id is not None:
                raise PolicyDenied("stored Tool worktree identity no longer matches its agent")
            return
        if worktree_id != caller_worktree_id:
            raise PolicyDenied("stored Tool worktree identity no longer matches its agent")
        if workspace_path is None or caller.workspace_path != workspace_path:
            raise PolicyDenied("stored Tool workspace path no longer matches its agent")
        worktree = self._git_records.get_worktree(caller_worktree_id)
        repository = self._git_records.get_repository(worktree.repository_id)
        if (
            worktree.workspace_id != request.workspace_id
            or repository.workspace_id != request.workspace_id
            or worktree.run_id != request.run_id
            or worktree.agent_instance_id != request.agent_instance_id
            or worktree.path != workspace_path
        ):
            raise PolicyDenied("linked Git worktree authority no longer matches the Tool caller")
        if (
            repository.status is not GitRepositoryStatus.ACTIVE
            or repository.trust_state is not GitTrustState.TRUSTED
        ):
            raise PolicyDenied("linked Git repository is no longer active and trusted")
        if worktree.state is not GitWorktreeState.ACTIVE:
            raise PolicyDenied("linked Git worktree is no longer active")
        if worktree.lease_expires_at is None:
            raise PolicyDenied("linked Git worktree no longer has an active lease")
        try:
            lease_expires_at = datetime.fromisoformat(
                worktree.lease_expires_at.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise PolicyDenied("linked Git worktree lease is invalid") from exc
        if lease_expires_at.tzinfo is None or lease_expires_at <= datetime.now(UTC):
            raise PolicyDenied("linked Git worktree lease has expired")
        if require_writable and not worktree.writable:
            raise PolicyDenied("linked Git worktree is not writable for this Tool")

    def _current_agent_grants(self, instance_id: str) -> GrantSet:
        chain = []
        current = self.store.get_agent_instance(instance_id)
        while True:
            chain.append(current)
            if current.parent_agent_instance_id is None:
                break
            current = self.store.get_agent_instance(current.parent_agent_instance_id)
        grants: GrantSet | None = None
        for instance in reversed(chain):
            definition = self.store.get_agent_definition(instance.definition_id)
            if definition.get("status") == "retired":
                raise PolicyDenied("agent definition was retired while approval was pending")
            proposed = GrantSet(
                tools=set(definition.get("capabilities", {}).get("tools", [])),
                mcp_servers=set(definition.get("capabilities", {}).get("mcp_servers", [])),
                api_scopes=set(definition.get("capabilities", {}).get("api_scopes", [])),
                connection_ids=set(definition.get("capabilities", {}).get("connection_ids", [])),
                max_side_effect=definition.get("capabilities", {}).get(
                    "maximum_side_effect", "read_only"
                ),
                allow_network=definition.get("workspace", {}).get("network_profile", "deny")
                != "deny",
                readable_paths={"workspace:**"},
                writable_paths={"workspace:**"},
                may_spawn_agents=bool(definition.get("delegation", {}).get("may_spawn", False)),
                max_children=int(definition.get("delegation", {}).get("max_children", 0)),
            )
            parent = grants or self.policy.global_ceiling
            compiled = self.policy.compile_child_grants(
                proposed,
                self.policy.global_ceiling,
                parent,
                self.policy.global_ceiling,
            )
            if compiled.effective_grants is None:
                raise PolicyDenied("agent grants no longer compile")
            grants = compiled.effective_grants
        assert grants is not None
        return grants

    def current_agent_grants(self, instance_id: str) -> GrantSet:
        """Recompile an instance against current definitions and the live ceiling."""

        return self._current_agent_grants(instance_id)

    async def _execute_authorized(
        self,
        request: ToolRequest,
        envelope: ExecutionEnvelope,
    ) -> ExecutionResult:
        self._require_current_execution_lineage(
            request,
            envelope,
            operation="tool execution",
        )
        manifest = self.registry.get(request.tool_name)
        await self._dispatch_hooks(
            LifecyclePoint.TOOL_BEFORE_EXECUTE,
            request,
            {
                "tool_call_id": request.tool_call_id,
                "execution_id": envelope.execution_id,
                "tool": manifest.name,
                "version": manifest.version,
                "backend": envelope.backend,
                "sandbox_profile": envelope.sandbox_profile,
                "network_profile": envelope.network_profile,
                "workspace_access": envelope.workspace_mount.access,
                "arguments": request.arguments,
            },
            operation=f"execution of tool {manifest.name!r}",
        )
        # Hooks may cancel a run or retire an Agent. Recheck the exact persisted
        # lineage immediately before handing the envelope to any execution backend.
        self._require_current_execution_lineage(
            request,
            envelope,
            operation="tool execution",
        )
        try:
            result = await self.execution.execute(envelope)
            result = await self._validated_result(request, result)
            # Only the protected execution row may retain exact backend output.
            # Tool continuations and model-visible results use the platform's
            # recursive known-secret redactor.
            result = ExecutionResult.model_validate(redact(result.model_dump(mode="json")))
        except Exception as error:
            await self._dispatch_hooks(
                LifecyclePoint.TOOL_ON_ERROR,
                request,
                {
                    "tool_call_id": request.tool_call_id,
                    "execution_id": envelope.execution_id,
                    "tool": manifest.name,
                    "version": manifest.version,
                    "error": {
                        "type": type(error).__name__,
                        "code": "tool_execution_exception",
                    },
                },
                operation=f"error handling for tool {manifest.name!r}",
            )
            raise

        payload = self._result_hook_payload(result)
        if result.status is ExecutionState.SUCCEEDED:
            lifecycle = LifecyclePoint.TOOL_AFTER_EXECUTE
            operation = f"completion of tool {manifest.name!r}"
        else:
            lifecycle = LifecyclePoint.TOOL_ON_ERROR
            operation = f"failed execution of tool {manifest.name!r}"
        await self._dispatch_hooks(
            lifecycle,
            request,
            {
                "tool_call_id": request.tool_call_id,
                "tool": manifest.name,
                "version": manifest.version,
                "result": payload,
            },
            operation=operation,
        )
        return result

    async def _dispatch_hooks(
        self,
        lifecycle_point: LifecyclePoint,
        request: ToolRequest,
        payload: dict[str, Any],
        *,
        operation: str,
    ) -> None:
        hooks = self.hooks
        if hooks is None:
            return
        manifest = self.registry.get(request.tool_name)
        # The sandboxed Hook runner itself is brokered as an internal tool. Running
        # Tool Hooks around that port would recursively invoke the Hook being run.
        if manifest.metadata.get("sandbox_adapter") == "hook_runner":
            return
        grants = self._current_agent_grants(request.agent_instance_id)
        outcome = await hooks.dispatch(
            lifecycle_point,
            HookInvocationContext(
                workspace_id=request.workspace_id,
                run_id=request.run_id,
                agent_instance_id=request.agent_instance_id,
                payload=payload,
                actor_type="agent",
                actor_id=request.agent_instance_id,
                correlation_id=request.correlation_id,
                causation_id=request.causation_id or request.tool_call_id,
                effective_capabilities=sorted(grants.tools),
            ),
        )
        require_hook_continuation(outcome, operation=operation)

    @staticmethod
    def _result_hook_payload(result: ExecutionResult) -> dict[str, Any]:
        return {
            "execution_id": result.execution_id,
            "status": result.status.value,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "file_change_count": len(result.file_changes),
            "artifact_count": len(result.artifacts),
            "has_structured_value": result.structured_value is not None,
            "error_code": (
                None if result.error is None else str(result.error.get("code", "unknown"))
            ),
        }

    async def resume_by_approval(self, approval_id: str) -> dict[str, Any] | None:
        invocation = await offload(self.store.get_tool_invocation_by_approval, approval_id)
        if invocation is None:
            return None
        return await self.resume(invocation.id)

    async def _validated_result(
        self, request: ToolRequest, result: ExecutionResult
    ) -> ExecutionResult:
        if result.status is not ExecutionState.SUCCEEDED:
            return result
        manifest = self.registry.get(request.tool_name)
        try:
            validate_tool_value(result.structured_value, manifest.output_schema)
        except jsonschema.ValidationError as error:
            failed = result.model_copy(
                update={
                    "status": ExecutionState.FAILED,
                    "structured_value": None,
                    "error": {
                        "code": "invalid_tool_output",
                        "message": error.message,
                    },
                    "completed_at": iso_now(),
                }
            )
            audit_failed = execution_result_for_audit(
                failed,
                manifest.metadata.get("audit_output_policy"),
            )
            self.store.update_execution_job(
                result.execution_id,
                "failed",
                audit_failed.model_dump(mode="json"),
            )
            await self.journal.append(
                EventAppend(
                    event_kind="execution.failed",
                    workspace_id=request.workspace_id,
                    run_id=request.run_id,
                    agent_instance_id=request.agent_instance_id,
                    aggregate=AggregateRef(type="execution", id=result.execution_id),
                    actor=Actor(type="system", id="tool_broker"),
                    payload=execution_result_projection(failed),
                    correlation_id=request.correlation_id,
                    causation_id=self._tool_call_causation(request),
                )
            )
            return failed
        return result

    def _tool_call_causation(self, request: ToolRequest) -> str | None:
        """The ``evt_`` id of the ``tool.requested`` event for this call.

        Events that happen *because of* a tool call must point at that call's canonical
        event, not at the ``toolcall_`` aggregate id: a ``toolcall_`` value in
        ``causation_id`` is a dangling reference no consumer can traverse. The tool call
        id itself is already carried in the aggregate and payload of those events.
        """

        if request.run_id:
            event_id = self.journal.latest_event_id(
                request.run_id, "tool.requested", aggregate_id=request.tool_call_id
            )
            if event_id is not None:
                return event_id
        return event_causation_id(request.causation_id)

    async def _decision_event(self, request: ToolRequest, kind: str, reason: str) -> None:
        cause, payload = _causal_link(
            self._tool_call_causation(request) or request.causation_id,
            {"tool": request.tool_name, "reason": reason},
        )
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=request.workspace_id,
                run_id=request.run_id,
                agent_instance_id=request.agent_instance_id,
                aggregate=AggregateRef(type="tool_call", id=request.tool_call_id),
                actor=Actor(type="system", id="tool_broker"),
                payload=payload,
                correlation_id=request.correlation_id,
                causation_id=cause,
            )
        )

    async def _record_managed_task_event(
        self, request: ToolRequest, result: ExecutionResult
    ) -> None:
        """Give model-managed tasks the same canonical lifecycle as UI tasks."""
        if request.tool_name != "task.manage" or result.status is not ExecutionState.SUCCEEDED:
            return
        value = result.structured_value
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            return
        action = str(request.arguments.get("action", "list"))
        state = str(value.get("state", ""))
        kind = (
            "task.created"
            if action == "create"
            else {
                "assigned": "task.assigned",
                "running": "task.started",
                "blocked": "task.blocked",
                "completed": "task.completed",
                "failed": "task.failed",
                "cancelled": "task.cancelled",
            }.get(state)
        )
        if kind is None:
            return
        run = await offload(self.store.get_run, request.run_id)
        task_id = str(value["id"])
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=run.workspace_id,
                run_id=run.id,
                task_id=task_id,
                agent_instance_id=request.agent_instance_id,
                aggregate=AggregateRef(type="task", id=task_id),
                actor=Actor(type="agent", id=request.agent_instance_id),
                payload=value,
                correlation_id=request.correlation_id,
                causation_id=self._tool_call_causation(request),
            )
        )
