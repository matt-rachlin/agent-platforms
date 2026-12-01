"""MCP client — connects to external MCP servers and wraps their tools."""

import asyncio
import json
import logging
import os
from dataclasses import dataclass

from claw.tools.base import Tool, ToolResult

logger = logging.getLogger(__name__)


@dataclass
class MCPServerConfig:
    name: str
    command: str
    args: list[str]
    env: dict[str, str] | None = None


class MCPStdioClient:
    """Communicates with an MCP server via JSON-RPC over stdio."""

    def __init__(self, config: MCPServerConfig):
        self.config = config
        self._process: asyncio.subprocess.Process | None = None
        self._request_id = 0
        self._tools: list[dict] = []

    async def connect(self):
        """Start the MCP server subprocess and initialize."""
        env = dict(os.environ)
        if self.config.env:
            env.update(self.config.env)

        self._process = await asyncio.create_subprocess_exec(
            self.config.command,
            *self.config.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        # Send initialize request
        await self._send_request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "claw", "version": "0.1.0"},
            },
        )

        # Send initialized notification
        await self._send_notification("notifications/initialized", {})

        # Discover tools
        tools_result = await self._send_request("tools/list", {})
        self._tools = tools_result.get("tools", [])
        logger.info(
            "Connected to MCP server %s: %d tools",
            self.config.name,
            len(self._tools),
        )

    async def call_tool(self, name: str, arguments: dict) -> dict:
        """Call a tool on the MCP server."""
        result = await self._send_request(
            "tools/call",
            {"name": name, "arguments": arguments},
        )
        return result

    async def disconnect(self):
        """Stop the MCP server subprocess."""
        if self._process:
            self._process.terminate()
            await self._process.wait()
            self._process = None

    async def _send_request(self, method: str, params: dict) -> dict:
        """Send a JSON-RPC request and wait for response."""
        self._request_id += 1
        request = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params,
        }

        line = json.dumps(request) + "\n"
        self._process.stdin.write(line.encode())
        await self._process.stdin.drain()

        # Read response line
        response_line = await asyncio.wait_for(
            self._process.stdout.readline(),
            timeout=30,
        )
        response = json.loads(response_line.decode())

        if "error" in response:
            raise RuntimeError(f"MCP error: {response['error']}")

        return response.get("result", {})

    async def _send_notification(self, method: str, params: dict):
        """Send a JSON-RPC notification (no response expected)."""
        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        line = json.dumps(notification) + "\n"
        self._process.stdin.write(line.encode())
        await self._process.stdin.drain()

    @property
    def tools(self) -> list[dict]:
        return self._tools


class MCPToolWrapper(Tool):
    """Wraps a single MCP server tool as a Claw Tool."""

    def __init__(self, client: MCPStdioClient, tool_def: dict, server_name: str):
        self._client = client
        self._tool_def = tool_def
        self._server_name = server_name

    @property
    def name(self) -> str:
        return f"mcp_{self._server_name}_{self._tool_def['name']}"

    @property
    def description(self) -> str:
        base = self._tool_def.get("description", "")
        return (
            f"{base} "
            f"Use this tool when you need the {self._tool_def['name']} capability "
            f"from the {self._server_name} MCP server. This is an external tool "
            f"accessed via the Model Context Protocol."
        )

    @property
    def parameters_schema(self) -> dict:
        return self._tool_def.get(
            "inputSchema", {"type": "object", "properties": {}}
        )

    async def execute(self, params: dict) -> ToolResult:
        try:
            result = await self._client.call_tool(
                self._tool_def["name"], params
            )
            # MCP returns content array
            content_parts = result.get("content", [])
            text_parts = [
                p.get("text", str(p))
                for p in content_parts
                if isinstance(p, dict)
            ]
            output = "\n".join(text_parts) if text_parts else str(result)
            is_error = result.get("isError", False)
            return ToolResult(
                success=not is_error,
                output=output,
                error=output if is_error else None,
            )
        except Exception as e:
            return ToolResult(
                success=False, output="", error=f"MCP call failed: {e}"
            )


class MCPClientManager:
    """Manages connections to multiple MCP servers."""

    def __init__(self):
        self._clients: dict[str, MCPStdioClient] = {}

    async def connect(self, config: MCPServerConfig) -> list[MCPToolWrapper]:
        """Connect to an MCP server and return wrapped tools."""
        client = MCPStdioClient(config)
        await client.connect()
        self._clients[config.name] = client

        return [
            MCPToolWrapper(client, tool_def, config.name)
            for tool_def in client.tools
        ]

    async def disconnect_all(self):
        """Disconnect from all MCP servers."""
        for client in self._clients.values():
            await client.disconnect()
        self._clients.clear()

    def get_client(self, name: str) -> MCPStdioClient | None:
        return self._clients.get(name)
