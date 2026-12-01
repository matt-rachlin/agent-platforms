from __future__ import annotations

import shutil

from punty.api.app import create_app
from punty.api.routers.core import capabilities
from punty.api.system_capabilities import (
    CapabilityRuntimeComponentView,
    RuntimeAvailabilityStatus,
    SystemCapabilitiesView,
    project_platform_contracts,
)


def _component(
    components: list[CapabilityRuntimeComponentView], component_id: str
) -> CapabilityRuntimeComponentView:
    return next(component for component in components if component.id == component_id)


async def test_platform_projection_reports_fail_closed_default_adapters(state) -> None:
    projection = await project_platform_contracts(state)

    assert projection.schema_version == 1

    skills = projection.skills
    assert skills.contract_available is True
    assert skills.runtime_configured is True
    assert skills.runtime_status is RuntimeAvailabilityStatus.DEGRADED
    assert _component(skills.components, "inline_execution").configured is True
    assert _component(skills.components, "delegate_execution").configured is True
    skill_workflow = _component(skills.components, "workflow_execution")
    assert skill_workflow.configured is True
    assert skill_workflow.status is RuntimeAvailabilityStatus.UNAVAILABLE
    assert "test.run" in " ".join(skill_workflow.reasons)
    skill_evaluation = _component(skills.components, "evaluation")
    assert skill_evaluation.configured is True
    assert skill_evaluation.status is RuntimeAvailabilityStatus.UNAVAILABLE
    assert "test.run" in " ".join(skill_evaluation.reasons)

    hooks = projection.harness_hooks
    assert hooks.contract_available is True
    assert hooks.runtime_configured is True
    assert hooks.runtime_status is RuntimeAvailabilityStatus.DEGRADED
    assert _component(hooks.components, "builtin").configured is True
    hook_sandbox = _component(hooks.components, "sandboxed")
    podman_health = await state.execution.backends["podman"].health()
    assert hook_sandbox.configured is bool(
        podman_health.get("configured", podman_health.get("healthy", False))
    )
    if not hook_sandbox.configured:
        assert "require an enabled Podman backend" in " ".join(hook_sandbox.reasons)

    git = projection.git_workspaces
    local_git = _component(git.components, "local_repository_worktrees")
    assert local_git.configured is (
        shutil.which("git") is not None and state.git.worktree_root.is_dir()
    )
    remote = _component(git.components, "private_remote_provider")
    assert remote.configured is False
    assert "local-only remains the default" in remote.reasons[0]
    credential_broker = _component(git.components, "host_git_credential_broker")
    assert credential_broker.configured is False
    assert "fetch and push fail closed" in credential_broker.reasons[0]
    confirmation = _component(
        git.components,
        "authenticated_operator_remote_confirmation",
    )
    assert confirmation.configured is state.settings.auth_required
    if confirmation.configured:
        assert "no shared approval continuation" in confirmation.reasons[0]
    else:
        assert "authentication is disabled" in confirmation.reasons[0]
    verifier = _component(git.components, "exact_commit_verifier")
    assert verifier.configured is False

    assert projection.widget_runtime.runtime_configured is None
    assert projection.widget_runtime.runtime_status is RuntimeAvailabilityStatus.CLIENT_MANAGED
    assert projection.electron_shell.runtime_configured is None
    assert projection.electron_shell.runtime_status is RuntimeAvailabilityStatus.CLIENT_MANAGED
    assert "client-side process" in projection.electron_shell.reasons[0]


async def test_widget_contract_uses_the_live_tool_registry(state) -> None:
    initial = await project_platform_contracts(state)
    assert initial.widget_runtime.contract_available is True
    assert _component(initial.widget_runtime.components, "artifact_contract").configured is True

    state.tool_registry.set_enabled("widget.create", False)
    changed = await project_platform_contracts(state)

    assert changed.widget_runtime.contract_available is True
    artifact_contract = _component(
        changed.widget_runtime.components,
        "artifact_contract",
    )
    assert artifact_contract.configured is False
    assert artifact_contract.status is RuntimeAvailabilityStatus.UNAVAILABLE


async def test_system_capabilities_preserves_legacy_flags_and_adds_typed_projection(
    state,
) -> None:
    result = await capabilities(state)

    assert isinstance(result, SystemCapabilitiesView)
    assert result.mode == state.settings.mode
    assert result.runtime == state.settings.runtime
    assert result.features["canonical_events"] is True
    assert result.features["registered_tool_count"] == len(state.tool_registry.list())
    assert result.platform_contracts.skills.contract_available is True


def test_system_capabilities_openapi_response_is_typed(harness_env) -> None:
    document = create_app().openapi()
    operation = document["paths"]["/api/v1/system/capabilities"]["get"]

    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/SystemCapabilitiesView"
    }
    schema = document["components"]["schemas"]["SystemCapabilitiesView"]
    assert set(schema["required"]) == {
        "mode",
        "runtime",
        "features",
        "platform_contracts",
    }
    assert schema["properties"]["platform_contracts"] == {
        "$ref": "#/components/schemas/PlatformContractsView"
    }
