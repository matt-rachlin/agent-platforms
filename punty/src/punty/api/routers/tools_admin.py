from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query

from punty.api.dependencies import state
from punty.app_state import AppState
from punty.domain import approval_request_sha256
from punty.errors import PolicyDenied
from punty.ids import new_id
from punty.integrations.provider_presets import connection_presets
from punty.tools.models import (
    McpServerCreate,
    McpServerUpdate,
    ToolConnectionCreate,
    ToolConnectionUpdate,
    ToolInvocationView,
    ToolPackageCreate,
    ToolPackageUpdate,
    ToolRequest,
    ToolSecretsUpdate,
    ToolTestRequest,
)

router = APIRouter(prefix="/api/v1")


def _tool_invocation_projection(invocation: ToolInvocationView) -> dict[str, Any]:
    """Return structural invocation evidence without protected requests or results."""

    request = invocation.request
    arguments = request.get("arguments")
    argument_count = len(arguments) if isinstance(arguments, dict) else 0
    request_bytes = len(
        json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    )
    result_projection: dict[str, Any] | None = None
    if invocation.result is not None:
        result_bytes = len(
            json.dumps(
                invocation.result,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        )
        status = invocation.result.get("status")
        result_projection = {
            "redacted": True,
            "sha256": approval_request_sha256(invocation.result),
            "byte_count": result_bytes,
            "field_count": len(invocation.result),
            **({"status": status} if isinstance(status, str) else {}),
        }
    error_projection: dict[str, Any] | None = None
    if invocation.error is not None:
        error_projection = {
            "redacted": True,
            "sha256": approval_request_sha256(invocation.error),
            "byte_count": len(invocation.error.encode("utf-8")),
        }
    return {
        **invocation.model_dump(mode="json", exclude={"request", "result", "error"}),
        "request": {
            "redacted": True,
            "sha256": approval_request_sha256(request),
            "byte_count": request_bytes,
            "field_count": len(request),
            "argument_field_count": argument_count,
            "dry_run": request.get("dry_run") is True,
        },
        "result": result_projection,
        "error": error_projection,
    }


@router.get("/tool-connection-presets")
def list_tool_connection_presets() -> Any:
    """Reviewed provider starters. This endpoint never contains credential values."""
    return connection_presets()


@router.get("/tool-packs")
def list_tool_packs(app: AppState = Depends(state)) -> Any:
    return app.tool_platform.list_packages()


@router.post("/tool-packs", status_code=201)
def create_tool_pack(request: ToolPackageCreate, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.create_package(request)


@router.get("/tool-packs/{package_id}")
def get_tool_pack(package_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_tool_package(package_id)


@router.patch("/tool-packs/{package_id}")
def update_tool_pack(
    package_id: str, request: ToolPackageUpdate, app: AppState = Depends(state)
) -> Any:
    return app.tool_platform.update_package(package_id, request)


@router.delete("/tool-packs/{package_id}")
def delete_tool_pack(package_id: str, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.delete_package(package_id)


@router.post("/tool-packs/{package_id}/health")
async def tool_pack_health(package_id: str, app: AppState = Depends(state)) -> Any:
    return await app.tool_platform.package_health(package_id)


@router.get("/tool-packages", include_in_schema=False)
def list_tool_packages_alias(app: AppState = Depends(state)) -> Any:
    return app.tool_platform.list_packages()


@router.get("/tool-connections")
def list_tool_connections(workspace_id: str | None = None, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.list_connections(workspace_id)


@router.post("/tool-connections", status_code=201)
def create_tool_connection(request: ToolConnectionCreate, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.create_connection(request)


@router.get("/tool-connections/{connection_id}")
def get_tool_connection(connection_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_tool_connection(connection_id)


@router.patch("/tool-connections/{connection_id}")
def update_tool_connection(
    connection_id: str,
    request: ToolConnectionUpdate,
    app: AppState = Depends(state),
) -> Any:
    return app.tool_platform.update_connection(connection_id, request)


@router.delete("/tool-connections/{connection_id}")
def delete_tool_connection(connection_id: str, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.delete_connection(connection_id)


@router.post("/tool-connections/{connection_id}/secrets")
def put_tool_connection_secrets(
    connection_id: str,
    request: ToolSecretsUpdate,
    app: AppState = Depends(state),
) -> Any:
    return app.tool_platform.put_secrets(connection_id, request)


@router.delete("/tool-connections/{connection_id}/secrets/{name}")
def delete_tool_connection_secret(
    connection_id: str,
    name: str,
    app: AppState = Depends(state),
) -> Any:
    """Permanently clear one encrypted value; the response never contains its old value."""

    return app.tool_platform.delete_secret(connection_id, name)


@router.post("/tool-connections/{connection_id}/test")
async def test_tool_connection(connection_id: str, app: AppState = Depends(state)) -> Any:
    return await app.tool_platform.connection_health(connection_id)


@router.get("/mcp-servers")
def list_mcp_servers(app: AppState = Depends(state)) -> Any:
    return app.store.list_mcp_servers()


@router.post("/mcp-servers", status_code=201)
def create_mcp_server(request: McpServerCreate, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.create_mcp_server(request)


@router.get("/mcp-servers/{server_id}")
def get_mcp_server(server_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_mcp_server(server_id)


@router.patch("/mcp-servers/{server_id}")
def update_mcp_server(
    server_id: str, request: McpServerUpdate, app: AppState = Depends(state)
) -> Any:
    return app.tool_platform.update_mcp_server(server_id, request)


@router.delete("/mcp-servers/{server_id}")
def delete_mcp_server(server_id: str, app: AppState = Depends(state)) -> Any:
    return app.tool_platform.delete_mcp_server(server_id)


@router.post("/mcp-servers/{server_id}/discover")
async def discover_mcp_server(server_id: str, app: AppState = Depends(state)) -> Any:
    return await app.tool_platform.discover_mcp_server(server_id)


@router.post("/mcp-servers/{server_id}/test")
async def test_mcp_server(server_id: str, app: AppState = Depends(state)) -> Any:
    return await app.tool_platform.discover_mcp_server(server_id)


@router.get("/tool-calls")
def list_tool_calls(
    run_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    app: AppState = Depends(state),
) -> Any:
    return [
        _tool_invocation_projection(item) for item in app.store.list_tool_invocations(run_id, limit)
    ]


@router.get("/tool-invocations/{invocation_id}")
def get_tool_invocation(invocation_id: str, app: AppState = Depends(state)) -> Any:
    return _tool_invocation_projection(app.store.get_tool_invocation(invocation_id))


@router.post("/tool-invocations/{invocation_id}/resume")
async def resume_tool_invocation(invocation_id: str, app: AppState = Depends(state)) -> Any:
    result = await app.tool_broker.resume(invocation_id)
    return _tool_invocation_projection(ToolInvocationView.model_validate(result))


@router.post("/tools/{tool_name}/test")
async def test_tool(
    tool_name: str, request: ToolTestRequest, app: AppState = Depends(state)
) -> Any:
    manifest = app.tool_registry.get(tool_name)
    arguments = dict(request.arguments)
    if request.connection_id:
        configured = arguments.get("connection_id")
        if configured is not None and configured != request.connection_id:
            raise ValueError("connection_id conflicts with the arguments object")
        arguments["connection_id"] = request.connection_id
    workspace_id = request.workspace_id
    if not request.run_id or not request.agent_instance_id:
        raise ValueError(
            "tool tests require run_id and agent_instance_id so current grants can be enforced"
        )
    if request.run_id:
        run = app.store.get_run(request.run_id)
        workspace_id = workspace_id or run.workspace_id
    if request.agent_instance_id:
        agent = app.store.get_agent_instance(request.agent_instance_id)
        if request.run_id and agent.run_id != request.run_id:
            raise ValueError("agent_instance_id is outside the selected run")
    grants = app.tool_broker.current_agent_grants(request.agent_instance_id)
    needs_network = manifest.network_scope.get("profile", "deny") != "deny" or (
        manifest.execution_backend in {"connector", "http", "mcp"}
        and manifest.side_effect
        in {"external_read", "external_write", "credentialed_action", "destructive"}
    )
    policy_decision = app.policy.evaluate_tool(
        grants, manifest.name, manifest.side_effect, needs_network
    )
    if not policy_decision.allowed and not policy_decision.requires_approval:
        raise PolicyDenied(policy_decision.reason)
    validation = await app.tool_platform.validate_invocation(
        manifest,
        arguments,
        workspace_id=workspace_id or "",
        grants=grants,
    )
    connection, _ = app.tool_platform.resolve_connection(
        manifest,
        arguments,
        workspace_id=workspace_id or "",
        grants=grants,
        decrypt_secrets=False,
    )
    decision = {
        "valid": True,
        "dry_run": request.dry_run,
        "tool": manifest.name,
        "version": manifest.version,
        "connection_id": connection.public.id if connection is not None else None,
        "required_authority": (
            manifest.required_authority.value if manifest.required_authority else None
        ),
        "requires_approval": policy_decision.requires_approval,
        "would_execute": not request.dry_run,
        **validation,
    }
    if request.dry_run:
        if request.run_id and request.agent_instance_id and workspace_id:
            app.store.record_tool_test(
                workspace_id=workspace_id,
                run_id=request.run_id,
                agent_instance_id=request.agent_instance_id,
                tool_name=tool_name,
                request={**request.model_dump(mode="json"), "arguments": arguments},
                result=decision,
            )
        return decision
    if not workspace_id:
        raise ValueError("selected run has no workspace")
    return await app.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace_id,
            run_id=request.run_id,
            agent_instance_id=request.agent_instance_id,
            tool_name=tool_name,
            arguments=arguments,
            correlation_id=new_id("corr"),
        ),
        grants,
    )
