"""Typed, truthful capability projection for platform-level contracts.

The projection deliberately separates a contract being mounted from a runtime adapter
being usable.  A registered fail-closed adapter is not reported as available, and
client-owned runtimes are never inferred from source files on the API server.
"""

from __future__ import annotations

import shutil
from enum import StrEnum
from typing import Literal

from pydantic import Field

from punty.app_state import AppState
from punty.domain import StrictModel
from punty.hooks.models import ExecutionMode
from punty.hooks.service import HookService
from punty.skills.execution import RuntimeSkillExecutor
from punty.skills.models import SkillExecutionMode
from punty.skills.platform import SkillPlatform
from punty.workspace.git_provider import (
    DisabledExactCommitVerifier,
    DisabledHostGitCredentialBroker,
    DisabledPrivateRemoteProvider,
)
from punty.workspace.git_service import GitWorkspaceService


class RuntimeAvailabilityStatus(StrEnum):
    """Deployment availability of a contract's concrete runtime."""

    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    CLIENT_MANAGED = "client_managed"


class CapabilityRuntimeComponentView(StrictModel):
    """One independently replaceable runtime adapter behind a platform contract."""

    id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.-]*$")
    configured: bool | None
    status: RuntimeAvailabilityStatus
    reasons: list[str] = Field(default_factory=list, max_length=20)


class PlatformCapabilityView(StrictModel):
    """Contract presence plus deployment-specific runtime availability."""

    contract_available: bool
    runtime_configured: bool | None
    runtime_status: RuntimeAvailabilityStatus
    reasons: list[str] = Field(default_factory=list, max_length=20)
    components: list[CapabilityRuntimeComponentView] = Field(
        default_factory=list,
        max_length=20,
    )


class PlatformContractsView(StrictModel):
    """Stable top-level platform contracts exposed to every compatible client."""

    schema_version: Literal[1] = 1
    skills: PlatformCapabilityView
    harness_hooks: PlatformCapabilityView
    git_workspaces: PlatformCapabilityView
    widget_runtime: PlatformCapabilityView
    electron_shell: PlatformCapabilityView


class SystemCapabilitiesView(StrictModel):
    """Backward-compatible system flags plus first-class platform projections."""

    mode: str
    runtime: str
    features: dict[str, bool | int]
    platform_contracts: PlatformContractsView


def _component(
    component_id: str,
    *,
    configured: bool | None,
    status: RuntimeAvailabilityStatus,
    reasons: list[str] | None = None,
) -> CapabilityRuntimeComponentView:
    return CapabilityRuntimeComponentView(
        id=component_id,
        configured=configured,
        status=status,
        reasons=reasons or [],
    )


def _skill_execution_host(app: AppState) -> RuntimeSkillExecutor | None:
    adapter = app.skill_platform.invocations.adapters.get(SkillExecutionMode.INLINE)
    handler = getattr(adapter, "handler", None)
    owner = getattr(handler, "__self__", None)
    return owner if isinstance(owner, RuntimeSkillExecutor) else None


def _skills(app: AppState) -> PlatformCapabilityView:
    contract_available = isinstance(app.skill_platform, SkillPlatform)
    adapters = app.skill_platform.invocations.adapters if contract_available else {}
    inline = SkillExecutionMode.INLINE in adapters
    delegate = SkillExecutionMode.DELEGATE in adapters
    workflow_adapter = adapters.get(SkillExecutionMode.WORKFLOW)
    execution_host = _skill_execution_host(app) if contract_available else None
    if execution_host is not None:
        workflow_configured = bool(execution_host.workflow_refs)
        workflow_readiness = [
            execution_host.workflow_availability(reference)
            for reference in sorted(execution_host.workflow_refs)
        ]
        workflow_available = bool(workflow_readiness) and all(
            item.available for item in workflow_readiness
        )
        workflow_reasons = list(
            dict.fromkeys(reason for item in workflow_readiness for reason in item.reasons)
        )
    else:
        # An explicitly injected non-standard adapter is itself the configured port.
        workflow_configured = workflow_adapter is not None
        workflow_available = workflow_configured
        workflow_reasons = []
    evaluator = app.skill_platform.evaluations.evaluator if contract_available else None
    evaluation_configured = callable(evaluator)
    evaluation_available = evaluation_configured
    evaluation_reasons: list[str] = []
    evaluator_availability = getattr(evaluator, "availability", None)
    if callable(evaluator_availability):
        readiness = evaluator_availability()
        evaluation_configured = readiness.configured
        evaluation_available = readiness.available
        evaluation_reasons = list(readiness.reasons)

    if not workflow_configured:
        workflow_reasons.append(
            "No typed Skill workflow handlers are registered in this deployment."
        )
    components = [
        _component(
            "catalog_resolution",
            configured=contract_available,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if contract_available
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=([] if contract_available else ["The Skill platform is not composed."]),
        ),
        _component(
            "inline_execution",
            configured=inline,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if inline
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=([] if inline else ["No inline Skill execution adapter is registered."]),
        ),
        _component(
            "delegate_execution",
            configured=delegate,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if delegate
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=([] if delegate else ["No delegate Skill execution adapter is registered."]),
        ),
        _component(
            "workflow_execution",
            configured=workflow_configured,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if workflow_available
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=workflow_reasons,
        ),
        _component(
            "evaluation",
            configured=evaluation_configured,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if evaluation_available
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=evaluation_reasons,
        ),
    ]
    runtime_configured = inline or delegate or workflow_configured
    if not contract_available or not runtime_configured:
        status = RuntimeAvailabilityStatus.UNAVAILABLE
    elif all(component.status is RuntimeAvailabilityStatus.AVAILABLE for component in components):
        status = RuntimeAvailabilityStatus.AVAILABLE
    else:
        status = RuntimeAvailabilityStatus.DEGRADED
    reasons = [*workflow_reasons]
    reasons.extend(evaluation_reasons)
    if not contract_available:
        reasons.insert(0, "The first-class Skill contract is not mounted.")
    return PlatformCapabilityView(
        contract_available=contract_available,
        runtime_configured=runtime_configured,
        runtime_status=status,
        reasons=reasons,
        components=components,
    )


async def _hooks(app: AppState) -> PlatformCapabilityView:
    contract_available = isinstance(app.hooks, HookService)
    builtin = contract_available and app.hooks.executors.get(ExecutionMode.BUILTIN) is not None
    service = contract_available and app.hooks.executors.get(ExecutionMode.SERVICE) is not None
    sandbox_adapter = (
        contract_available and app.hooks.executors.get(ExecutionMode.SANDBOXED) is not None
    )

    podman_backend = app.execution.backends.get("podman")
    podman_health: dict[str, object] = {}
    if podman_backend is not None:
        try:
            podman_health = await podman_backend.health()
        except Exception:  # noqa: BLE001 - health projection must remain fail-closed
            podman_health = {}
    podman_configured = bool(podman_health.get("configured", podman_health.get("healthy", False)))
    sandbox = sandbox_adapter and podman_configured
    sandbox_reasons: list[str] = []
    if not sandbox_adapter:
        sandbox_reasons.append("No governed sandboxed Hook adapter is bound.")
    if not podman_configured:
        sandbox_reasons.append(
            "Sandboxed Hooks require an enabled Podman backend and a Podman executable."
        )
    if sandbox and podman_health.get("production_safe") is False:
        sandbox_status = RuntimeAvailabilityStatus.DEGRADED
        sandbox_reasons.append(
            "The Podman backend is configured but does not report a production-safe deployment."
        )
    else:
        sandbox_status = (
            RuntimeAvailabilityStatus.AVAILABLE
            if sandbox
            else RuntimeAvailabilityStatus.UNAVAILABLE
        )

    components = [
        _component(
            "builtin",
            configured=builtin,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if builtin
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=([] if builtin else ["No built-in Hook executor is registered."]),
        ),
        _component(
            "service",
            configured=service,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if service
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=([] if service else ["No governed Hook service executor is configured."]),
        ),
        _component(
            "sandboxed",
            configured=sandbox,
            status=sandbox_status,
            reasons=sandbox_reasons,
        ),
    ]
    runtime_configured = builtin or service or sandbox
    if not contract_available or not runtime_configured:
        status = RuntimeAvailabilityStatus.UNAVAILABLE
    elif all(component.status is RuntimeAvailabilityStatus.AVAILABLE for component in components):
        status = RuntimeAvailabilityStatus.AVAILABLE
    else:
        status = RuntimeAvailabilityStatus.DEGRADED
    reasons = [reason for component in components for reason in component.reasons]
    if not contract_available:
        reasons.insert(0, "The first-class Harness Hook contract is not mounted.")
    return PlatformCapabilityView(
        contract_available=contract_available,
        runtime_configured=runtime_configured,
        runtime_status=status,
        reasons=reasons,
        components=components,
    )


def _git_workspaces(app: AppState) -> PlatformCapabilityView:
    contract_available = isinstance(app.git, GitWorkspaceService)
    git_binary = shutil.which("git")
    worktree_root_ready = contract_available and app.git.worktree_root.is_dir()
    local = git_binary is not None and worktree_root_ready
    remote = contract_available and not isinstance(
        app.git.remote_provider,
        DisabledPrivateRemoteProvider,
    )
    credential_broker = contract_available and not isinstance(
        app.git.credential_broker,
        DisabledHostGitCredentialBroker,
    )
    operator_confirmation = contract_available and app.settings.auth_required
    verifier = contract_available and not isinstance(
        app.git.verifier,
        DisabledExactCommitVerifier,
    )
    components = [
        _component(
            "local_repository_worktrees",
            configured=local,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if local
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=(
                []
                if local
                else ["Local Git requires the Git executable and a managed worktree root."]
            ),
        ),
        _component(
            "private_remote_provider",
            configured=remote,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if remote
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=(
                []
                if remote
                else [
                    "No hosted private Git provider is configured; local-only remains the default."
                ]
            ),
        ),
        _component(
            "host_git_credential_broker",
            configured=credential_broker,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if credential_broker
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=(
                []
                if credential_broker
                else ["No host Git credential broker is configured; fetch and push fail closed."]
            ),
        ),
        _component(
            "authenticated_operator_remote_confirmation",
            configured=operator_confirmation,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if operator_confirmation
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=(
                [
                    "Each fetch/push command requires explicit confirmation from the authenticated operator; no shared approval continuation is claimed."
                ]
                if operator_confirmation
                else [
                    "Fetch/push confirmation is unavailable while operator authentication is disabled."
                ]
            ),
        ),
        _component(
            "exact_commit_verifier",
            configured=verifier,
            status=(
                RuntimeAvailabilityStatus.AVAILABLE
                if verifier
                else RuntimeAvailabilityStatus.UNAVAILABLE
            ),
            reasons=(
                [] if verifier else ["No external exact-commit verification gate is configured."]
            ),
        ),
    ]
    if not contract_available or not local:
        status = RuntimeAvailabilityStatus.UNAVAILABLE
    elif remote and credential_broker and verifier and operator_confirmation:
        status = RuntimeAvailabilityStatus.AVAILABLE
    else:
        status = RuntimeAvailabilityStatus.DEGRADED
    reasons = [reason for component in components for reason in component.reasons]
    if not contract_available:
        reasons.insert(0, "The Git workspace authority is not mounted.")
    return PlatformCapabilityView(
        contract_available=contract_available,
        runtime_configured=local,
        runtime_status=status,
        reasons=reasons,
        components=components,
    )


def _widget_runtime(app: AppState) -> PlatformCapabilityView:
    tools = {manifest.name: manifest for manifest in app.tool_registry.list()}
    widget_tools = [tools.get("widget.create"), tools.get("widget.update")]
    contract_available = all(tool is not None for tool in widget_tools)
    artifact_runtime = contract_available and all(
        tool is not None and tool.enabled for tool in widget_tools
    )
    client_reason = (
        "The hierarchical widget runtime is owned by the connected client; "
        "the server cannot attest its registry or mounted layout."
    )
    return PlatformCapabilityView(
        contract_available=contract_available,
        runtime_configured=None,
        runtime_status=RuntimeAvailabilityStatus.CLIENT_MANAGED,
        reasons=[client_reason],
        components=[
            _component(
                "artifact_contract",
                configured=artifact_runtime,
                status=(
                    RuntimeAvailabilityStatus.AVAILABLE
                    if artifact_runtime
                    else RuntimeAvailabilityStatus.UNAVAILABLE
                ),
                reasons=(
                    []
                    if artifact_runtime
                    else ["The widget artifact create/update tools are unavailable."]
                ),
            ),
            _component(
                "hierarchical_client_runtime",
                configured=None,
                status=RuntimeAvailabilityStatus.CLIENT_MANAGED,
                reasons=[client_reason],
            ),
        ],
    )


def _electron_shell(app: AppState) -> PlatformCapabilityView:
    backend_contract = app.journal is not None and app.hub is not None
    client_reason = (
        "The Electron shell is a client-side process; the backend does not launch or attest it."
    )
    return PlatformCapabilityView(
        contract_available=backend_contract,
        runtime_configured=None,
        runtime_status=RuntimeAvailabilityStatus.CLIENT_MANAGED,
        reasons=[client_reason],
        components=[
            _component(
                "backend_api_events",
                configured=backend_contract,
                status=(
                    RuntimeAvailabilityStatus.AVAILABLE
                    if backend_contract
                    else RuntimeAvailabilityStatus.UNAVAILABLE
                ),
                reasons=(
                    []
                    if backend_contract
                    else ["The backend API/event transport contract is unavailable."]
                ),
            ),
            _component(
                "desktop_process",
                configured=None,
                status=RuntimeAvailabilityStatus.CLIENT_MANAGED,
                reasons=[client_reason],
            ),
        ],
    )


async def project_platform_contracts(app: AppState) -> PlatformContractsView:
    """Project current composition without probing or starting external services."""

    return PlatformContractsView(
        skills=_skills(app),
        harness_hooks=await _hooks(app),
        git_workspaces=_git_workspaces(app),
        widget_runtime=_widget_runtime(app),
        electron_shell=_electron_shell(app),
    )


__all__ = [
    "CapabilityRuntimeComponentView",
    "PlatformCapabilityView",
    "PlatformContractsView",
    "RuntimeAvailabilityStatus",
    "SystemCapabilitiesView",
    "project_platform_contracts",
]
