"""Loom MCP host — client/aggregator over MCP servers (context-package §7).

The host connects to configured MCP servers (stdio transport first), lists their
tools, and presents them to the worker as **ordinary tools** namespaced
``mcp__<server>__<tool>``. A ``tools/call`` routes back to the owning server.
Because they are just tools to the loop, MCP tools flow through the *same* hooks
— a ``PreToolUse`` matcher ``mcp__.*`` gates an MCP tool exactly like a builtin.

Version skew (context-package §7): the host pins the **stateless 2026-07-28 RC**
shape (a ``_meta`` object on every request, no per-request handshake) and keeps
the **2025-11-25** stateful handshake as the fallback for the installed base
(:data:`SUPPORTED_PROTOCOLS`). The mode is negotiated from the
``protocolVersion`` the server advertises at connect — :func:`negotiate_mode`
picks stateless when the server advertises a well-formed version ≥ the RC,
stateful otherwise, and a *malformed* advertisement fails safe to the stateful
fallback (:func:`parse_protocol_version`), so a controller can always attach
across a skew. :func:`shim_protocol_version` returns the pinned version string
itself. In stateless mode a ``_meta`` payload rides every ``tools/call``.

Pluggability (Slice 5): servers are registrable at runtime —
:meth:`McpHost.register_server` / :meth:`McpHost.unregister_server` add or drop
a server (and its namespaced tools) on a live host without a rebuild, and
:meth:`McpHost.tool_names` lists the aggregated tool registry.

.. note::
   The ``mcp`` client library in the installed base (2025-11-25 era) performs an
   ``initialize`` handshake over stdio regardless, so the host always initializes
   the transport and then negotiates the *request* shape from the advertised
   version. See the module tests for both branches.

Tool-list results are cached per server honoring ``ttlMs``; servers are
aggregated **lazily** (connected on first use) and enabled per server. With **no
servers configured this is a clean no-op** — the base worker needs no live MCP
server.

The worker loop is synchronous; the ``mcp`` client is async. :class:`McpHost`
owns a background asyncio loop thread and a per-server manager coroutine, and
presents a blocking facade (:meth:`aggregated_tools`, :meth:`call_tool`).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.types import CallToolResult, ListToolsResult

#: Protocol version strings (date-shaped → lexicographic compare is chronological).
#: PROTO_STATELESS is the pinned current RC; PROTO_STATEFUL the kept fallback for
#: the installed base — the two ends of the version-skew shim.
PROTO_STATELESS = "2026-07-28"
PROTO_STATEFUL = "2025-11-25"

#: The protocol versions the host can drive, newest first.
SUPPORTED_PROTOCOLS: tuple[str, str] = (PROTO_STATELESS, PROTO_STATEFUL)

#: A well-formed MCP protocol version is date-shaped (``YYYY-MM-DD``).
_PROTOCOL_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

TOOL_NAMESPACE_SEP = "__"
TOOL_PREFIX = "mcp__"

DEFAULT_TTL_MS = 30_000
DEFAULT_CALL_TIMEOUT_S = 30.0
DEFAULT_CONNECT_TIMEOUT_S = 20.0


class ProtocolMode(StrEnum):
    """Which request shape the host drives a server with (context-package §7)."""

    STATELESS = "stateless-2026-07-28"
    STATEFUL = "stateful-2025-11-25"


def parse_protocol_version(value: str) -> str | None:
    """Normalize an advertised ``protocolVersion``; ``None`` when malformed.

    Only the date shape (``YYYY-MM-DD``) compares chronologically under the
    lexicographic ordering the shim relies on — anything else (empty, ``v2``,
    an RC suffix) is rejected so a garbage string can never accidentally sort
    *above* the pinned RC and select the modern shape.
    """
    v = value.strip()
    return v if _PROTOCOL_VERSION_RE.match(v) else None


def negotiate_mode(
    server_protocol_version: str, *, prefer: ProtocolMode = ProtocolMode.STATELESS
) -> ProtocolMode:
    """Pick the request shape from the server's advertised ``protocolVersion``.

    Modern-preferred: a server advertising ≥ :data:`PROTO_STATELESS` gets the
    stateless ``_meta``-on-requests shape; anything older falls back to the
    stateful 2025-11-25 handshake. A malformed/unparseable version also falls
    back to stateful — the fail-safe end of the skew shim, so a controller can
    still attach. ``prefer`` lets a caller force stateful even against a modern
    server (belt-and-suspenders for a misbehaving RC).
    """
    if prefer is ProtocolMode.STATEFUL:
        return ProtocolMode.STATEFUL
    parsed = parse_protocol_version(server_protocol_version)
    if parsed is not None and parsed >= PROTO_STATELESS:
        return ProtocolMode.STATELESS
    return ProtocolMode.STATEFUL


def shim_protocol_version(
    server_protocol_version: str, *, prefer: ProtocolMode = ProtocolMode.STATELESS
) -> str:
    """The protocol version string the host pins for a server across a skew.

    The version half of :func:`negotiate_mode`: a server at/above the RC gets
    the pinned :data:`PROTO_STATELESS` RC string; an older or malformed
    advertisement gets the kept :data:`PROTO_STATEFUL` fallback. The result is
    always one of :data:`SUPPORTED_PROTOCOLS`, so an attaching controller and
    the host always agree on a version the host actually speaks.
    """
    mode = negotiate_mode(server_protocol_version, prefer=prefer)
    return PROTO_STATELESS if mode is ProtocolMode.STATELESS else PROTO_STATEFUL


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class McpServerConfig:
    """One MCP server the host may aggregate (stdio transport).

    ``enabled=False`` keeps it out of aggregation (per-server enable). ``ttl_ms``
    caps how long a ``tools/list`` result is cached before a refresh.
    """

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] | None = None
    cwd: str | None = None
    enabled: bool = True
    ttl_ms: int = DEFAULT_TTL_MS


def load_mcp_config(
    path: str | Path | None = None, *, env: dict[str, str] | None = None
) -> list[McpServerConfig]:
    """Load server configs from a ``.mcp.json`` (or ``$LOOM_MCP_CONFIG``).

    Shape (matching ``.mcp.json.example``)::

        {"mcpServers": {"<name>": {"command": ..., "args": [...],
                                   "env": {...}, "cwd": ...,
                                   "enabled": true, "ttlMs": 30000}}}

    Returns ``[]`` when no config path resolves or the file is absent — the
    no-servers-configured no-op path. Malformed entries are skipped.
    """
    environ = env if env is not None else dict(os.environ)
    resolved = Path(path) if path is not None else None
    if resolved is None:
        env_path = environ.get("LOOM_MCP_CONFIG")
        if env_path:
            resolved = Path(env_path)
    if resolved is None or not resolved.is_file():
        return []
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return []
    configs: list[McpServerConfig] = []
    for name, spec in servers.items():
        if not isinstance(spec, dict) or not spec.get("command"):
            continue
        configs.append(
            McpServerConfig(
                name=str(name),
                command=str(spec["command"]),
                args=tuple(str(a) for a in spec.get("args", [])),
                env={str(k): str(v) for k, v in (spec.get("env") or {}).items()} or None,
                cwd=str(spec["cwd"]) if spec.get("cwd") else None,
                enabled=bool(spec.get("enabled", True)),
                ttl_ms=int(spec.get("ttlMs", DEFAULT_TTL_MS)),
            )
        )
    return configs


# --------------------------------------------------------------------------- #
# Background asyncio loop thread
# --------------------------------------------------------------------------- #


class _LoopThread:
    """A daemon thread running an asyncio event loop for the async MCP client."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="loom-mcp-loop", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def schedule(self, coro: Any) -> concurrent.futures.Future[Any]:
        """Schedule ``coro`` on the loop; return its completion future."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def call_soon(self, fn: Any, *args: Any) -> None:
        self.loop.call_soon_threadsafe(fn, *args)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)


# --------------------------------------------------------------------------- #
# Per-server connection — a single long-lived manager coroutine owns the session
# --------------------------------------------------------------------------- #
#
# The whole session lifecycle (stdio_client + ClientSession context managers)
# must open and close inside ONE task, because anyio cancel scopes are
# task-bound. So each server gets one manager coroutine that owns an
# AsyncExitStack and serves list/call requests off an asyncio.Queue until closed.


@dataclass
class _ServerConn:
    config: McpServerConfig
    loop: _LoopThread
    prefer: ProtocolMode = ProtocolMode.STATELESS

    protocol_version: str = ""
    mode: ProtocolMode = ProtocolMode.STATEFUL
    _queue: asyncio.Queue[Any] | None = None
    _started: concurrent.futures.Future[None] = field(default_factory=concurrent.futures.Future)
    _closed: bool = False
    # ttl cache of the last tools/list result
    _cached_tools: list[Any] | None = None
    _cache_expiry: float = 0.0

    def connect(self, timeout: float = DEFAULT_CONNECT_TIMEOUT_S) -> None:
        """Start the manager coroutine and block until it has initialized."""
        self.loop.schedule(self._manage())
        self._started.result(timeout=timeout)

    async def _manage(self) -> None:
        from contextlib import AsyncExitStack

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self._queue = asyncio.Queue()
        params = StdioServerParameters(
            command=self.config.command,
            args=list(self.config.args),
            env=self.config.env,
            cwd=self.config.cwd,
        )
        try:
            async with AsyncExitStack() as stack:
                read, write = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read, write))
                init = await session.initialize()
                self.protocol_version = str(init.protocolVersion)
                self.mode = negotiate_mode(self.protocol_version, prefer=self.prefer)
                self._started.set_result(None)
                await self._serve(session)
        except Exception as exc:  # connect/init failed → surface to connect()
            if not self._started.done():
                self._started.set_exception(exc)

    async def _serve(self, session: Any) -> None:
        assert self._queue is not None
        while True:
            op, payload, fut = await self._queue.get()
            if op == "close":
                fut.set_result(None)
                return
            try:
                if op == "list":
                    fut.set_result(await session.list_tools())
                elif op == "call":
                    name, arguments = payload
                    meta = {"loom.protocol": PROTO_STATELESS} if self._is_stateless() else None
                    fut.set_result(await session.call_tool(name, arguments, meta=meta))
                else:  # pragma: no cover - internal invariant
                    fut.set_exception(RuntimeError(f"unknown op {op!r}"))
            except Exception as exc:  # a tool/list error is returned, never fatal
                fut.set_exception(exc)

    def _is_stateless(self) -> bool:
        return self.mode is ProtocolMode.STATELESS

    def _submit(self, op: str, payload: Any, timeout: float) -> Any:
        if self._queue is None:  # pragma: no cover - guarded by connect()
            raise RuntimeError(f"server {self.config.name!r} not connected")
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self.loop.call_soon(self._queue.put_nowait, (op, payload, fut))
        return fut.result(timeout=timeout)

    def list_tools(self, timeout: float = DEFAULT_CALL_TIMEOUT_S) -> list[Any]:
        """Return this server's tools, honoring the ``ttlMs`` cache."""
        now = time.monotonic()
        if self._cached_tools is not None and now < self._cache_expiry:
            return self._cached_tools
        result: ListToolsResult = self._submit("list", None, timeout)
        self._cached_tools = list(result.tools)
        self._cache_expiry = now + self.config.ttl_ms / 1000.0
        return self._cached_tools

    def call_tool(
        self, tool: str, arguments: dict[str, Any], timeout: float = DEFAULT_CALL_TIMEOUT_S
    ) -> CallToolResult:
        result: CallToolResult = self._submit("call", (tool, arguments), timeout)
        return result

    def close(self, timeout: float = 5.0) -> None:
        if self._closed or self._queue is None:
            return
        self._closed = True
        with contextlib.suppress(Exception):  # best-effort teardown
            self._submit("close", None, timeout)


# --------------------------------------------------------------------------- #
# The host
# --------------------------------------------------------------------------- #


@dataclass
class _NamespacedTool:
    server: str
    tool: str
    schema: dict[str, Any]


class McpHost:
    """Aggregates configured MCP servers as namespaced tools for the worker.

    Construct from :class:`McpServerConfig` list (or :func:`load_mcp_config`).
    :meth:`aggregated_tools` returns OpenAI tool schemas (namespaced
    ``mcp__<server>__<tool>``) for every enabled server; :meth:`call_tool` routes
    a namespaced call back to its owning server and returns the text result.
    With **no enabled servers this is a no-op**: :meth:`aggregated_tools` is
    ``[]`` and :meth:`is_mcp_tool` is always ``False`` (no loop thread is even
    started).
    """

    def __init__(
        self,
        configs: list[McpServerConfig] | None = None,
        *,
        prefer: ProtocolMode = ProtocolMode.STATELESS,
    ) -> None:
        self._configs = [c for c in (configs or []) if c.enabled]
        self._prefer = prefer
        self._loop: _LoopThread | None = None
        self._conns: dict[str, _ServerConn] = {}
        self._tool_map: dict[str, _NamespacedTool] = {}

    # --- lifecycle --------------------------------------------------------- #

    @property
    def enabled(self) -> bool:
        """Whether any server is configured + enabled (else a pure no-op)."""
        return bool(self._configs)

    # --- server registry (Slice 5) ------------------------------------------ #

    def servers(self) -> list[McpServerConfig]:
        """The currently registered (enabled) server configs, in order."""
        return list(self._configs)

    def register_server(self, config: McpServerConfig) -> None:
        """Add or replace a server at runtime — no host rebuild, no runtime edit.

        Replacing an existing name closes its live connection first (the next
        use reconnects with the new config). Registering a ``enabled=False``
        config is equivalent to :meth:`unregister_server` for that name — the
        same filter the constructor applies.
        """
        self.unregister_server(config.name)
        if config.enabled:
            self._configs.append(config)

    def unregister_server(self, name: str) -> bool:
        """Remove server ``name``: close its connection, drop its tools.

        Returns whether a registered config was actually removed. Safe to call
        for an unknown name (a live-connection/tool-map sweep still runs).
        """
        conn = self._conns.pop(name, None)
        if conn is not None:
            conn.close()
        self._tool_map = {k: v for k, v in self._tool_map.items() if v.server != name}
        had = any(c.name == name for c in self._configs)
        if had:
            self._configs = [c for c in self._configs if c.name != name]
        return had

    def tool_names(self) -> list[str]:
        """Sorted namespaced names of every aggregated tool (post-aggregation)."""
        return sorted(self._tool_map)

    # --- lifecycle (cont.) --------------------------------------------------- #

    def _ensure_loop(self) -> _LoopThread:
        if self._loop is None:
            self._loop = _LoopThread()
        return self._loop

    def _ensure_connected(self, config: McpServerConfig) -> _ServerConn:
        """Lazily connect ``config`` (one manager coroutine), caching the conn."""
        conn = self._conns.get(config.name)
        if conn is not None:
            return conn
        conn = _ServerConn(config=config, loop=self._ensure_loop(), prefer=self._prefer)
        conn.connect()
        self._conns[config.name] = conn
        return conn

    def close(self) -> None:
        """Close all server connections and stop the loop thread."""
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()
        self._tool_map.clear()
        if self._loop is not None:
            self._loop.stop()
            self._loop = None

    def __enter__(self) -> McpHost:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- aggregation ------------------------------------------------------- #

    def aggregated_tools(self) -> list[dict[str, Any]]:
        """OpenAI tool schemas for every enabled server (namespaced).

        Lazily connects each server, lists its tools (ttl-cached), and rebuilds
        the ``namespaced-name → (server, tool)`` routing map. A server that fails
        to connect/list is skipped (its tools simply don't appear) — one bad
        server never takes down the aggregate.
        """
        self._tool_map = {}
        schemas: list[dict[str, Any]] = []
        for config in self._configs:
            try:
                conn = self._ensure_connected(config)
                tools = conn.list_tools()
            except Exception:  # noqa: S112 - fail-soft: skip an unreachable server, aggregate lives
                continue
            for tool in tools:
                namespaced = namespaced_name(config.name, tool.name)
                schema = {
                    "type": "function",
                    "function": {
                        "name": namespaced,
                        "description": tool.description or "",
                        "parameters": tool.inputSchema or {"type": "object", "properties": {}},
                    },
                }
                self._tool_map[namespaced] = _NamespacedTool(config.name, tool.name, schema)
                schemas.append(schema)
        return schemas

    def is_mcp_tool(self, name: str) -> bool:
        """Whether ``name`` is an aggregated MCP tool (namespaced + known)."""
        if name in self._tool_map:
            return True
        # Tolerate a call before aggregated_tools(): a well-formed namespaced
        # name whose server is configured is ours.
        if not name.startswith(TOOL_PREFIX):
            return False
        server, _ = split_namespaced(name)
        return any(c.name == server for c in self._configs)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Route a namespaced ``tools/call`` to its server; return text output.

        Errors (unknown tool, unreachable server, server-side ``isError``) come
        back as a ``[...]`` string fed to the model — the loop stays alive, just
        as :func:`loom.worker.dispatch_tool` does for builtins.
        """
        entry = self._tool_map.get(name)
        if entry is None:
            if not name.startswith(TOOL_PREFIX):
                return f"[not an mcp tool: {name}]"
            server_name, tool_name = split_namespaced(name)
        else:
            server_name, tool_name = entry.server, entry.tool
        config = next((c for c in self._configs if c.name == server_name), None)
        if config is None:
            return f"[unknown mcp server '{server_name}' for tool '{name}']"
        try:
            conn = self._ensure_connected(config)
            result = conn.call_tool(tool_name, arguments)
        except Exception as exc:
            return f"[mcp tool '{name}' error: {exc}]"
        return _result_text(result)

    @property
    def modes(self) -> dict[str, ProtocolMode]:
        """The negotiated protocol mode per connected server (introspection/tests)."""
        return {name: conn.mode for name, conn in self._conns.items()}


# --------------------------------------------------------------------------- #
# Namespacing helpers
# --------------------------------------------------------------------------- #


def namespaced_name(server: str, tool: str) -> str:
    """``mcp__<server>__<tool>`` (context-package §7)."""
    return f"{TOOL_PREFIX}{server}{TOOL_NAMESPACE_SEP}{tool}"


def split_namespaced(name: str) -> tuple[str, str]:
    """Split ``mcp__<server>__<tool>`` → ``(server, tool)``.

    The tool name may itself contain ``__``; the server segment is the single
    token between the ``mcp__`` prefix and the first following ``__``.
    """
    rest = name[len(TOOL_PREFIX) :] if name.startswith(TOOL_PREFIX) else name
    server, sep, tool = rest.partition(TOOL_NAMESPACE_SEP)
    return (server, tool if sep else "")


def _result_text(result: CallToolResult) -> str:
    """Flatten a ``CallToolResult`` to text (the observation the loop records)."""
    parts: list[str] = []
    for block in result.content:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(str(text))
        else:  # non-text content (image/resource) → a compact marker
            parts.append(f"[{getattr(block, 'type', 'content')}]")
    out = "\n".join(parts).strip()
    if getattr(result, "isError", False):
        return f"[mcp tool error] {out}"
    return out
