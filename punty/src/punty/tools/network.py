"""Allowlisted HTTP egress with SSRF defenses.

The model never supplies a complete URL. Connectors combine an operator-owned
base URL with a manifest-owned relative path, then this module validates scheme,
userinfo, port, host allowlist, DNS answers, redirects, and response size.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx


class UnsafeEgress(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class EgressPolicy:
    allowed_hosts: tuple[str, ...]
    allow_private_network: bool = False
    allowed_schemes: tuple[str, ...] = ("https",)
    allowed_ports: tuple[int, ...] = (443,)
    max_response_bytes: int = 10 * 1024 * 1024


class PinnedEgressTransport(httpx.AsyncBaseTransport):
    """Resolve once, then connect to that exact IP before sending any bytes.

    The request URL is rewritten only at the transport boundary. The original
    Host/:authority header and TLS SNI name are preserved, so certificate and
    virtual-host validation still target the operator-approved DNS hostname while
    DNS cannot be rebound between validation and connect.
    """

    def __init__(
        self,
        guard: SafeHttpClient,
        policy: EgressPolicy,
        *,
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.guard = guard
        self.policy = policy
        self.inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _, addresses = await self.guard.validate_url_with_addresses(str(request.url), self.policy)
        selected = min(
            addresses,
            key=lambda value: (
                ipaddress.ip_address(value).version,
                int(ipaddress.ip_address(value)),
            ),
        )
        original_host = request.url.raw_host.decode("ascii")
        # Ignore any caller-supplied Host header and bind authority to the validated
        # URL. Credentials and request bodies are sent only after this rewrite.
        headers = [(name, value) for name, value in request.headers.raw if name.lower() != b"host"]
        headers.append((b"Host", request.url.netloc))
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = original_host
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=selected),
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        response = await self.inner.handle_async_request(pinned)
        await self.guard.validate_response_peer(response, frozenset({selected}), self.policy)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise UnsafeEgress("connector responses may not redirect")
        response.extensions["harness_pinned_ip"] = selected
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


class SafeHttpClient:
    def __init__(self, *, timeout_seconds: float = 30.0) -> None:
        self.timeout_seconds = timeout_seconds

    async def validate_url(self, url: str, policy: EgressPolicy) -> str:
        validated, _ = await self.validate_url_with_addresses(url, policy)
        return validated

    async def validate_url_with_addresses(
        self, url: str, policy: EgressPolicy
    ) -> tuple[str, frozenset[str]]:
        if any(character in url for character in ("\r", "\n", "\x00")):
            raise UnsafeEgress("URL contains control characters")
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in policy.allowed_schemes:
            raise UnsafeEgress(f"URL scheme {scheme!r} is not allowed")
        if parts.username is not None or parts.password is not None:
            raise UnsafeEgress("URL userinfo is forbidden")
        if not parts.hostname:
            raise UnsafeEgress("URL must contain a hostname")
        try:
            host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError as error:
            raise UnsafeEgress("URL hostname is invalid") from error
        if not self._host_allowed(host, policy.allowed_hosts):
            raise UnsafeEgress(f"host {host!r} is outside the connection allowlist")
        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError as error:
            raise UnsafeEgress("URL port is invalid") from error
        if port not in policy.allowed_ports:
            raise UnsafeEgress(f"port {port} is outside the connection allowlist")
        addresses = await self._resolve(host, port)
        if not addresses:
            raise UnsafeEgress("hostname did not resolve")
        for address in addresses:
            if not policy.allow_private_network and not self._public_ip(address):
                raise UnsafeEgress(
                    f"host {host!r} resolves to a non-public address; private egress is disabled"
                )
        return url, frozenset(addresses)

    @staticmethod
    async def validate_response_peer(
        response: httpx.Response,
        expected_addresses: frozenset[str],
        policy: EgressPolicy,
    ) -> None:
        """Close DNS-rebinding TOCTOU by checking the connected socket peer."""

        stream = response.extensions.get("network_stream")
        peer = stream.get_extra_info("server_addr") if stream is not None else None
        if not isinstance(peer, tuple) or not peer:
            await response.aclose()
            raise UnsafeEgress("connector transport did not expose its connected peer address")
        try:
            address = str(ipaddress.ip_address(str(peer[0]).split("%", 1)[0]))
        except ValueError as error:
            await response.aclose()
            raise UnsafeEgress("connector transport returned an invalid peer address") from error
        if address not in expected_addresses:
            await response.aclose()
            raise UnsafeEgress("connected peer did not match the validated DNS answer")
        if not policy.allow_private_network and not SafeHttpClient._public_ip(address):
            await response.aclose()
            raise UnsafeEgress("connected peer is a non-public address")

    async def request(
        self,
        method: str,
        *,
        base_url: str,
        path: str,
        policy: EgressPolicy,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> dict[str, Any]:
        if urlsplit(path).scheme or path.startswith("//"):
            raise UnsafeEgress("connector path must be relative to its configured base URL")
        url = urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
        _, expected_addresses = await self.validate_url_with_addresses(url, policy)
        timeout = httpx.Timeout(self.timeout_seconds)
        async with (
            httpx.AsyncClient(
                timeout=timeout,
                transport=PinnedEgressTransport(self, policy),
                follow_redirects=False,
                trust_env=False,
            ) as client,
            client.stream(
                method.upper(), url, headers=headers, params=params, json=json_body
            ) as response,
        ):
            # PinnedEgressTransport already bound and verified the exact peer before
            # credentials/body left the process. Keep the pre-resolution above only
            # as an explicit validation step for clear errors and defense in depth.
            del expected_addresses
            payload = bytearray()
            async for chunk in response.aiter_bytes():
                payload.extend(chunk)
                if len(payload) > policy.max_response_bytes:
                    raise UnsafeEgress("connector response exceeded its size limit")
            content_type = response.headers.get("content-type", "")
            body: Any
            if "json" in content_type:
                try:
                    body = json.loads(payload)
                except ValueError:
                    body = payload.decode("utf-8", errors="replace")
            elif content_type.startswith("text/") or any(
                marker in content_type for marker in ("xml", "javascript", "yaml", "csv")
            ):
                body = payload.decode("utf-8", errors="replace")
            else:
                body = {
                    "encoding": "base64",
                    "data": base64.b64encode(payload).decode("ascii"),
                }
            return {
                "status_code": response.status_code,
                "content_type": content_type.split(";", 1)[0],
                "body": body,
            }

    @staticmethod
    async def _resolve(host: str, port: int) -> set[str]:
        try:
            literal = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            loop = asyncio.get_running_loop()
            try:
                rows = await loop.getaddrinfo(
                    host,
                    port,
                    family=socket.AF_UNSPEC,
                    type=socket.SOCK_STREAM,
                )
            except OSError as error:
                raise UnsafeEgress(f"hostname resolution failed: {error}") from error
            return {str(row[4][0]) for row in rows}
        return {str(literal)}

    @staticmethod
    def _host_allowed(host: str, patterns: tuple[str, ...]) -> bool:
        for raw in patterns:
            pattern = raw.encode("idna").decode("ascii").lower().rstrip(".")
            if pattern.startswith("*."):
                suffix = pattern[1:]
                if host.endswith(suffix) and host != suffix[1:]:
                    return True
            elif host == pattern:
                return True
        return False

    @staticmethod
    def _public_ip(value: str) -> bool:
        address = ipaddress.ip_address(value)
        # is_global rejects private, loopback, link-local, reserved, unspecified,
        # multicast, and documentation ranges for current CPython definitions.
        return address.is_global


__all__ = ["EgressPolicy", "PinnedEgressTransport", "SafeHttpClient", "UnsafeEgress"]
