from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

import jsonschema
from pydantic import ConfigDict, Field, field_validator, model_validator
from referencing import Registry

from punty.domain import StrictModel
from punty.schema_security import validate_local_reference_graph

_TOOL_NAME = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
_SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SENSITIVE_CONFIG_KEYS = {
    "api_key",
    "apikey",
    "access_token",
    "authorization",
    "client_secret",
    "cookie",
    "credentials",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "token",
}
_SENSITIVE_HEADERS = {
    "api-key",
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
    "x-api-key",
}
_SAFE_STATIC_HEADERS = {
    "accept",
    "accept-language",
    "content-type",
    "notion-version",
    "user-agent",
    "x-github-api-version",
}
_SENSITIVE_ARGUMENT_WORDS = {
    "api_key",
    "apikey",
    "access_token",
    "authorization",
    "client_secret",
    "cookie",
    "credential",
    "credentials",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "token",
}
_SAFE_REFERENCE_ARGUMENTS = {
    "connection_id",
    "credential_id",
    "ref",
    "secret_name",
    "secret_ref",
    "token_id",
}
_UNTRUSTED_SCHEMA_ANNOTATIONS = {
    "$comment",
    "contentEncoding",
    "contentMediaType",
    "default",
    "deprecated",
    "description",
    "example",
    "examples",
    "format",
    "readOnly",
    "title",
    "writeOnly",
}
_UNTRUSTED_SCHEMA_REGEX = {"pattern", "patternProperties"}
MAX_TOOL_SCHEMA_BYTES = 512 * 1024
MAX_TOOL_SCHEMA_DEPTH = 64
MAX_TOOL_SCHEMA_NODES = 20_000


_LOCAL_ONLY_SCHEMA_REGISTRY: Registry[Any] = Registry()


def validate_tool_value(value: Any, schema: dict[str, Any]) -> None:
    """Validate without permitting JSON Schema to retrieve network resources."""

    _validate_schema_security(schema)
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as error:
        raise ValueError(f"invalid JSON Schema: {error.message}") from error
    jsonschema.Draft202012Validator(schema, registry=_LOCAL_ONLY_SCHEMA_REGISTRY).validate(value)


def reject_untrusted_schema_features(schema: dict[str, Any]) -> None:
    """Disallow regex execution in operator/MCP-controlled schemas."""

    def walk(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                walk(child)
            return
        if not isinstance(item, dict):
            return
        forbidden = _UNTRUSTED_SCHEMA_REGEX.intersection(item)
        if forbidden:
            raise ValueError(
                "untrusted tool schemas cannot contain regex keywords: "
                + ", ".join(sorted(forbidden))
            )
        for child in item.values():
            walk(child)

    walk(schema)


def sanitize_untrusted_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Keep validation shape while removing remote prompt text and regex code."""

    def clean(item: Any) -> Any:
        if isinstance(item, list):
            return [clean(child) for child in item]
        if not isinstance(item, dict):
            return item
        return {
            str(key): clean(child)
            for key, child in item.items()
            if key not in _UNTRUSTED_SCHEMA_ANNOTATIONS and key not in _UNTRUSTED_SCHEMA_REGEX
        }

    cleaned = clean(schema)
    assert isinstance(cleaned, dict)
    return cleaned


def _validate_schema_security(value: dict[str, Any]) -> None:
    nodes = 0

    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > MAX_TOOL_SCHEMA_NODES:
            raise ValueError("tool JSON Schema exceeds its structural node limit")
        if depth > MAX_TOOL_SCHEMA_DEPTH:
            raise ValueError("tool JSON Schema exceeds its nesting-depth limit")
        if isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
            continue
        if not isinstance(item, dict):
            continue
        for reference_key in ("$ref", "$dynamicRef", "$recursiveRef"):
            reference = item.get(reference_key)
            if isinstance(reference, str) and not reference.startswith("#"):
                raise ValueError("tool JSON Schema references must be local fragments")
        identifier = item.get("$id")
        if isinstance(identifier, str) and identifier and not identifier.startswith("#"):
            raise ValueError("tool JSON Schema may not establish an external base identifier")
        stack.extend((child, depth + 1) for child in item.values())
    encoded_size = 0
    try:
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        for chunk in encoder.iterencode(value):
            encoded_size += len(chunk.encode("utf-8"))
            if encoded_size > MAX_TOOL_SCHEMA_BYTES:
                raise ValueError("tool JSON Schema exceeds the 512 KiB limit")
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).endswith("exceeds the 512 KiB limit"):
            raise
        raise ValueError("tool JSON Schema must be bounded JSON") from exc
    validate_local_reference_graph(
        value,
        label="tool JSON Schema",
        max_expanded_nodes=MAX_TOOL_SCHEMA_NODES,
    )


def _sensitive_argument_name(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    if normalized in _SAFE_REFERENCE_ARGUMENTS:
        return False
    if normalized in _SENSITIVE_ARGUMENT_WORDS:
        return True
    return any(
        normalized.startswith(f"{word}_") or normalized.endswith(f"_{word}")
        for word in _SENSITIVE_ARGUMENT_WORDS
    )


def reject_sensitive_tool_arguments(value: Any) -> None:
    """Reject model-supplied credential material before it reaches audit storage.

    Tool arguments may select an encrypted connection or a named reference, but
    plaintext authentication fields are never part of the model/tool contract.
    The exception deliberately names only the offending field, never its value.
    """

    if isinstance(value, list):
        for item in value:
            reject_sensitive_tool_arguments(item)
        return
    if not isinstance(value, dict):
        return
    for key, item in value.items():
        if _sensitive_argument_name(str(key)):
            raise ValueError(
                f"tool argument field {str(key)!r} may contain credential material; "
                "select an encrypted connection or secret reference instead"
            )
        reject_sensitive_tool_arguments(item)


def _reject_sensitive_schema_properties(schema: Any) -> None:
    if isinstance(schema, list):
        for item in schema:
            _reject_sensitive_schema_properties(item)
        return
    if not isinstance(schema, dict):
        return
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name in properties:
            if _sensitive_argument_name(str(name)):
                raise ValueError(
                    f"tool input schema field {str(name)!r} may contain credential material"
                )
    for child in schema.values():
        _reject_sensitive_schema_properties(child)


def _validate_public_connection_config(value: dict[str, Any]) -> dict[str, Any]:
    """Reject credentials in API-visible config while permitting named vault references."""

    def walk(item: Any, path: tuple[str, ...]) -> None:
        if isinstance(item, list):
            for index, child in enumerate(item):
                walk(child, (*path, str(index)))
            return
        if not isinstance(item, dict):
            return
        if path and path[-1] == "headers":
            for header, header_value in item.items():
                normalized_header = str(header).strip().lower()
                if (
                    normalized_header in _SENSITIVE_HEADERS
                    or normalized_header not in _SAFE_STATIC_HEADERS
                ):
                    raise ValueError(
                        "only reviewed non-secret static headers are allowed; authentication "
                        "headers must use config.auth and encrypted secret references"
                    )
                if (
                    not isinstance(header_value, str)
                    or len(header_value) > 500
                    or any(character in header_value for character in ("\r", "\n", "\x00"))
                ):
                    raise ValueError("static header values must be bounded plain text")
            return
        if path and path[-1] == "secret_env":
            if any(
                not isinstance(reference, str) or not _SECRET_NAME.fullmatch(reference)
                for reference in item.values()
            ):
                raise ValueError("config.secret_env values must be encrypted secret references")
            return
        for key, child in item.items():
            normalized = str(key).strip().lower().replace("-", "_")
            child_path = (*path, normalized)
            named_reference = child_path[-2:] == ("auth", "secret") or (
                len(child_path) == 1 and normalized == "dsn_secret"
            )
            if (normalized in _SENSITIVE_CONFIG_KEYS or normalized.endswith("_password")) and not (
                named_reference and isinstance(child, str) and _SECRET_NAME.fullmatch(child)
            ):
                raise ValueError(
                    f"config.{'.'.join(child_path)} cannot contain credential material; "
                    "declare an encrypted secret name instead"
                )
            walk(child, child_path)

    walk(value, ())
    auth = value.get("auth")
    if auth is not None:
        if not isinstance(auth, dict):
            raise ValueError("config.auth must be an object")
        kind = auth.get("kind", auth.get("type"))
        if kind not in {"bearer", "api_key", "header", "basic"}:
            raise ValueError("config.auth.kind is unsupported")
        if not isinstance(auth.get("secret"), str):
            raise ValueError("config.auth.secret must name an encrypted secret")
        if kind in {"api_key", "header"} and not isinstance(auth.get("header"), str):
            raise ValueError("API-key authentication requires a header name")
        if kind == "basic" and not isinstance(auth.get("username"), str):
            raise ValueError("basic authentication requires a public username")
        if kind == "basic" and any(
            character in str(auth["username"]) for character in ("\r", "\n", ":")
        ):
            raise ValueError("basic authentication username is invalid")
    maximum = value.get("max_response_bytes")
    if maximum is not None and (
        not isinstance(maximum, int)
        or isinstance(maximum, bool)
        or maximum < 1
        or maximum > 100 * 1024 * 1024
    ):
        raise ValueError("config.max_response_bytes must be from 1 through 104857600")
    return value


def _connection_secret_references(config: dict[str, Any]) -> set[str]:
    references: set[str] = set()
    auth = config.get("auth")
    if isinstance(auth, dict) and isinstance(auth.get("secret"), str):
        references.add(str(auth["secret"]))
    dsn_secret = config.get("dsn_secret")
    if isinstance(dsn_secret, str):
        references.add(dsn_secret)
    secret_env = config.get("secret_env")
    if isinstance(secret_env, dict):
        references.update(str(item) for item in secret_env.values())
    return references


def _validate_public_base_url(value: str | None) -> str | None:
    if value is None:
        return None
    if any(character in value for character in ("\r", "\n", "\x00")):
        raise ValueError("base_url contains control characters")
    parts = urlsplit(value)
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url userinfo is forbidden; use encrypted connection secrets")
    return value


class ToolAuthority(StrEnum):
    """Independent authority dimensions used by connections and grants.

    They are deliberately not ordered. A connection with ``write`` authority does
    not implicitly receive ``delete`` authority, and neither implies ``read``.
    """

    READ = "read"
    WRITE = "write"
    DELETE = "delete"


class ToolHealth(StrEnum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    UNAVAILABLE = "unavailable"


class ToolConsentProjection(StrictModel):
    """Manifest-declared safe selectors used to build operator consent evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_type: Literal[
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
    selector_paths: tuple[str, ...] = Field(default=(), max_length=4)
    context: Literal["workspace", "run", "agent"] | None = None
    operation_path: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+))*$",
    )
    fingerprint_paths: tuple[str, ...] = Field(default=(), max_length=8)
    target_label: str = Field(
        min_length=1,
        max_length=160,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    review_summary: str = Field(
        min_length=1,
        max_length=500,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )

    @field_validator("selector_paths", "fingerprint_paths")
    @classmethod
    def validate_selector_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+))*$")
        if len(value) != len(set(value)):
            raise ValueError("consent selector paths must be unique")
        if any(pattern.fullmatch(item) is None for item in value):
            raise ValueError("consent selector paths use bounded dotted names and indexes")
        return value

    @model_validator(mode="after")
    def require_target_source(self) -> ToolConsentProjection:
        if bool(self.selector_paths) == bool(self.context):
            raise ValueError("consent projection requires selectors or one context target")
        return self


class ToolManifest(StrictModel):
    schema_version: Literal[1] = 1
    name: str
    version: str
    title: str
    description: str
    source: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    execution_backend: Literal["in_process", "sandbox", "connector", "http", "mcp"]
    side_effect: Literal[
        "read_only",
        "workspace_write",
        "external_read",
        "external_write",
        "host_control",
        "credentialed_action",
        "destructive",
    ]
    idempotency: str
    retry_safe: bool
    timeout_seconds: int = Field(ge=1, le=3600)
    resource_profile: dict[str, Any] = Field(default_factory=dict)
    filesystem_scope: dict[str, list[str]] = Field(default_factory=dict)
    network_scope: dict[str, Any] = Field(default_factory=dict)
    secret_dependencies: list[str] = Field(default_factory=list)
    trust: Literal["trusted", "untrusted"] = "untrusted"
    enabled: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Persistent/dynamic tool fields. Built-ins leave these unset.
    package_id: str | None = None
    adapter: str | None = None
    connection_id: str | None = None
    required_authority: ToolAuthority | None = None
    transport_config: dict[str, Any] = Field(default_factory=dict)
    consent_projection: ToolConsentProjection | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _TOOL_NAME.fullmatch(value):
            raise ValueError("tool name must be a dotted, lowercase capability name")
        return value

    @field_validator("version")
    @classmethod
    def validate_version(cls, value: str) -> str:
        if not _VERSION.fullmatch(value):
            raise ValueError("tool version must be semantic version syntax")
        return value

    @field_validator("input_schema", "output_schema")
    @classmethod
    def validate_json_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        # Resource and reference bounds must run before jsonschema's recursive
        # meta-validation so adversarial definitions fail as typed validation errors.
        _validate_schema_security(value)
        try:
            jsonschema.Draft202012Validator.check_schema(value)
        except jsonschema.SchemaError as error:
            raise ValueError(f"invalid JSON Schema: {error.message}") from error
        return value

    @field_validator("input_schema")
    @classmethod
    def validate_no_credential_inputs(cls, value: dict[str, Any]) -> dict[str, Any]:
        _reject_sensitive_schema_properties(value)
        return value

    @field_validator("secret_dependencies")
    @classmethod
    def validate_secret_names(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("secret_dependencies must be unique")
        if any(not _SECRET_NAME.fullmatch(item) for item in value):
            raise ValueError("secret dependencies are uppercase references, never secret values")
        return value

    @model_validator(mode="after")
    def validate_transport(self) -> ToolManifest:
        if self.execution_backend in {"connector", "http", "mcp"} and not self.adapter:
            raise ValueError("dynamic tools require an adapter")
        if self.execution_backend in {"connector", "http", "mcp"} and self.side_effect in {
            "read_only",
            "workspace_write",
        }:
            raise ValueError(
                "dynamic tools must declare external_read or a stronger governed side effect"
            )
        if (
            self.execution_backend in {"http", "mcp"}
            and not self.connection_id
            and self.transport_config.get("connection_argument") is not True
            and not (
                self.execution_backend == "mcp"
                and isinstance(self.transport_config.get("server_id"), str)
            )
        ):
            raise ValueError(
                "network and MCP tools require a bound connection_id or "
                "transport_config.connection_argument=true"
            )
        if self.side_effect in {"external_read", "read_only"}:
            inferred = ToolAuthority.READ
        elif self.side_effect in {"external_write", "workspace_write", "credentialed_action"}:
            inferred = ToolAuthority.WRITE
        else:
            inferred = ToolAuthority.DELETE
        if self.execution_backend in {"connector", "http", "mcp"}:
            self.required_authority = self.required_authority or inferred
        if self.adapter == "http":
            method = str(self.transport_config.get("method", "GET")).upper()
            if method in {"GET", "HEAD"}:
                expected = ToolAuthority.READ
                permitted_effects = {"external_read"}
            elif method in {"POST", "PUT", "PATCH"}:
                expected = ToolAuthority.WRITE
                permitted_effects = {"external_write", "credentialed_action"}
            elif method == "DELETE":
                expected = ToolAuthority.DELETE
                permitted_effects = {"destructive"}
            else:
                raise ValueError(
                    "generic HTTP manifests use only GET, HEAD, POST, PUT, PATCH, DELETE"
                )
            if self.required_authority is not expected or self.side_effect not in permitted_effects:
                raise ValueError(
                    f"generic HTTP {method} is incompatible with declared authority/side effect"
                )
        return self


class ToolRequest(StrictModel):
    tool_call_id: str
    workspace_id: str
    run_id: str
    agent_instance_id: str
    tool_name: str
    arguments: dict[str, Any]
    correlation_id: str
    causation_id: str | None = None
    #: The provider's own opaque id for this call (``call_g684vod9``), when a model
    #: produced it. It is provenance only: it is not unique across turns and joins no
    #: harness row, so ``tool_call_id`` stays a harness ``toolcall_`` id.
    provider_call_id: str | None = None


class WorkspacePlatformToolRequest(StrictModel):
    """Non-agent authority for a platform-owned tool inside one workspace."""

    tool_call_id: str
    workspace_id: str
    tool_name: str
    arguments: dict[str, Any]
    correlation_id: str
    causation_id: str | None = None
    actor_id: str = "hook_service"


class ToolPackageCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    version: str
    description: str | None = Field(default="", max_length=4000)
    source: str = Field(default="operator", min_length=1, max_length=500)
    version_pin: str | None = Field(default=None, max_length=200)
    enabled: bool = True
    manifests: list[ToolManifest] = Field(min_length=1, max_length=500)

    @field_validator("version")
    @classmethod
    def validate_version(cls, value: str) -> str:
        if not _VERSION.fullmatch(value):
            raise ValueError("package version must be semantic version syntax")
        return value


class ToolPackageUpdate(StrictModel):
    description: str | None = Field(default=None, max_length=4000)
    enabled: bool | None = None
    version_pin: str | None = Field(default=None, max_length=200)


class ToolPackageView(StrictModel):
    id: str
    name: str
    version: str
    description: str
    source: str
    version_pin: str | None
    enabled: bool
    status: Literal["installed", "disabled", "unavailable", "error"]
    health_status: ToolHealth
    health_message: str | None
    manifest_count: int
    created_at: str
    updated_at: str


class ToolConnectionCreate(StrictModel):
    workspace_id: str | None = None
    name: str = Field(min_length=1, max_length=120)
    provider: str = Field(min_length=1, max_length=120)
    transport: Literal["http", "mcp_http", "mcp_stdio", "native"]
    base_url: str | None = Field(default=None, max_length=2048)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=100)
    allowed_ports: set[int] = Field(default_factory=lambda: {443})
    allow_private_network: bool = False
    authorities: set[ToolAuthority] = Field(default_factory=lambda: {ToolAuthority.READ})
    scopes: set[str] = Field(default_factory=set)
    secret_names: set[str] = Field(default_factory=set)
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("secret_names")
    @classmethod
    def validate_secret_names(cls, value: set[str]) -> set[str]:
        if any(not _SECRET_NAME.fullmatch(item) for item in value):
            raise ValueError("secret_names must contain uppercase secret references")
        return value

    @field_validator("allowed_ports")
    @classmethod
    def validate_allowed_ports(cls, value: set[int]) -> set[int]:
        if not value or len(value) > 100 or any(port < 1 or port > 65535 for port in value):
            raise ValueError(
                "allowed_ports must contain 1 to 100 unique ports from 1 through 65535"
            )
        return value

    @field_validator("config")
    @classmethod
    def validate_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _validate_public_connection_config(value)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        return _validate_public_base_url(value)

    @model_validator(mode="after")
    def validate_endpoint(self) -> ToolConnectionCreate:
        if self.transport in {"http", "mcp_http"} and not self.base_url:
            raise ValueError("HTTP connections require base_url")
        if self.transport in {"http", "mcp_http"} and not self.allowed_hosts:
            raise ValueError("HTTP connections require a non-empty host allowlist")
        if self.transport in {"http", "mcp_http"} and self.base_url:
            parts = urlsplit(self.base_url)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ValueError("HTTP connection base_url must be an absolute HTTP(S) URL")
            if parts.scheme == "http" and not self.allow_private_network:
                raise ValueError(
                    "plain HTTP is permitted only for explicit private-network connections"
                )
            try:
                port = parts.port or (443 if parts.scheme == "https" else 80)
            except ValueError as error:
                raise ValueError("HTTP connection base_url port is invalid") from error
            if port not in self.allowed_ports:
                raise ValueError("base_url port must be present in allowed_ports")
        if self.transport == "mcp_stdio" and self.base_url:
            raise ValueError("stdio connections cannot define base_url")
        undeclared = _connection_secret_references(self.config) - self.secret_names
        if undeclared:
            raise ValueError(
                "config references undeclared encrypted secrets: " + ", ".join(sorted(undeclared))
            )
        return self


class ToolConnectionUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, max_length=2048)
    allowed_hosts: list[str] | None = Field(default=None, max_length=100)
    allowed_ports: set[int] | None = None
    allow_private_network: bool | None = None
    authorities: set[ToolAuthority] | None = None
    scopes: set[str] | None = None
    secret_names: set[str] | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None

    @field_validator("allowed_ports")
    @classmethod
    def validate_allowed_ports(cls, value: set[int] | None) -> set[int] | None:
        if value is not None and (
            not value or len(value) > 100 or any(port < 1 or port > 65535 for port in value)
        ):
            raise ValueError(
                "allowed_ports must contain 1 to 100 unique ports from 1 through 65535"
            )
        return value

    @field_validator("config")
    @classmethod
    def validate_config(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if value is None else _validate_public_connection_config(value)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        return _validate_public_base_url(value)


class ToolConnectionView(StrictModel):
    id: str
    workspace_id: str | None
    name: str
    provider: str
    transport: str
    base_url: str | None
    allowed_hosts: list[str]
    allowed_ports: set[int]
    allow_private_network: bool
    authorities: set[ToolAuthority]
    scopes: set[str]
    secret_names: set[str]
    configured_secret_names: set[str]
    config: dict[str, Any]
    enabled: bool
    status: Literal["configured", "disabled", "unavailable", "error"]
    health_status: ToolHealth
    health_message: str | None
    version: int
    created_at: str
    updated_at: str


class ToolSecretsUpdate(StrictModel):
    secrets: dict[str, str] = Field(min_length=1, max_length=50)

    @field_validator("secrets")
    @classmethod
    def validate_secrets(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not _SECRET_NAME.fullmatch(name) for name in value):
            raise ValueError("secret field names must be uppercase references")
        if any(not secret for secret in value.values()):
            raise ValueError("secret values cannot be empty")
        sizes = [len(secret.encode("utf-8")) for secret in value.values()]
        if any(size > 64 * 1024 for size in sizes):
            raise ValueError("each encrypted secret value is limited to 64 KiB")
        if sum(sizes) > 1024 * 1024:
            raise ValueError("encrypted secret updates are limited to 1 MiB total")
        return value


class McpServerCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    transport: Literal["stdio", "http"]
    command: list[str] = Field(default_factory=list, max_length=100)
    url: str | None = Field(default=None, max_length=2048)
    version_pin: str = Field(min_length=1, max_length=200)
    connection_id: str | None = None
    enabled: bool = True
    allowed_tools: set[str] = Field(default_factory=set)
    tool_authorities: dict[str, ToolAuthority] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        return _validate_public_base_url(value)

    @model_validator(mode="after")
    def validate_transport(self) -> McpServerCreate:
        if self.transport == "stdio" and not self.command:
            raise ValueError("stdio MCP servers require an argument-vector command")
        if self.transport == "http" and (not self.url or not self.connection_id):
            raise ValueError("HTTP MCP servers require url and connection_id")
        if self.transport == "stdio" and self.url:
            raise ValueError("stdio MCP servers cannot define url")
        if "*" in self.version_pin or not self.version_pin.strip():
            raise ValueError("MCP servers require an exact server-reported version pin")
        if set(self.tool_authorities) != self.allowed_tools:
            raise ValueError(
                "every explicitly allowed MCP tool requires an exact authority classification"
            )
        return self


class McpServerUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    command: list[str] | None = Field(default=None, max_length=100)
    url: str | None = Field(default=None, max_length=2048)
    version_pin: str | None = Field(default=None, min_length=1, max_length=200)
    connection_id: str | None = None
    enabled: bool | None = None
    allowed_tools: set[str] | None = None
    tool_authorities: dict[str, ToolAuthority] | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        return _validate_public_base_url(value)

    @field_validator("version_pin")
    @classmethod
    def validate_version_pin(cls, value: str | None) -> str | None:
        if value is not None and ("*" in value or not value.strip()):
            raise ValueError("MCP servers require an exact server-reported version pin")
        return value


class McpServerView(StrictModel):
    id: str
    name: str
    transport: str
    command: list[str]
    url: str | None
    version_pin: str
    connection_id: str | None
    enabled: bool
    allowed_tools: set[str]
    tool_authorities: dict[str, ToolAuthority]
    discovered_tools: list[dict[str, Any]]
    discovered_tool_count: int
    health_status: ToolHealth
    health_message: str | None
    version: int
    created_at: str
    updated_at: str


class ToolTestRequest(StrictModel):
    arguments: dict[str, Any] = Field(default_factory=dict)
    workspace_id: str | None = None
    run_id: str | None = None
    agent_instance_id: str | None = None
    connection_id: str | None = None
    dry_run: bool = True


class ToolInvocationView(StrictModel):
    id: str
    tool_call_id: str
    workspace_id: str
    run_id: str
    agent_instance_id: str
    tool_name: str
    state: Literal["awaiting_approval", "running", "succeeded", "failed", "denied"]
    approval_id: str | None
    request: dict[str, Any]
    result: dict[str, Any] | None
    error: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    lease_expires_at: str | None = None
    attempt_count: int = 0
    continuation_state: Literal["none", "pending", "dispatching", "dispatched", "indeterminate"] = (
        "none"
    )
    continuation_lease_owner: str | None = None
    continuation_lease_expires_at: str | None = None
    continuation_dispatched_at: str | None = None
