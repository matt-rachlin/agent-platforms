"""MCP host: version negotiation, config load, no-op path, and a live round-trip
against the in-repo stdio fixture server (connect / list namespacing / call).

The fixture-server tests launch ``tests/mcp_fixture_server.py`` as a real stdio
subprocess (the ``mcp`` package is a project dep) — fully offline, no network.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from loom.mcp_host import (
    McpHost,
    McpServerConfig,
    ProtocolMode,
    load_mcp_config,
    namespaced_name,
    negotiate_mode,
    split_namespaced,
)

FIXTURE = Path(__file__).resolve().parent / "mcp_fixture_server.py"


def _fixture_config(name: str = "fix", **kw: object) -> McpServerConfig:
    return McpServerConfig(name=name, command=sys.executable, args=(str(FIXTURE),), **kw)  # type: ignore[arg-type]


# --- pure: version negotiation --------------------------------------------- #


def test_negotiate_prefers_stateless_for_modern_server() -> None:
    assert negotiate_mode("2026-07-28") is ProtocolMode.STATELESS
    assert negotiate_mode("2026-09-01") is ProtocolMode.STATELESS


def test_negotiate_falls_back_to_stateful_for_installed_base() -> None:
    assert negotiate_mode("2025-11-25") is ProtocolMode.STATEFUL
    assert negotiate_mode("2025-06-18") is ProtocolMode.STATEFUL


def test_negotiate_can_force_stateful() -> None:
    assert negotiate_mode("2026-07-28", prefer=ProtocolMode.STATEFUL) is ProtocolMode.STATEFUL


# --- namespacing ----------------------------------------------------------- #


def test_namespacing_round_trips() -> None:
    assert namespaced_name("fix", "echo") == "mcp__fix__echo"
    assert split_namespaced("mcp__fix__echo") == ("fix", "echo")


def test_split_handles_tool_with_underscores() -> None:
    assert split_namespaced("mcp__srv__do__thing") == ("srv", "do__thing")


# --- config load ----------------------------------------------------------- #


def test_load_config_parses_servers(tmp_path: Path) -> None:
    cfg = tmp_path / ".mcp.json"
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "fix": {"command": "python", "args": ["s.py"], "ttlMs": 5000},
                    "off": {"command": "python", "enabled": False},
                }
            }
        )
    )
    configs = load_mcp_config(cfg)
    by_name = {c.name: c for c in configs}
    assert by_name["fix"].ttl_ms == 5000
    assert by_name["off"].enabled is False


def test_load_config_missing_is_empty() -> None:
    assert load_mcp_config(Path("/nonexistent/.mcp.json")) == []


def test_load_config_from_env(tmp_path: Path) -> None:
    cfg = tmp_path / ".mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"x": {"command": "y"}}}))
    configs = load_mcp_config(env={"LOOM_MCP_CONFIG": str(cfg)})
    assert [c.name for c in configs] == ["x"]


# --- no servers = clean no-op ---------------------------------------------- #


def test_no_servers_is_clean_noop() -> None:
    host = McpHost([])
    assert host.enabled is False
    assert host.aggregated_tools() == []
    assert host.is_mcp_tool("mcp__x__y") is False
    host.close()  # no loop thread was ever started — must not raise


def test_disabled_servers_filtered_out() -> None:
    host = McpHost([_fixture_config(enabled=False)])
    assert host.enabled is False
    host.close()


# --- live round-trip against the fixture stdio server ---------------------- #


@pytest.fixture
def host() -> Iterator[McpHost]:
    h = McpHost([_fixture_config()])
    yield h
    h.close()


def test_aggregated_tools_are_namespaced(host: McpHost) -> None:
    schemas = host.aggregated_tools()
    names = {s["function"]["name"] for s in schemas}
    assert "mcp__fix__add" in names
    assert "mcp__fix__echo" in names
    # inputSchema is carried through so the model can call it correctly.
    add = next(s for s in schemas if s["function"]["name"] == "mcp__fix__add")
    assert "a" in add["function"]["parameters"]["properties"]


def test_is_mcp_tool_recognizes_aggregated(host: McpHost) -> None:
    host.aggregated_tools()
    assert host.is_mcp_tool("mcp__fix__echo")
    assert host.is_mcp_tool("shell_exec") is False


def test_call_tool_round_trip(host: McpHost) -> None:
    host.aggregated_tools()
    assert host.call_tool("mcp__fix__add", {"a": 2, "b": 3}) == "5"
    assert host.call_tool("mcp__fix__echo", {"text": "hi"}) == "echo: hi"


def test_call_unknown_tool_returns_error_string(host: McpHost) -> None:
    host.aggregated_tools()
    out = host.call_tool("mcp__fix__nope", {})
    assert out.startswith("[mcp tool")


def test_negotiated_mode_against_installed_library(host: McpHost) -> None:
    # The installed `mcp` client advertises 2025-11-25 over stdio, so the host
    # negotiates the stateful fallback (documented deviation — see module docs).
    host.aggregated_tools()
    assert host.modes["fix"] is ProtocolMode.STATEFUL


# --- runtime server registry (Slice 5) -------------------------------------- #


def test_register_server_plugs_into_a_live_host() -> None:
    host = McpHost([])
    assert host.enabled is False
    host.register_server(_fixture_config())
    try:
        assert host.enabled is True
        names = {s["function"]["name"] for s in host.aggregated_tools()}
        assert "mcp__fix__add" in names
        assert host.tool_names() == sorted(names)
        assert host.call_tool("mcp__fix__add", {"a": 1, "b": 2}) == "3"

        host.unregister_server("fix")
        assert host.enabled is False
        assert host.aggregated_tools() == []
        assert host.tool_names() == []
        assert host.is_mcp_tool("mcp__fix__add") is False
    finally:
        host.close()


def test_register_disabled_config_removes_the_name() -> None:
    host = McpHost([_fixture_config()])
    host.register_server(_fixture_config(enabled=False))
    assert host.enabled is False
    assert [c.name for c in host.servers()] == []
    host.close()


def test_unregister_unknown_server_is_safe() -> None:
    host = McpHost([])
    assert host.unregister_server("ghost") is False
    host.close()
