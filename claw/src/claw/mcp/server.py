"""MCP server — exposes Claw agents as MCP tools for Claude Code, Cursor, etc."""


import httpx
from fastmcp import FastMCP

mcp = FastMCP(
    "claw",
    description="Claw AI Agent Platform — delegate tasks to specialized agents",
)

# Configure Claw API connection
CLAW_URL = "http://localhost:8100"
CLAW_API_KEY = ""  # Set via CLAW_API_KEY env var


@mcp.tool
async def chat_with_agent(
    message: str,
    agent_id: str = "ada",
) -> str:
    """Send a message to a Claw agent and get a response.

    Use this tool when you need to delegate a task to a specialized AI agent
    running on the Claw platform. Available agents include 'ada'
    (general-purpose assistant) and 'zur' (system administration expert). The
    agent will use its full tool suite (shell, files, browser, delegation) to
    complete the task and return a comprehensive response.
    """
    async with httpx.AsyncClient(timeout=120) as client:
        headers = {}
        if CLAW_API_KEY:
            headers["X-API-Key"] = CLAW_API_KEY

        resp = await client.post(
            f"{CLAW_URL}/chat/chat/sync",
            json={
                "message": message,
                "agent_id": agent_id,
                "source": "mcp",
            },
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("response", data.get("content", str(data)))


@mcp.tool
async def list_claw_agents() -> str:
    """List all available agents on the Claw platform with their capabilities.

    Use this tool to discover which specialized agents are available before
    delegating tasks with chat_with_agent.
    """
    async with httpx.AsyncClient(timeout=10) as client:
        headers = {}
        if CLAW_API_KEY:
            headers["X-API-Key"] = CLAW_API_KEY

        resp = await client.get(
            f"{CLAW_URL}/agents", headers=headers
        )
        resp.raise_for_status()
        agents = resp.json()

        lines = ["Available Claw agents:", ""]
        for agent in agents:
            name = agent.get("name", agent.get("id", "unknown"))
            agent_id = agent.get("id", "unknown")
            model = agent.get("model", "unknown")
            lines.append(
                f"- **{name}** (id: {agent_id}, model: {model})"
            )

        return "\n".join(lines)


def main():
    """Entry point for running Claw as an MCP server."""
    import os

    global CLAW_URL, CLAW_API_KEY
    CLAW_URL = os.environ.get("CLAW_URL", CLAW_URL)
    CLAW_API_KEY = os.environ.get("CLAW_API_KEY", CLAW_API_KEY)
    mcp.run()


if __name__ == "__main__":
    main()
