from __future__ import annotations

from typing import Any, cast

import jsonschema
import pytest

from punty.integrations.external_adapters import (
    ConfiguredRestAdapter,
    ConnectorConfigurationError,
    PostgresToolAdapter,
    PublicLocationAdapter,
    PublicResearchAdapter,
    external_handlers,
)
from punty.integrations.provider_presets import connection_presets
from punty.tools.connectors import ConnectorContext, ResolvedConnection
from punty.tools.external_catalog import external_tools, provider_operation_scope
from punty.tools.models import ToolConnectionView, ToolHealth
from punty.tools.network import SafeHttpClient, UnsafeEgress


class FakeHttpClient:
    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self.responses = responses or [
            {"status_code": 200, "content_type": "application/json", "body": {"id": "42"}}
        ]
        self.requests: list[dict[str, Any]] = []

    async def request(self, method: str, **kwargs: Any) -> dict[str, Any]:
        self.requests.append({"method": method, **kwargs})
        return self.responses.pop(0)


def manifest(name: str):  # type: ignore[no-untyped-def]
    return next(item for item in external_tools() if item.name == name)


def test_external_manifests_and_presets_bind_exact_operation_scopes() -> None:
    manifests = {item.name: item for item in external_tools()}
    for item in manifests.values():
        providers = item.transport_config["providers"]
        scope_map = item.transport_config["provider_scopes"]
        assert set(scope_map) == set(providers)
        operations = item.input_schema["properties"]["operation"]["enum"]
        for provider in providers:
            assert scope_map[provider] == [
                provider_operation_scope(provider, item.name, operation) for operation in operations
            ]

    for preset in connection_presets():
        declared = set(preset["scopes"])
        for capability in preset["capabilities"]:
            item = manifests[capability]
            provider_scopes = item.transport_config["provider_scopes"]
            assert preset["provider"] in provider_scopes
            configured_routes = preset["config"]["routes"].get(capability)
            expected = {
                provider_operation_scope(preset["provider"], capability, operation)
                for operation in (
                    configured_routes
                    if isinstance(configured_routes, dict) and configured_routes
                    else item.input_schema["properties"]["operation"]["enum"]
                )
            }
            assert expected <= declared


def connection(
    *,
    provider: str = "google-workspace",
    config: dict[str, Any] | None = None,
    authorities: set[str] | None = None,
    allowed_hosts: list[str] | None = None,
    allowed_ports: set[int] | None = None,
    allow_private_network: bool = False,
    secret_value: str = "do-not-leak",
) -> ResolvedConnection:
    public = ToolConnectionView(
        id="connection_01",
        workspace_id="workspace_01",
        name="Account",
        provider=provider,
        transport="http",
        base_url="https://api.example.com",
        allowed_hosts=allowed_hosts or ["api.example.com"],
        allowed_ports=allowed_ports or {443},
        allow_private_network=allow_private_network,
        authorities=cast(Any, authorities or {"read", "write", "delete"}),
        scopes=set(),
        secret_names={"ACCESS_TOKEN"},
        configured_secret_names={"ACCESS_TOKEN"},
        config=config
        or {
            "auth": {"kind": "bearer", "secret": "ACCESS_TOKEN"},
            "routes": {},
        },
        enabled=True,
        status="configured",
        health_status=ToolHealth.HEALTHY,
        health_message=None,
        version=1,
        created_at="2026-08-10T00:00:00Z",
        updated_at="2026-08-10T00:00:00Z",
    )
    return ResolvedConnection(public=public, _secrets={"ACCESS_TOKEN": secret_value})


def context(resolved: ResolvedConnection | None) -> ConnectorContext:
    return ConnectorContext(
        workspace_id="workspace_01",
        run_id="run_01",
        agent_instance_id="agent_01",
        tool_call_id="toolcall_01",
        connection=resolved,
    )


@pytest.mark.asyncio
async def test_configured_rest_uses_reviewed_route_and_encrypted_auth() -> None:
    fake = FakeHttpClient()
    config = {
        "auth": {"kind": "bearer", "secret": "ACCESS_TOKEN"},
        "routes": {
            "mail.read": {
                "search": {
                    "method": "GET",
                    "path": "/v1/messages",
                    "query_arguments": ["query", "limit"],
                    "resource_id_field": "id",
                }
            }
        },
    }
    adapter = ConfiguredRestAdapter(cast(SafeHttpClient, fake))
    result = await adapter(
        manifest=manifest("mail.read"),
        arguments={
            "operation": "search",
            "connection_id": "connection_01",
            "query": "from:person@example.com",
            "limit": 20,
        },
        context=context(connection(config=config)),
    )

    assert result == {
        "result": {"id": "42"},
        "provider": "google-workspace",
        "resource_ids": ["42"],
    }
    request = fake.requests[0]
    assert request["base_url"] == "https://api.example.com"
    assert request["path"] == "/v1/messages"
    assert request["params"] == {"query": "from:person@example.com", "limit": 20}
    assert request["headers"] == {"authorization": "Bearer do-not-leak"}
    assert "do-not-leak" not in repr(result)


@pytest.mark.asyncio
async def test_configured_rest_refuses_authority_method_mismatch() -> None:
    fake = FakeHttpClient()
    config = {"routes": {"mail.read": {"search": {"method": "POST", "path": "/search"}}}}
    adapter = ConfiguredRestAdapter(cast(SafeHttpClient, fake))

    with pytest.raises(ConnectorConfigurationError, match="read capabilities"):
        await adapter(
            manifest=manifest("mail.read"),
            arguments={"operation": "search", "connection_id": "connection_01"},
            context=context(connection(config=config)),
        )
    assert fake.requests == []


@pytest.mark.asyncio
async def test_configured_rest_dry_run_builds_plan_without_network_or_plaintext() -> None:
    fake = FakeHttpClient()
    config = {
        "auth": {"kind": "bearer", "secret": "ACCESS_TOKEN"},
        "routes": {
            "mail.read": {
                "search": {
                    "method": "GET",
                    "path": "/v1/messages",
                    "query_arguments": ["query", "limit"],
                }
            }
        },
    }
    adapter = ConfiguredRestAdapter(cast(SafeHttpClient, fake))
    plan = await adapter.validate(
        manifest=manifest("mail.read"),
        arguments={"operation": "search", "query": "important", "limit": 5},
        context=context(connection(config=config)),
    )

    assert plan["method"] == "GET"
    assert plan["path"] == "/v1/messages"
    assert plan["network"] == {
        "hosts": ["api.example.com"],
        "ports": [443],
        "private": False,
    }
    assert "do-not-leak" not in repr(plan)
    assert fake.requests == []


@pytest.mark.asyncio
async def test_external_write_preview_does_not_call_provider() -> None:
    fake = FakeHttpClient()
    config = {
        "routes": {
            "mail.manage": {
                "draft": {
                    "method": "POST",
                    "path": "/drafts",
                    "body_arguments": ["fields", "content"],
                }
            }
        }
    }
    adapter = ConfiguredRestAdapter(cast(SafeHttpClient, fake))
    result = await adapter(
        manifest=manifest("mail.manage"),
        arguments={
            "operation": "draft",
            "connection_id": "connection_01",
            "idempotency_key": "draft-key-123",
            "preview_only": True,
            "content": "hello",
        },
        context=context(connection(config=config)),
    )

    assert result["result"]["preview"]["method"] == "POST"
    assert fake.requests == []


@pytest.mark.asyncio
async def test_destructive_connection_requires_exact_resource_confirmation() -> None:
    fake = FakeHttpClient()
    config = {
        "routes": {
            "mail.delete": {"delete_draft": {"method": "DELETE", "path": "/drafts/{resource_id}"}}
        }
    }
    adapter = ConfiguredRestAdapter(cast(SafeHttpClient, fake))
    with pytest.raises(ConnectorConfigurationError, match="exactly match"):
        await adapter(
            manifest=manifest("mail.delete"),
            arguments={
                "operation": "delete_draft",
                "connection_id": "connection_01",
                "resource_id": "draft_01",
                "confirm_resource_id": "draft_02",
                "reason": "duplicate",
            },
            context=context(connection(config=config)),
        )
    assert fake.requests == []


@pytest.mark.asyncio
async def test_public_research_uses_fixed_crossref_host() -> None:
    fake = FakeHttpClient(
        [{"status_code": 200, "content_type": "application/json", "body": {"message": {}}}]
    )
    adapter = PublicResearchAdapter(cast(SafeHttpClient, fake))
    result = await adapter(
        manifest=manifest("scholar.search"),
        arguments={"operation": "works", "query": "agent systems", "limit": 8},
        context=context(None),
    )

    assert result["provider"] == "crossref"
    assert fake.requests[0]["base_url"] == "https://api.crossref.org"
    assert fake.requests[0]["path"] == "/works"


@pytest.mark.asyncio
async def test_atomic_public_research_tools_use_fixed_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUNTY_SEC_USER_AGENT", "Harness Research ops@example.com")
    fake = FakeHttpClient(
        [
            {"status_code": 200, "content_type": "application/json", "body": {"cik": 320193}},
            {"status_code": 200, "content_type": "application/json", "body": [[], []]},
            {"status_code": 200, "content_type": "application/json", "body": {"success": True}},
        ]
    )
    adapter = PublicResearchAdapter(cast(SafeHttpClient, fake))

    await adapter(
        manifest=manifest("sec.filings"),
        arguments={"operation": "submissions", "cik": "320193"},
        context=context(None),
    )
    await adapter(
        manifest=manifest("economic.series"),
        arguments={"operation": "series", "indicator": "NY.GDP.MKTP.CD", "country": "US"},
        context=context(None),
    )
    await adapter(
        manifest=manifest("public_data.search"),
        arguments={"operation": "search", "query": "climate"},
        context=context(None),
    )

    assert [request["base_url"] for request in fake.requests] == [
        "https://data.sec.gov",
        "https://api.worldbank.org",
        "https://catalog.data.gov",
    ]
    assert fake.requests[0]["path"] == "/submissions/CIK0000320193.json"
    assert fake.requests[0]["headers"]["User-Agent"] == "Harness Research ops@example.com"


@pytest.mark.asyncio
async def test_weather_geocodes_then_uses_open_meteo() -> None:
    fake = FakeHttpClient(
        [
            {
                "status_code": 200,
                "content_type": "application/json",
                "body": {"results": [{"latitude": 41.0762, "longitude": -73.8587}]},
            },
            {
                "status_code": 200,
                "content_type": "application/json",
                "body": {"current": {"temperature_2m": 20}},
            },
        ]
    )
    adapter = PublicLocationAdapter(cast(SafeHttpClient, fake))
    result = await adapter(
        manifest=manifest("weather.get"),
        arguments={"operation": "current", "location": "Tarrytown, NY", "days": 2},
        context=context(None),
    )

    assert result["provider"] == "open-meteo"
    assert [item["base_url"] for item in fake.requests] == [
        "https://geocoding-api.open-meteo.com",
        "https://api.open-meteo.com",
    ]
    assert fake.requests[1]["params"]["latitude"] == pytest.approx(41.0762)


@pytest.mark.asyncio
async def test_public_adapter_dry_runs_never_resolve_or_fetch() -> None:
    fake = FakeHttpClient()
    research = await PublicResearchAdapter(cast(SafeHttpClient, fake)).validate(
        manifest=manifest("scholar.search"),
        arguments={"operation": "works", "query": "agent systems"},
        context=context(None),
    )
    location = await PublicLocationAdapter(cast(SafeHttpClient, fake)).validate(
        manifest=manifest("weather.get"),
        arguments={"operation": "current", "location": "Tarrytown, NY"},
        context=context(None),
    )

    assert research["provider"] == "crossref"
    assert location["providers"] == ["open-meteo-geocoding", "open-meteo"]
    assert fake.requests == []


@pytest.mark.parametrize(
    ("tool_name", "sql", "message"),
    [
        ("database.query", "DROP TABLE customers", "does not allow"),
        ("database.query", "SELECT 1; SELECT 2", "only one"),
        ("database.query", "SHOW search_path", "does not allow"),
        ("database.mutate", "UPDATE x SET y=1; DROP TABLE x", "only one"),
        ("database.mutate", "UPDATE x SET y=1 RETURNING repeat('x', 999)", "RETURNING"),
        ("database.delete", "TRUNCATE TABLE x", "does not allow"),
    ],
)
def test_database_statement_boundary(tool_name: str, sql: str, message: str) -> None:
    with pytest.raises(ConnectorConfigurationError, match=message):
        PostgresToolAdapter._validate_statement(tool_name, sql)


@pytest.mark.asyncio
async def test_database_dry_run_validates_sql_without_connecting_or_exposing_dsn() -> None:
    resolved = connection(provider="postgresql", config={"dsn_secret": "ACCESS_TOKEN"})
    plan = await PostgresToolAdapter().validate(
        manifest=manifest("database.query"),
        arguments={
            "operation": "query",
            "fields": {"sql": "SELECT * FROM customers WHERE id=$1", "parameters": [7]},
        },
        context=context(resolved),
    )

    assert plan["statement_type"] == "SELECT"
    assert plan["parameter_count"] == 1
    assert "do-not-leak" not in repr(plan)


@pytest.mark.asyncio
async def test_database_target_requires_pinned_allowlisted_literal_ip() -> None:
    adapter = PostgresToolAdapter()
    resolved = connection(
        provider="postgresql",
        config={"dsn_secret": "ACCESS_TOKEN"},
        allowed_hosts=["127.0.0.1"],
        allowed_ports={5432},
        allow_private_network=True,
        secret_value="postgresql://user:password@127.0.0.1:5432/app",
    )

    assert await adapter._validated_target(resolved, resolved.secret("ACCESS_TOKEN")) == (
        "127.0.0.1",
        5432,
    )

    with pytest.raises(ConnectorConfigurationError, match="literal IP"):
        await adapter._validated_target(
            resolved, "postgresql://user:password@db.internal:5432/app?sslmode=require"
        )
    with pytest.raises(UnsafeEgress, match="outside the connection allowlist"):
        await adapter._validated_target(resolved, "postgresql://user:password@127.0.0.2:5432/app")
    with pytest.raises(ConnectorConfigurationError, match="sslmode=require"):
        await adapter._validated_target(resolved, "postgresql://user:password@10.0.0.5:5432/app")


class _FakeDatabaseCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = iter(rows)

    def __aiter__(self):  # type: ignore[no-untyped-def]
        return self

    async def __anext__(self):  # type: ignore[no-untyped-def]
        try:
            return next(self.rows)
        except StopIteration:
            raise StopAsyncIteration from None


class _FakeDatabaseConnection:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.request: tuple[str, tuple[Any, ...], int] | None = None

    def cursor(self, sql: str, *parameters: Any, prefetch: int):  # type: ignore[no-untyped-def]
        self.request = (sql, parameters, prefetch)
        return _FakeDatabaseCursor(self.rows)


@pytest.mark.asyncio
async def test_database_query_streams_bounded_server_serialized_rows() -> None:
    fake = _FakeDatabaseConnection(
        [
            {"__harness_size": 8, "__harness_json": '{"id":1}'},
            {"__harness_size": 12, "__harness_json": '{"name":"A"}'},
        ]
    )
    adapter = PostgresToolAdapter()

    result = await adapter._bounded_query(
        cast(Any, fake), "SELECT id, name FROM records WHERE id=$1", [7]
    )

    assert result == [{"id": 1}, {"name": "A"}]
    assert fake.request is not None
    assert "pg_column_size" in fake.request[0]
    assert fake.request[1] == (7,)
    assert fake.request[2] == 10

    oversized = _FakeDatabaseConnection(
        [
            {
                "__harness_size": adapter.max_server_row_bytes + 1,
                "__harness_json": None,
            }
        ]
    )
    with pytest.raises(RuntimeError, match="storage limit"):
        await adapter._bounded_query(cast(Any, oversized), "SELECT 1", [])

    tiny_budget = PostgresToolAdapter(max_result_bytes=10)
    with pytest.raises(RuntimeError, match="output limit"):
        await tiny_budget._bounded_query(cast(Any, fake), "SELECT 1", [])


def test_connection_presets_are_unique_credential_free_and_catalog_compatible() -> None:
    presets = connection_presets()
    manifests = {item.name: item for item in external_tools()}

    assert len(presets) >= 20
    assert len({item["id"] for item in presets}) == len(presets)
    for preset in presets:
        assert not set(preset["secret_names"]) & set(preset["config"])
        serialized = repr(preset).lower()
        assert "secret_value" not in serialized
        for tool_name in preset["capabilities"]:
            tool = manifests[tool_name]
            providers = tool.metadata["providers"]
            assert preset["provider"] in providers or "generic-http" in providers


def test_every_external_manifest_has_a_handler_and_valid_contract() -> None:
    manifests = external_tools()
    handlers = external_handlers()

    assert len({item.name for item in manifests}) == len(manifests)
    assert {item.adapter for item in manifests} <= set(handlers)
    for item in manifests:
        jsonschema.Draft202012Validator.check_schema(item.input_schema)
        jsonschema.Draft202012Validator.check_schema(item.output_schema)
        assert item.execution_backend == "connector"
        assert item.enabled is True
        if str(item.required_authority) == "read":
            assert item.idempotency == "idempotent"
            assert item.retry_safe is True
        else:
            assert item.idempotency == "unknown"
            assert item.retry_safe is False


def test_optional_public_connections_still_require_read_authority() -> None:
    public_names = {
        "scholar.search",
        "scholar.get",
        "citation.resolve",
        "public_data.query",
        "weather.get",
        "maps.search",
        "maps.route",
        "scholar.references",
        "sec.filings",
        "sec.facts",
        "economic.series",
        "public_data.search",
    }
    manifests = {item.name: item for item in external_tools()}

    authorities = [manifests[name].required_authority for name in public_names]
    assert all(authority is not None for authority in authorities)
    assert {str(authority) for authority in authorities} == {"read"}


def test_configured_route_supports_nested_operator_reviewed_mappings() -> None:
    arguments = {"fields": {"owner": "a/b", "repo": "project", "title": "Issue"}}
    path = ConfiguredRestAdapter._render_path(
        "/repos/{fields.owner}/{fields.repo}/issues", arguments
    )
    body = ConfiguredRestAdapter._remap(arguments, {"fields.title": "title"})

    assert path == "/repos/a%2Fb/project/issues"
    assert body == {"title": "Issue"}
