"""A trivial in-repo stdio MCP server — the test fixture for the MCP host.

Launched as a subprocess by :class:`loom.mcp_host.McpHost` in the tests. Exposes
two deterministic tools so the host's connect / tools-list / tools-call round
trip can be asserted fully offline (no network, no external server).

Run standalone:  ``python tests/mcp_fixture_server.py``
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("fixture")


@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two integers and return the sum."""
    return a + b


@mcp.tool()
def echo(text: str) -> str:
    """Echo the given text back, prefixed."""
    return f"echo: {text}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
