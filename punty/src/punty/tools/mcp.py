"""Official MCP client lifecycle with governed HTTP and stdio transports."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import SessionMessage
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from mcp.types import LATEST_PROTOCOL_VERSION, JSONRPCMessage

from punty.tools.connectors import ResolvedConnection
from punty.tools.models import McpServerView
from punty.tools.network import EgressPolicy, PinnedEgressTransport, SafeHttpClient

MCP_PROTOCOL_VERSION = LATEST_PROTOCOL_VERSION
MAX_MCP_TOOL_COUNT = 500
MAX_MCP_DESCRIPTOR_BYTES = 256 * 1024
MAX_MCP_DISCOVERY_BYTES = 4 * 1024 * 1024
MAX_MCP_CALL_RESULT_BYTES = 1024 * 1024
MAX_MCP_SCHEMA_DEPTH = 32
MAX_MCP_STDIO_MESSAGE_BYTES = 5 * 1024 * 1024


class McpProtocolError(RuntimeError):
    pass


@asynccontextmanager
async def _bounded_stdio_client(
    parameters: StdioServerParameters,
) -> AsyncIterator[tuple[Any, Any]]:
    """MCP SDK-compatible NDJSON transport with a pre-parse line bound.

    The official stdio transport grows its line buffer without a limit before
    Pydantic parsing. This adaptation retains official SessionMessage and
    ClientSession semantics while terminating a server before an oversized JSON
    document can be materialized.
    """

    read_sender, read_stream = anyio.create_memory_object_stream[Any](0)
    write_stream, write_receiver = anyio.create_memory_object_stream[Any](0)
    process = await anyio.open_process(
        [parameters.command, *parameters.args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=parameters.cwd,
        env=parameters.env,
    )

    async def stdout_reader() -> None:
        assert process.stdout is not None
        buffer = bytearray()
        async with read_sender:
            async for chunk in process.stdout:
                buffer.extend(chunk)
                if len(buffer) > MAX_MCP_STDIO_MESSAGE_BYTES and b"\n" not in buffer:
                    process.terminate()
                    raise McpProtocolError("MCP stdio message exceeded its byte limit")
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    line = bytes(buffer[:newline]).rstrip(b"\r")
                    del buffer[: newline + 1]
                    if len(line) > MAX_MCP_STDIO_MESSAGE_BYTES:
                        process.terminate()
                        raise McpProtocolError("MCP stdio message exceeded its byte limit")
                    if not line:
                        continue
                    try:
                        message = JSONRPCMessage.model_validate_json(line)
                    except Exception as error:  # malformed server frame becomes session error
                        await read_sender.send(error)
                    else:
                        await read_sender.send(SessionMessage(message))

    async def stdin_writer() -> None:
        assert process.stdin is not None
        async with write_receiver:
            async for session_message in write_receiver:
                payload = session_message.message.model_dump_json(
                    by_alias=True, exclude_none=True
                ).encode("utf-8")
                await process.stdin.send(payload + b"\n")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(stdout_reader)
        tasks.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            await write_stream.aclose()
            if process.stdin is not None:
                await process.stdin.aclose()
            with anyio.move_on_after(2):
                await process.wait()
            if process.returncode is None:
                process.terminate()
                with anyio.move_on_after(1):
                    await process.wait()
            if process.returncode is None:
                process.kill()
            tasks.cancel_scope.cancel()
            await read_stream.aclose()


class _BoundedResponseStream(httpx.AsyncByteStream):
    def __init__(self, inner: httpx.AsyncByteStream, maximum_bytes: int) -> None:
        self.inner = inner
        self.maximum_bytes = maximum_bytes

    async def __aiter__(self) -> AsyncIterator[bytes]:
        consumed = 0
        async for chunk in self.inner:
            consumed += len(chunk)
            if consumed > self.maximum_bytes:
                await self.inner.aclose()
                raise McpProtocolError("MCP HTTP response exceeded its byte limit")
            yield chunk

    async def aclose(self) -> None:
        await self.inner.aclose()


class _GuardedTransport(PinnedEgressTransport):
    """Validate every MCP request, including session GET/DELETE requests."""

    def __init__(self, guard: SafeHttpClient, policy: EgressPolicy) -> None:
        super().__init__(guard, policy)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        if not isinstance(response.stream, httpx.AsyncByteStream):
            await response.aclose()
            raise McpProtocolError("MCP HTTP transport returned a synchronous response stream")
        response.stream = _BoundedResponseStream(response.stream, self.policy.max_response_bytes)
        return response


@dataclass(slots=True)
class McpManager:
    http: SafeHttpClient
    timeout_seconds: float = 30.0

    async def discover(
        self, server: McpServerView, connection: ResolvedConnection | None
    ) -> list[dict[str, Any]]:
        try:
            async with self._session(server, connection) as session:
                initialized = await session.initialize()
                self._validate_initialize(server, initialized)
                result = await session.list_tools()
                if len(result.tools) > MAX_MCP_TOOL_COUNT:
                    raise McpProtocolError(
                        f"MCP discovery exceeded the {MAX_MCP_TOOL_COUNT}-tool limit"
                    )
                tools: list[dict[str, Any]] = []
                total = 0
                for tool in result.tools:
                    encoded = tool.model_dump_json(by_alias=True).encode("utf-8")
                    if len(encoded) > MAX_MCP_DESCRIPTOR_BYTES:
                        raise McpProtocolError("MCP tool descriptor exceeded its byte limit")
                    total += len(encoded)
                    if total > MAX_MCP_DISCOVERY_BYTES:
                        raise McpProtocolError("MCP discovery exceeded its aggregate byte limit")
                    descriptor = tool.model_dump(mode="json", by_alias=True)
                    self._validate_depth(descriptor)
                    tools.append(descriptor)
                return tools
        except BaseExceptionGroup as group:
            raise self._exception_group_leaf(group) from None

    async def call(
        self,
        server: McpServerView,
        connection: ResolvedConnection | None,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        if tool_name not in server.allowed_tools:
            raise McpProtocolError(f"MCP tool {tool_name!r} is outside the explicit allowlist")
        try:
            async with self._session(server, connection) as session:
                initialized = await session.initialize()
                self._validate_initialize(server, initialized)
                result = await session.call_tool(tool_name, arguments)
                encoded = result.model_dump_json(by_alias=True).encode("utf-8")
                if len(encoded) > MAX_MCP_CALL_RESULT_BYTES:
                    raise McpProtocolError("MCP call result exceeded its byte limit")
                return result.model_dump(mode="json", by_alias=True)
        except BaseExceptionGroup as group:
            raise self._exception_group_leaf(group) from None

    def _session(self, server: McpServerView, connection: ResolvedConnection | None) -> Any:
        if server.transport == "stdio":
            return self._stdio_session(server, connection)
        if server.transport == "http":
            return self._http_session(server, connection)
        raise McpProtocolError(f"unsupported MCP transport {server.transport!r}")

    @asynccontextmanager
    async def _stdio_session(
        self, server: McpServerView, connection: ResolvedConnection | None
    ) -> AsyncIterator[ClientSession]:
        executable = self._validate_stdio_command(server.command)
        with tempfile.TemporaryDirectory(prefix="harness-mcp-") as empty_cwd:
            parameters = StdioServerParameters(
                command=str(executable),
                args=server.command[1:],
                env=self._stdio_environment(connection),
                cwd=empty_cwd,
            )
            async with (
                _bounded_stdio_client(parameters) as (read_stream, write_stream),
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=self.timeout_seconds),
                ) as session,
            ):
                yield session

    @asynccontextmanager
    async def _http_session(
        self, server: McpServerView, connection: ResolvedConnection | None
    ) -> AsyncIterator[ClientSession]:
        if connection is None or not server.url:
            raise McpProtocolError("HTTP MCP server requires a resolved connection")
        policy = EgressPolicy(
            allowed_hosts=tuple(connection.public.allowed_hosts),
            allowed_ports=tuple(connection.public.allowed_ports),
            allow_private_network=connection.public.allow_private_network,
            allowed_schemes=("https", "http")
            if connection.public.allow_private_network
            else ("https",),
            max_response_bytes=int(connection.public.config.get("max_response_bytes", 10_000_000)),
        )
        await self.http.validate_url(server.url, policy)
        async with (
            httpx.AsyncClient(
                headers=connection.headers(),
                transport=_GuardedTransport(self.http, policy),
                follow_redirects=False,
                trust_env=False,
                timeout=self.timeout_seconds,
            ) as client,
            streamable_http_client(server.url, http_client=client) as streams,
        ):
            read_stream, write_stream, _ = streams
            async with ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=timedelta(seconds=self.timeout_seconds),
            ) as session:
                yield session

    @staticmethod
    def _validate_initialize(server: McpServerView, initialized: Any) -> None:
        protocol = str(initialized.protocolVersion)
        if protocol not in SUPPORTED_PROTOCOL_VERSIONS:
            raise McpProtocolError(
                f"MCP protocol {protocol!r} is not supported by the installed official client"
            )
        version = initialized.serverInfo.version
        if version != server.version_pin:
            raise McpProtocolError(
                f"MCP server version mismatch: pinned {server.version_pin!r}, got {version!r}"
            )

    @staticmethod
    def _stdio_environment(connection: ResolvedConnection | None) -> dict[str, str]:
        environment = {"PATH": os.environ.get("PATH", "")}
        if connection is not None:
            mapping = connection.public.config.get("secret_env", {})
            if isinstance(mapping, dict):
                for variable, secret_name in mapping.items():
                    if isinstance(variable, str) and isinstance(secret_name, str):
                        environment[variable] = connection.secret(secret_name)
        return environment

    @staticmethod
    def _validate_stdio_command(command: list[str]) -> Path:
        if not command:
            raise McpProtocolError("stdio MCP server command is empty")
        executable = Path(command[0])
        if not executable.is_absolute():
            raise McpProtocolError(
                "MCP stdio executable must be an absolute path approved by the operator"
            )
        resolved = executable.resolve()
        allowed = {
            Path(item).expanduser().resolve()
            for item in os.getenv("PUNTY_MCP_STDIO_EXECUTABLES", "").split(os.pathsep)
            if item.strip()
        }
        if resolved not in allowed:
            raise McpProtocolError(
                "MCP stdio executable is not in PUNTY_MCP_STDIO_EXECUTABLES; "
                "allowlisted executables are trusted host code"
            )
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise McpProtocolError("MCP stdio executable is not an executable file")
        return resolved

    @staticmethod
    def _validate_depth(value: Any, depth: int = 0) -> None:
        if depth > MAX_MCP_SCHEMA_DEPTH:
            raise McpProtocolError("MCP descriptor exceeded its nesting-depth limit")
        if isinstance(value, dict):
            for child in value.values():
                McpManager._validate_depth(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                McpManager._validate_depth(child, depth + 1)

    @staticmethod
    def _exception_group_leaf(group: BaseExceptionGroup[Any]) -> Exception:
        leaves: list[Exception] = []

        def collect(error: BaseException) -> None:
            if isinstance(error, BaseExceptionGroup):
                for child in error.exceptions:
                    collect(child)
            elif isinstance(error, Exception):
                leaves.append(error)

        collect(group)
        governed = next((error for error in leaves if isinstance(error, McpProtocolError)), None)
        if governed is not None:
            return governed
        if leaves:
            return leaves[0]
        return McpProtocolError("MCP transport failed during cancellation")


__all__ = ["MCP_PROTOCOL_VERSION", "McpManager", "McpProtocolError"]
