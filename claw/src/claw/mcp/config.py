"""Load MCP server configurations from .mcp.json or settings."""

import json
import logging
from pathlib import Path

from claw.mcp.client import MCPServerConfig

logger = logging.getLogger(__name__)


def load_mcp_configs(
    config_path: Path | None = None,
) -> list[MCPServerConfig]:
    """Load MCP server configs from .mcp.json file."""
    if config_path is None:
        config_path = Path(".mcp.json")

    if not config_path.exists():
        return []

    try:
        data = json.loads(config_path.read_text())
        servers = data.get("mcpServers", data.get("servers", {}))

        configs = []
        for name, spec in servers.items():
            configs.append(
                MCPServerConfig(
                    name=name,
                    command=spec["command"],
                    args=spec.get("args", []),
                    env=spec.get("env"),
                )
            )

        logger.info(
            "Loaded %d MCP server configs from %s",
            len(configs),
            config_path,
        )
        return configs
    except Exception:
        logger.exception(
            "Failed to load MCP configs from %s", config_path
        )
        return []
