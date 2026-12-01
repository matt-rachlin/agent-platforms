"""Operational adapters for the provider-neutral external tool catalog.

There are deliberately two egress paths:

* Public reference services use fixed, reviewed hosts and paths in this module.
* Credentialed services use an operator-owned connection and route table.  The model
  supplies structured arguments, never a URL, host, credential, or HTTP header.

That split lets the catalog stay useful across providers without turning ``api.read``
or a productivity tool into an SSRF/credential-exfiltration primitive.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import asyncpg  # type: ignore[import-untyped]

from punty.tools.connectors import ConnectorContext, ResolvedConnection
from punty.tools.models import ToolManifest
from punty.tools.network import EgressPolicy, SafeHttpClient


class ConnectorConfigurationError(ValueError):
    """The selected connection cannot safely serve the requested capability."""


_SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "cookie",
    "set-cookie",
}
_SAFE_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
_WRITE_METHODS = {"POST", "PUT", "PATCH"}
_DELETE_METHODS = {"DELETE"}
_PATH_PARAMETER = re.compile(r"\{([a-z][a-z0-9_.]*)\}")
_SQL_COMMENT = re.compile(r"(?:--[^\n]*|/\*.*?\*/)", re.DOTALL)


def _result(value: Any, provider: str, *, resource_ids: Sequence[str] = ()) -> dict[str, Any]:
    response: dict[str, Any] = {"result": value, "provider": provider}
    if resource_ids:
        response["resource_ids"] = list(resource_ids)[:1_000]
    return response


def _mapping(value: object, *, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ConnectorConfigurationError(f"{name} must be an object with string keys")
    return dict(value)


def _string_list(value: object, *, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ConnectorConfigurationError(f"{name} must be an array of strings")
    return value


def _connection_headers(connection: ResolvedConnection) -> dict[str, str]:
    config = connection.public.config
    headers_value = config.get("headers")
    headers = _mapping(headers_value, name="connection.config.headers")
    normalized: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in _SENSITIVE_HEADERS:
            raise ConnectorConfigurationError(
                f"secret-bearing header {key!r} must use connection.config.auth"
            )
        if not isinstance(value, str):
            raise ConnectorConfigurationError("configured HTTP header values must be strings")
        normalized[key] = value

    normalized.update(connection.headers())
    return normalized


def _provider_allowed(manifest: ToolManifest, provider: str) -> bool:
    advertised = manifest.metadata.get("providers", [])
    return not advertised or provider in advertised or "generic-http" in advertised


def _confirm_destructive(manifest: ToolManifest, arguments: Mapping[str, Any]) -> None:
    if manifest.required_authority != "delete":
        return
    resource_id = arguments.get("resource_id")
    confirmation = arguments.get("confirm_resource_id")
    if not isinstance(resource_id, str) or confirmation != resource_id:
        raise ConnectorConfigurationError(
            "confirm_resource_id must exactly match the destructive resource_id"
        )


@dataclass(slots=True)
class ConfiguredRestAdapter:
    """Execute an operator-configured route for any credentialed REST capability.

    A connection route table has this form::

        {"routes": {"mail.read": {"search": {
          "method": "GET", "path": "/gmail/v1/users/me/messages",
          "query_arguments": ["query", "limit", "cursor"]
        }}}}

    Paths are configuration, not model input.  Placeholders may reference scalar
    tool arguments and are URL-escaped.  Remaining explicitly selected arguments go
    to the query string or JSON body.
    """

    client: SafeHttpClient

    async def validate(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        """Build the reviewed request plan without decrypting secrets or doing I/O."""

        connection = context.connection
        if connection is None:
            raise ConnectorConfigurationError(
                f"{manifest.name} requires an operator-configured connection"
            )
        public = connection.public
        if not public.enabled or not public.base_url:
            raise ConnectorConfigurationError("the selected connection is not ready")
        if not _provider_allowed(manifest, public.provider):
            raise ConnectorConfigurationError(
                f"provider {public.provider!r} is not compatible with {manifest.name}"
            )
        operation = arguments.get("operation")
        if not isinstance(operation, str):
            raise ConnectorConfigurationError("operation is required")
        _confirm_destructive(manifest, arguments)
        route = self._route(public.config, manifest.name, operation)
        method = str(route.get("method", "GET")).upper()
        if method not in _SAFE_METHODS:
            raise ConnectorConfigurationError(f"HTTP method {method!r} is not supported")
        self._validate_method(manifest, method, route)
        path_template = route.get("path")
        if not isinstance(path_template, str) or not path_template.startswith("/"):
            raise ConnectorConfigurationError("configured route path must be absolute-path form")
        path = self._render_path(path_template, arguments)
        query_names = _string_list(route.get("query_arguments"), name="query_arguments")
        body_names = _string_list(route.get("body_arguments"), name="body_arguments")
        query_map = _mapping(route.get("query_map"), name="query_map")
        body_map = _mapping(route.get("body_map"), name="body_map")
        _mapping(route.get("query"), name="route.query")
        _mapping(route.get("body"), name="route.body")
        self._select(arguments, query_names)
        self._select(arguments, body_names)
        self._remap(arguments, query_map)
        self._remap(arguments, body_map)
        _connection_headers(connection)
        configured_max = int(public.config.get("max_response_bytes", 10_000_000))
        if configured_max < 1 or configured_max > 100_000_000:
            raise ConnectorConfigurationError(
                "max_response_bytes must be between 1 and 100,000,000"
            )
        return {
            "provider": public.provider,
            "connection_id": public.id,
            "operation": operation,
            "method": method,
            "path": path,
            "query_fields": sorted(set(query_names) | set(query_map)),
            "body_fields": sorted(set(body_names) | set(body_map)),
            "requires_approval": manifest.required_authority in {"write", "delete"},
            "network": {
                "hosts": sorted(public.allowed_hosts),
                "ports": sorted(public.allowed_ports),
                "private": public.allow_private_network,
            },
        }

    async def __call__(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        connection = context.connection
        if connection is None:
            raise ConnectorConfigurationError(
                f"{manifest.name} requires an operator-configured connection"
            )
        public = connection.public
        if not public.enabled:
            raise ConnectorConfigurationError("the selected connection is disabled")
        if not public.base_url:
            raise ConnectorConfigurationError("the selected connection has no base URL")
        if not _provider_allowed(manifest, public.provider):
            raise ConnectorConfigurationError(
                f"provider {public.provider!r} is not compatible with {manifest.name}"
            )

        operation = arguments.get("operation")
        if not isinstance(operation, str):
            raise ConnectorConfigurationError("operation is required")
        _confirm_destructive(manifest, arguments)
        route = self._route(public.config, manifest.name, operation)
        method = str(route.get("method", "GET")).upper()
        if method not in _SAFE_METHODS:
            raise ConnectorConfigurationError(f"HTTP method {method!r} is not supported")
        self._validate_method(manifest, method, route)
        path_template = route.get("path")
        if not isinstance(path_template, str) or not path_template.startswith("/"):
            raise ConnectorConfigurationError("configured route path must be absolute-path form")
        path = self._render_path(path_template, arguments)

        query_names = _string_list(route.get("query_arguments"), name="query_arguments")
        body_names = _string_list(route.get("body_arguments"), name="body_arguments")
        query_map = _mapping(route.get("query_map"), name="query_map")
        body_map = _mapping(route.get("body_map"), name="body_map")
        params = {**self._select(arguments, query_names), **self._remap(arguments, query_map)}
        body = {**self._select(arguments, body_names), **self._remap(arguments, body_map)}
        static_query = _mapping(route.get("query"), name="route.query")
        static_body = _mapping(route.get("body"), name="route.body")
        params = {**static_query, **params}
        body = {**static_body, **body}

        headers = _connection_headers(connection)
        if key := arguments.get("idempotency_key"):
            header_name = route.get("idempotency_header", "Idempotency-Key")
            if not isinstance(header_name, str):
                raise ConnectorConfigurationError("idempotency header must be a string")
            headers[header_name] = str(key)

        preview = bool(arguments.get("preview_only"))
        if preview and method in _WRITE_METHODS | _DELETE_METHODS:
            return _result(
                {"preview": {"method": method, "path": path, "query": params, "body": body}},
                public.provider,
            )

        configured_max = int(public.config.get("max_response_bytes", 10_000_000))
        if configured_max < 1 or configured_max > 100_000_000:
            raise ConnectorConfigurationError(
                "max_response_bytes must be between 1 and 100,000,000"
            )
        response = await self.client.request(
            method,
            base_url=public.base_url,
            path=path,
            policy=EgressPolicy(
                allowed_hosts=tuple(public.allowed_hosts),
                allowed_ports=tuple(public.allowed_ports),
                allow_private_network=public.allow_private_network,
                allowed_schemes=("https", "http") if public.allow_private_network else ("https",),
                max_response_bytes=configured_max,
            ),
            headers=headers,
            params=params or None,
            json_body=body or None,
        )
        status = response["status_code"]
        if not isinstance(status, int) or status < 200 or status >= 300:
            raise RuntimeError(f"provider returned HTTP {status}")
        resource_ids = self._resource_ids(response.get("body"), route)
        return _result(response.get("body"), public.provider, resource_ids=resource_ids)

    @staticmethod
    def _route(config: Mapping[str, Any], tool_name: str, operation: str) -> dict[str, Any]:
        routes = _mapping(config.get("routes"), name="connection.config.routes")
        tool_routes = _mapping(routes.get(tool_name), name=f"routes.{tool_name}")
        route = _mapping(tool_routes.get(operation), name=f"routes.{tool_name}.{operation}")
        if not route:
            raise ConnectorConfigurationError(
                f"connection has no reviewed route for {tool_name}:{operation}"
            )
        return route

    @staticmethod
    def _validate_method(manifest: ToolManifest, method: str, route: Mapping[str, Any]) -> None:
        read_methods = {"GET", "HEAD"}
        if route.get("read_only_post") is True:
            read_methods.add("POST")
        if manifest.required_authority == "read" and method not in read_methods:
            raise ConnectorConfigurationError("read capabilities may only use GET or HEAD")
        if manifest.required_authority == "write" and method not in _WRITE_METHODS:
            raise ConnectorConfigurationError("write capabilities may only use POST, PUT or PATCH")
        delete_methods = set(_DELETE_METHODS)
        if route.get("destructive_post") is True:
            delete_methods.add("POST")
        if route.get("destructive_write") is True:
            delete_methods.update(_WRITE_METHODS)
        if manifest.required_authority == "delete" and method not in delete_methods:
            raise ConnectorConfigurationError("delete capabilities must use DELETE")

    @staticmethod
    def _render_path(template: str, arguments: Mapping[str, Any]) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            value = ConfiguredRestAdapter._argument(arguments, name)
            if not isinstance(value, (str, int)):
                raise ConnectorConfigurationError(f"route path requires scalar argument {name!r}")
            return quote(str(value), safe="")

        return _PATH_PARAMETER.sub(replace, template)

    @staticmethod
    def _select(arguments: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
        blocked = {"connection_id", "idempotency_key", "preview_only"}
        return {
            name: arguments[name] for name in names if name not in blocked and name in arguments
        }

    @staticmethod
    def _remap(arguments: Mapping[str, Any], mapping: Mapping[str, Any]) -> dict[str, Any]:
        selected: dict[str, Any] = {}
        for source, target in mapping.items():
            if not isinstance(target, str) or not target:
                raise ConnectorConfigurationError("route argument-map targets must be strings")
            value = ConfiguredRestAdapter._argument(arguments, source, missing=None)
            if value is not None:
                selected[target] = value
        return selected

    @staticmethod
    def _argument(arguments: Mapping[str, Any], path: str, *, missing: Any = ...) -> Any:
        value: Any = arguments
        for part in path.split("."):
            if not isinstance(value, Mapping) or part not in value:
                if missing is ...:
                    raise ConnectorConfigurationError(
                        f"configured route requires argument {path!r}"
                    )
                return missing
            value = value[part]
        return value

    @staticmethod
    def _resource_ids(body: object, route: Mapping[str, Any]) -> list[str]:
        field = route.get("resource_id_field")
        if not isinstance(field, str) or not isinstance(body, dict):
            return []
        value = body.get(field)
        if isinstance(value, (str, int)):
            return [str(value)]
        return []


@dataclass(slots=True)
class PublicResearchAdapter:
    """Fixed-host public scholarly and public-dataset adapters."""

    client: SafeHttpClient
    _sec_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _sec_last_request_at: float = field(default=0.0, init=False, repr=False)

    async def validate(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        if context.connection is not None:
            return await ConfiguredRestAdapter(self.client).validate(
                manifest=manifest, arguments=arguments, context=context
            )
        operation = str(arguments.get("operation", ""))
        provider: str
        if manifest.name == "scholar.search":
            provider = "crossref"
        elif manifest.name == "scholar.get" and operation == "work":
            if not isinstance(arguments.get("resource_id") or arguments.get("query"), str):
                raise ConnectorConfigurationError("scholar.get work requires resource_id")
            provider = "crossref"
        elif manifest.name == "citation.resolve":
            provider = "crossref"
        elif manifest.name == "scholar.references":
            if not isinstance(arguments.get("resource_id") or arguments.get("query"), str):
                raise ConnectorConfigurationError("scholar.references requires resource_id")
            provider = "crossref"
        elif manifest.name in {"sec.filings", "sec.facts"}:
            self._cik(arguments)
            self._sec_user_agent()
            provider = "sec-edgar"
        elif manifest.name == "economic.series":
            if not isinstance(arguments.get("indicator"), str) or not isinstance(
                arguments.get("country", "all"), str
            ):
                raise ConnectorConfigurationError(
                    "economic.series requires indicator and string country"
                )
            provider = "world-bank"
        elif manifest.name == "public_data.search":
            if not isinstance(arguments.get("query"), str):
                raise ConnectorConfigurationError("public_data.search requires query")
            provider = "data-gov"
        elif manifest.name == "public_data.query" and operation == "economic_series":
            fields = _mapping(arguments.get("fields"), name="fields")
            if not isinstance(fields.get("indicator"), str) or not isinstance(
                fields.get("country", "all"), str
            ):
                raise ConnectorConfigurationError(
                    "World Bank economic_series requires fields.indicator and string fields.country"
                )
            provider = "world-bank"
        else:
            raise ConnectorConfigurationError(
                f"{manifest.name}:{operation} requires a configured provider connection"
            )
        return {
            "provider": provider,
            "operation": operation,
            "method": "GET",
            "fixed_host": True,
            "network": "public read-only",
        }

    async def __call__(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        if context.connection is not None:
            return await ConfiguredRestAdapter(self.client)(
                manifest=manifest, arguments=arguments, context=context
            )
        operation = str(arguments.get("operation", ""))
        if manifest.name == "scholar.search":
            params = {
                "query.bibliographic": arguments.get("query", ""),
                "rows": arguments.get("limit", 50),
            }
            response = await self._get(
                "https://api.crossref.org", "/works", ("api.crossref.org",), params
            )
            return _result(response, "crossref")
        if manifest.name == "scholar.get" and operation == "work":
            identifier = arguments.get("resource_id") or arguments.get("query")
            if not isinstance(identifier, str):
                raise ConnectorConfigurationError("scholar.get work requires resource_id")
            response = await self._get(
                "https://api.crossref.org",
                f"/works/{quote(identifier, safe='')}",
                ("api.crossref.org",),
                {},
            )
            return _result(response, "crossref", resource_ids=[identifier])
        if manifest.name == "citation.resolve":
            response = await self._get(
                "https://api.crossref.org",
                "/works",
                ("api.crossref.org",),
                {"query.bibliographic": arguments.get("query", ""), "rows": 5},
            )
            return _result(response, "crossref")
        if manifest.name == "scholar.references":
            identifier = arguments.get("resource_id") or arguments.get("query")
            if not isinstance(identifier, str):
                raise ConnectorConfigurationError("scholar.references requires resource_id")
            response = await self._get(
                "https://api.crossref.org",
                f"/works/{quote(identifier, safe='')}",
                ("api.crossref.org",),
                {},
            )
            message = response.get("message") if isinstance(response, dict) else None
            references = message.get("reference", []) if isinstance(message, dict) else []
            limit = int(arguments.get("limit", 50))
            bounded = references[:limit] if isinstance(references, list) else []
            return _result(
                {
                    "work": identifier,
                    "references": bounded,
                    "truncated": isinstance(references, list) and len(references) > limit,
                },
                "crossref",
                resource_ids=[identifier],
            )
        if manifest.name in {"sec.filings", "sec.facts"}:
            cik = self._cik(arguments)
            path = (
                f"/submissions/CIK{cik}.json"
                if manifest.name == "sec.filings"
                else f"/api/xbrl/companyfacts/CIK{cik}.json"
            )
            response = await self._sec_get(
                "https://data.sec.gov",
                path,
                ("data.sec.gov",),
                {},
                user_agent=self._sec_user_agent(),
            )
            return _result(response, "sec-edgar", resource_ids=[cik])
        if manifest.name == "economic.series":
            indicator = arguments.get("indicator")
            country = arguments.get("country", "all")
            if not isinstance(indicator, str) or not isinstance(country, str):
                raise ConnectorConfigurationError(
                    "economic.series requires indicator and string country"
                )
            response = await self._get(
                "https://api.worldbank.org",
                f"/v2/country/{quote(country, safe='')}/indicator/{quote(indicator, safe='')}",
                ("api.worldbank.org",),
                {"format": "json", "per_page": arguments.get("limit", 50)},
            )
            return _result(response, "world-bank", resource_ids=[indicator])
        if manifest.name == "public_data.search":
            query = arguments.get("query")
            if not isinstance(query, str):
                raise ConnectorConfigurationError("public_data.search requires query")
            response = await self._get(
                "https://catalog.data.gov",
                "/api/3/action/package_search",
                ("catalog.data.gov",),
                {"q": query, "rows": arguments.get("limit", 50)},
            )
            return _result(response, "data-gov")
        if manifest.name == "public_data.query" and operation == "economic_series":
            fields = _mapping(arguments.get("fields"), name="fields")
            indicator = fields.get("indicator")
            country = fields.get("country", "all")
            if not isinstance(indicator, str) or not isinstance(country, str):
                raise ConnectorConfigurationError(
                    "World Bank economic_series requires fields.indicator and string fields.country"
                )
            response = await self._get(
                "https://api.worldbank.org",
                f"/v2/country/{quote(country, safe='')}/indicator/{quote(indicator, safe='')}",
                ("api.worldbank.org",),
                {"format": "json", "per_page": arguments.get("limit", 50)},
            )
            return _result(response, "world-bank")
        raise ConnectorConfigurationError(
            f"{manifest.name}:{operation} requires a configured provider connection"
        )

    async def _get(
        self,
        base_url: str,
        path: str,
        hosts: tuple[str, ...],
        params: dict[str, Any],
        *,
        user_agent: str = "Punty/1.0 (research client)",
    ) -> Any:
        response = await self.client.request(
            "GET",
            base_url=base_url,
            path=path,
            policy=EgressPolicy(allowed_hosts=hosts),
            headers={"User-Agent": user_agent},
            params=params,
        )
        status = response["status_code"]
        if not isinstance(status, int) or status < 200 or status >= 300:
            raise RuntimeError(f"public provider returned HTTP {status}")
        return response["body"]

    async def _sec_get(
        self,
        base_url: str,
        path: str,
        hosts: tuple[str, ...],
        params: dict[str, Any],
        *,
        user_agent: str,
    ) -> Any:
        # SEC's published fair-access ceiling is 10 requests/second per user.
        # Serialize this process below that ceiling so concurrent runs cannot burst.
        async with self._sec_lock:
            wait = 0.11 - (time.monotonic() - self._sec_last_request_at)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                return await self._get(
                    base_url,
                    path,
                    hosts,
                    params,
                    user_agent=user_agent,
                )
            finally:
                self._sec_last_request_at = time.monotonic()

    @staticmethod
    def _cik(arguments: Mapping[str, Any]) -> str:
        value = arguments.get("cik") or arguments.get("resource_id") or arguments.get("query")
        if not isinstance(value, str) or not value.isdigit() or len(value) > 10:
            raise ConnectorConfigurationError("SEC tools require a numeric CIK up to 10 digits")
        return value.zfill(10)

    @staticmethod
    def _sec_user_agent() -> str:
        value = os.getenv("PUNTY_SEC_USER_AGENT", "").strip()
        if len(value) < 8 or len(value) > 500 or "@" not in value:
            raise ConnectorConfigurationError(
                "PUNTY_SEC_USER_AGENT must identify the operator and include a contact email"
            )
        return value


@dataclass(slots=True)
class PublicLocationAdapter:
    """Open-Meteo personal/evaluation weather plus configured location providers."""

    client: SafeHttpClient

    async def validate(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        if context.connection is not None:
            return await ConfiguredRestAdapter(self.client).validate(
                manifest=manifest, arguments=arguments, context=context
            )
        operation = str(arguments.get("operation", ""))
        if manifest.name == "weather.get":
            if operation == "alerts":
                raise ConnectorConfigurationError(
                    "weather alerts require a configured weather.gov connection"
                )
            coordinates = isinstance(arguments.get("latitude"), (int, float)) and isinstance(
                arguments.get("longitude"), (int, float)
            )
            if not coordinates and not isinstance(arguments.get("location"), str):
                raise ConnectorConfigurationError("location or coordinates are required")
            providers = ["open-meteo"] if coordinates else ["open-meteo-geocoding", "open-meteo"]
        else:
            raise ConnectorConfigurationError(
                f"{manifest.name} requires an operator-configured mapping connection"
            )
        return {
            "providers": providers,
            "operation": operation,
            "method": "GET",
            "fixed_hosts": True,
            "network": "public read-only",
        }

    async def __call__(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        if context.connection is not None:
            return await ConfiguredRestAdapter(self.client)(
                manifest=manifest, arguments=arguments, context=context
            )
        if manifest.name == "weather.get":
            latitude, longitude = await self._coordinates(arguments)
            operation = arguments.get("operation")
            if operation == "alerts":
                raise ConnectorConfigurationError(
                    "weather alerts require a configured weather.gov connection"
                )
            days = int(arguments.get("days", 7))
            response = await self._get(
                "https://api.open-meteo.com",
                "/v1/forecast",
                ("api.open-meteo.com",),
                {
                    "latitude": latitude,
                    "longitude": longitude,
                    "forecast_days": days,
                    "timezone": "auto",
                    "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
                },
            )
            return _result(response, "open-meteo")
        raise ConnectorConfigurationError(
            f"{manifest.name} requires an operator-configured mapping connection"
        )

    async def _coordinates(self, arguments: Mapping[str, Any]) -> tuple[float, float]:
        latitude = arguments.get("latitude")
        longitude = arguments.get("longitude")
        if isinstance(latitude, (int, float)) and isinstance(longitude, (int, float)):
            return float(latitude), float(longitude)
        location = arguments.get("location")
        if not isinstance(location, str) or not location:
            raise ConnectorConfigurationError("location or coordinates are required")
        return await self._weather_geocode(location)

    async def _weather_geocode(self, location: str) -> tuple[float, float]:
        response = await self._get(
            "https://geocoding-api.open-meteo.com",
            "/v1/search",
            ("geocoding-api.open-meteo.com",),
            {"name": location, "count": 1, "format": "json"},
        )
        results = response.get("results") if isinstance(response, dict) else None
        if not isinstance(results, list) or not results:
            raise ConnectorConfigurationError(f"could not resolve location {location!r}")
        first = results[0]
        if not isinstance(first, dict):
            raise ConnectorConfigurationError("geocoder returned an invalid response")
        return float(first["latitude"]), float(first["longitude"])

    async def _get(
        self,
        base_url: str,
        path: str,
        hosts: tuple[str, ...],
        params: dict[str, Any],
    ) -> Any:
        response = await self.client.request(
            "GET",
            base_url=base_url,
            path=path,
            policy=EgressPolicy(allowed_hosts=hosts),
            headers={"User-Agent": "Punty/1.0 (operator research client)"},
            params=params,
        )
        status = response["status_code"]
        if not isinstance(status, int) or status < 200 or status >= 300:
            raise RuntimeError(f"public location provider returned HTTP {status}")
        return response["body"]


@dataclass(slots=True)
class PostgresToolAdapter:
    """Bounded parameterized PostgreSQL inspection, query and mutation tools."""

    client: SafeHttpClient = field(default_factory=SafeHttpClient)
    max_rows: int = 500
    statement_timeout_ms: int = 30_000
    max_sql_bytes: int = 100_000
    max_parameter_bytes: int = 2 * 1024 * 1024
    max_server_row_bytes: int = 64 * 1024
    max_result_bytes: int = 2 * 1024 * 1024

    async def validate(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        """Validate SQL class and bounds without decrypting the DSN or connecting."""

        connection = context.connection
        if connection is None:
            raise ConnectorConfigurationError("database tools require a scoped connection")
        if connection.public.provider not in {"postgres", "postgresql"}:
            raise ConnectorConfigurationError("PostgreSQL adapter received another provider")
        _confirm_destructive(manifest, arguments)
        secret_name = connection.public.config.get("dsn_secret", "DATABASE_URL")
        if not isinstance(secret_name, str) or secret_name not in connection.secret_names():
            raise ConnectorConfigurationError("a configured PostgreSQL DSN secret is required")
        operation = str(arguments.get("operation", ""))
        fields = _mapping(arguments.get("fields"), name="fields")
        statement_type: str | None = None
        parameter_count = 0
        if manifest.name == "database.inspect":
            if operation not in {"schemas", "tables", "columns", "indexes", "explain"}:
                raise ConnectorConfigurationError(f"unsupported database inspection {operation!r}")
            if operation == "columns" and not isinstance(fields.get("table"), str):
                raise ConnectorConfigurationError("columns requires fields.table")
            if operation == "explain":
                sql = fields.get("sql")
                parameters = fields.get("parameters", [])
                if not isinstance(sql, str) or not isinstance(parameters, list):
                    raise ConnectorConfigurationError("explain requires fields.sql and parameters")
                self._validate_parameters(sql, parameters)
                self._validate_statement("database.query", sql)
                statement_type = _SQL_COMMENT.sub(" ", sql).strip().split(None, 1)[0].upper()
                parameter_count = len(parameters)
        else:
            sql = fields.get("sql")
            parameters = fields.get("parameters", [])
            if not isinstance(sql, str) or not isinstance(parameters, list):
                raise ConnectorConfigurationError(
                    "database operation requires fields.sql and array fields.parameters"
                )
            self._validate_parameters(sql, parameters)
            self._validate_statement(manifest.name, sql)
            statement_type = _SQL_COMMENT.sub(" ", sql).strip().split(None, 1)[0].upper()
            parameter_count = len(parameters)
            if manifest.name != "database.query":
                maximum = int(fields.get("max_affected_rows", 100))
                if maximum < 1 or maximum > 10_000:
                    raise ConnectorConfigurationError(
                        "fields.max_affected_rows must be between 1 and 10,000"
                    )
        return {
            "provider": "postgresql",
            "connection_id": connection.public.id,
            "operation": operation,
            "statement_type": statement_type,
            "parameter_count": parameter_count,
            "row_limit": self.max_rows,
            "statement_timeout_ms": self.statement_timeout_ms,
            "preview_only": bool(arguments.get("preview_only")),
        }

    async def health(self, connection: ResolvedConnection) -> dict[str, Any]:
        """Prove authentication and query readiness without exposing server secrets."""

        if connection.public.provider not in {"postgres", "postgresql"}:
            raise ConnectorConfigurationError("PostgreSQL adapter received another provider")
        secret_name = connection.public.config.get("dsn_secret", "DATABASE_URL")
        if not isinstance(secret_name, str):
            raise ConnectorConfigurationError("dsn_secret must name an encrypted connection secret")
        handle = await self._connect(connection, secret_name)
        try:
            row = await handle.fetchrow(
                "SELECT current_database() AS database, current_user AS role, "
                "current_setting('server_version') AS server_version"
            )
            return dict(row) if row is not None else {"ready": True}
        finally:
            await handle.close()

    async def __call__(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> dict[str, Any]:
        connection = context.connection
        if connection is None:
            raise ConnectorConfigurationError("database tools require a scoped connection")
        if connection.public.provider not in {"postgres", "postgresql"}:
            raise ConnectorConfigurationError(
                "this adapter currently supports PostgreSQL; use local data.query for workspace files"
            )
        _confirm_destructive(manifest, arguments)
        secret_name = connection.public.config.get("dsn_secret", "DATABASE_URL")
        if not isinstance(secret_name, str):
            raise ConnectorConfigurationError("dsn_secret must name an encrypted connection secret")
        operation = arguments.get("operation")
        fields = _mapping(arguments.get("fields"), name="fields")
        connection_handle = await self._connect(connection, secret_name)
        try:
            await connection_handle.execute(
                "SELECT set_config('statement_timeout', $1, false)",
                str(self.statement_timeout_ms),
            )
            if manifest.name == "database.inspect":
                result = await self._inspect(connection_handle, str(operation), fields)
            else:
                sql = fields.get("sql")
                parameters = fields.get("parameters", [])
                if not isinstance(sql, str) or not isinstance(parameters, list):
                    raise ConnectorConfigurationError(
                        "database operation requires fields.sql and array fields.parameters"
                    )
                self._validate_parameters(sql, parameters)
                self._validate_statement(manifest.name, sql)
                async with connection_handle.transaction(
                    readonly=manifest.name == "database.query"
                ):
                    if manifest.name == "database.query":
                        result = await self._bounded_query(connection_handle, sql, parameters)
                    else:
                        if bool(arguments.get("preview_only")):
                            preview_rows = await connection_handle.fetch(
                                f"EXPLAIN (FORMAT TEXT) {sql}", *parameters
                            )
                            result = {
                                "preview": self._bounded_fixed_rows(
                                    preview_rows, label="database preview"
                                ),
                                "executed": False,
                            }
                        else:
                            maximum = int(fields.get("max_affected_rows", 100))
                            if maximum < 1 or maximum > 10_000:
                                raise ConnectorConfigurationError(
                                    "fields.max_affected_rows must be between 1 and 10,000"
                                )
                            status = await connection_handle.execute(sql, *parameters)
                            match = re.search(r"(\d+)$", status)
                            affected = int(match.group(1)) if match else None
                            if affected is None:
                                raise RuntimeError(
                                    "database provider did not report an affected-row count"
                                )
                            if affected > maximum:
                                raise RuntimeError(
                                    f"operation affected {affected} rows, above the {maximum}-row limit"
                                )
                            result = {"status": status, "affected_rows": affected}
            return _result(result, "postgresql")
        finally:
            await connection_handle.close()

    async def _connect(
        self, connection: ResolvedConnection, secret_name: str
    ) -> asyncpg.Connection[asyncpg.Record]:
        dsn = connection.secret(secret_name)
        host, port = await self._validated_target(connection, dsn)
        # Passing the already validated literal address prevents asyncpg from doing a
        # second DNS lookup between policy validation and credential transmission.
        return await asyncpg.connect(dsn, host=host, port=port, timeout=10)

    async def _validated_target(self, connection: ResolvedConnection, dsn: str) -> tuple[str, int]:
        parts = urlsplit(dsn)
        if parts.scheme not in {"postgres", "postgresql"} or not parts.hostname:
            raise ConnectorConfigurationError(
                "PostgreSQL DSN must use postgres[ql]:// with an explicit TCP host"
            )
        try:
            address = str(ipaddress.ip_address(parts.hostname.strip("[]")))
        except ValueError as error:
            raise ConnectorConfigurationError(
                "PostgreSQL connector DSNs must use a literal IP so the peer can be pinned"
            ) from error
        query = parse_qs(parts.query, keep_blank_values=True)
        if "host" in query or "hostaddr" in query or "port" in query:
            raise ConnectorConfigurationError(
                "PostgreSQL DSN host and port must appear only in the authority"
            )
        try:
            port = parts.port or 5432
        except ValueError as error:
            raise ConnectorConfigurationError("PostgreSQL DSN port is invalid") from error
        sslmode = str(query.get("sslmode", [""])[-1]).lower()
        if not ipaddress.ip_address(address).is_loopback and sslmode not in {
            "require",
            "verify-ca",
            "verify-full",
        }:
            raise ConnectorConfigurationError(
                "Non-loopback PostgreSQL connections require sslmode=require or stronger"
            )
        authority = f"[{address}]" if ":" in address else address
        policy = EgressPolicy(
            allowed_hosts=tuple(connection.public.allowed_hosts),
            allow_private_network=connection.public.allow_private_network,
            allowed_schemes=("tcp",),
            allowed_ports=tuple(connection.public.allowed_ports),
            max_response_bytes=self.max_result_bytes,
        )
        _, addresses = await self.client.validate_url_with_addresses(
            f"tcp://{authority}:{port}", policy
        )
        if addresses != frozenset({address}):
            raise ConnectorConfigurationError("PostgreSQL peer did not match its pinned address")
        return address, port

    async def _bounded_query(
        self,
        connection: asyncpg.Connection[asyncpg.Record],
        sql: str,
        parameters: list[Any],
    ) -> list[dict[str, Any]]:
        normalized = sql.strip()
        if normalized.endswith(";"):
            normalized = normalized[:-1]
        wrapped = (
            "SELECT pg_column_size(__harness_row) AS __harness_size, "
            f"CASE WHEN pg_column_size(__harness_row) <= {self.max_server_row_bytes} "
            "THEN row_to_json(__harness_row)::text ELSE NULL END AS __harness_json "
            f"FROM ({normalized}) AS __harness_row LIMIT {self.max_rows + 1}"
        )
        cursor = connection.cursor(wrapped, *parameters, prefetch=10)
        result: list[dict[str, Any]] = []
        total = 2
        async for record in cursor:
            if len(result) >= self.max_rows:
                raise RuntimeError(f"query exceeded the {self.max_rows}-row result limit")
            row_size = record["__harness_size"]
            payload = record["__harness_json"]
            if not isinstance(row_size, int) or row_size > self.max_server_row_bytes:
                raise RuntimeError(
                    f"query row exceeded the {self.max_server_row_bytes}-byte storage limit"
                )
            if not isinstance(payload, str):
                raise RuntimeError("database returned an invalid bounded row")
            encoded_size = len(payload.encode("utf-8"))
            total += encoded_size + 1
            if total > self.max_result_bytes:
                raise RuntimeError(
                    f"query result exceeded the {self.max_result_bytes}-byte output limit"
                )
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise RuntimeError("database row did not serialize as an object")
            result.append(value)
        return result

    def _validate_parameters(self, sql: str, parameters: list[Any]) -> None:
        if len(sql.encode("utf-8")) > self.max_sql_bytes:
            raise ConnectorConfigurationError(f"SQL exceeds the {self.max_sql_bytes}-byte limit")
        if len(parameters) > 1_000:
            raise ConnectorConfigurationError("SQL parameter count exceeds 1,000")
        try:
            size = len(
                json.dumps(parameters, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
        except (TypeError, ValueError) as error:
            raise ConnectorConfigurationError("SQL parameters must be JSON values") from error
        if size > self.max_parameter_bytes:
            raise ConnectorConfigurationError(
                f"SQL parameters exceed the {self.max_parameter_bytes}-byte limit"
            )

    async def _inspect(
        self,
        connection: asyncpg.Connection[asyncpg.Record],
        operation: str,
        fields: Mapping[str, Any],
    ) -> Any:
        if operation == "schemas":
            rows = await connection.fetch(
                "SELECT schema_name FROM information_schema.schemata ORDER BY schema_name LIMIT $1",
                self.max_rows,
            )
        elif operation == "tables":
            schema = fields.get("schema", "public")
            rows = await connection.fetch(
                "SELECT table_schema, table_name, table_type "
                "FROM information_schema.tables WHERE table_schema=$1 "
                "ORDER BY table_name LIMIT $2",
                schema,
                self.max_rows,
            )
        elif operation == "columns":
            schema = fields.get("schema", "public")
            table = fields.get("table")
            if not isinstance(table, str):
                raise ConnectorConfigurationError("columns requires fields.table")
            rows = await connection.fetch(
                "SELECT column_name, data_type, is_nullable, "
                "LEFT(column_default, 10000) AS column_default "
                "FROM information_schema.columns "
                "WHERE table_schema=$1 AND table_name=$2 ORDER BY ordinal_position LIMIT $3",
                schema,
                table,
                self.max_rows,
            )
        elif operation == "indexes":
            schema = fields.get("schema", "public")
            rows = await connection.fetch(
                "SELECT schemaname, tablename, indexname, LEFT(indexdef, 10000) AS indexdef "
                "FROM pg_indexes WHERE schemaname=$1 ORDER BY tablename,indexname LIMIT $2",
                schema,
                self.max_rows,
            )
        elif operation == "explain":
            sql = fields.get("sql")
            parameters = fields.get("parameters", [])
            if not isinstance(sql, str) or not isinstance(parameters, list):
                raise ConnectorConfigurationError("explain requires fields.sql and parameters")
            self._validate_statement("database.query", sql)
            self._validate_parameters(sql, parameters)
            rows = await connection.fetch(f"EXPLAIN (FORMAT TEXT) {sql}", *parameters)
        else:
            raise ConnectorConfigurationError(f"unsupported database inspection {operation!r}")
        return self._bounded_fixed_rows(rows, label="database inspection")

    def _bounded_fixed_rows(
        self, rows: Sequence[Mapping[str, Any]], *, label: str
    ) -> list[dict[str, Any]]:
        if len(rows) > self.max_rows:
            raise RuntimeError(f"{label} exceeded the {self.max_rows}-row limit")
        result = [dict(row) for row in rows]
        encoded = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
        if len(encoded) > self.max_result_bytes:
            raise RuntimeError(f"{label} exceeded the {self.max_result_bytes}-byte output limit")
        return result

    @staticmethod
    def _validate_statement(tool_name: str, sql: str) -> None:
        normalized = _SQL_COMMENT.sub(" ", sql).strip()
        if not normalized or "\x00" in normalized:
            raise ConnectorConfigurationError("SQL statement is empty or invalid")
        without_trailing = normalized[:-1] if normalized.endswith(";") else normalized
        if ";" in without_trailing:
            raise ConnectorConfigurationError("only one SQL statement is allowed")
        first = without_trailing.split(None, 1)[0].upper()
        allowed = {
            "database.query": {"SELECT", "WITH", "VALUES"},
            "database.mutate": {"INSERT", "UPDATE"},
            "database.delete": {"DELETE"},
        }[tool_name]
        if first not in allowed:
            raise ConnectorConfigurationError(
                f"{tool_name} does not allow SQL statement type {first!r}"
            )
        forbidden = re.search(
            r"\b(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|COPY|CALL|DO|VACUUM|ANALYZE)\b",
            without_trailing,
            re.IGNORECASE,
        )
        if forbidden:
            raise ConnectorConfigurationError(f"SQL keyword {forbidden.group(1)!r} is forbidden")
        if tool_name != "database.query" and re.search(
            r"\bRETURNING\b", without_trailing, re.IGNORECASE
        ):
            raise ConnectorConfigurationError("database mutations may not use RETURNING")


def external_handlers() -> dict[str, object]:
    """Construct the adapter map registered by :class:`ToolPlatformService`."""

    client = SafeHttpClient()
    configured = ConfiguredRestAdapter(client)
    return {
        "public.research": PublicResearchAdapter(client),
        "public.location": PublicLocationAdapter(client),
        "development.database": PostgresToolAdapter(),
        "public.browser": configured,
        "productivity.files": configured,
        "productivity.knowledge": configured,
        "productivity.mail": configured,
        "productivity.calendar": configured,
        "productivity.contacts": configured,
        "productivity.communications": configured,
        "productivity.notes": configured,
        "productivity.tasks": configured,
        "productivity.projects": configured,
        "productivity.crm": configured,
        "productivity.forms": configured,
        "productivity.meetings": configured,
        "development.repo": configured,
        "development.api": configured,
        "business.crm": configured,
        "business.accounting": configured,
        "business.commerce": configured,
        "business.invoices": configured,
        "business.publishing": configured,
        "business.social": configured,
        "business.esign": configured,
        "external.media": configured,
        "operations.observe": configured,
        "operations.deploy": configured,
        "operations.automation": configured,
        "public.travel": configured,
    }


__all__ = [
    "ConfiguredRestAdapter",
    "ConnectorConfigurationError",
    "PostgresToolAdapter",
    "PublicLocationAdapter",
    "PublicResearchAdapter",
    "external_handlers",
]
