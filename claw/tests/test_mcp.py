"""Tests for MCP client config loading and tool wrapper logic."""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from claw.mcp.client import MCPServerConfig, MCPStdioClient, MCPToolWrapper
from claw.mcp.config import load_mcp_configs


class TestMCPServerConfigLoad:
    """Test loading MCP server configs from .mcp.json files."""

    def test_loads_mcpservers_key(self, tmp_path):
        config_file = tmp_path / ".mcp.json"
        config_file.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "filesystem": {
                            "command": "npx",
                            "args": [
                                "-y",
                                "@modelcontextprotocol/server-filesystem",
                                "/tmp",
                            ],
                        },
                        "github": {
                            "command": "gh-mcp",
                            "args": ["serve"],
                            "env": {"GITHUB_TOKEN": "tok_123"},
                        },
                    }
                }
            )
        )

        configs = load_mcp_configs(config_file)

        assert len(configs) == 2
        fs = next(c for c in configs if c.name == "filesystem")
        assert fs.command == "npx"
        assert fs.args == [
            "-y",
            "@modelcontextprotocol/server-filesystem",
            "/tmp",
        ]
        assert fs.env is None

        gh = next(c for c in configs if c.name == "github")
        assert gh.command == "gh-mcp"
        assert gh.env == {"GITHUB_TOKEN": "tok_123"}

    def test_loads_servers_key_fallback(self, tmp_path):
        config_file = tmp_path / ".mcp.json"
        config_file.write_text(
            json.dumps(
                {
                    "servers": {
                        "test": {
                            "command": "test-server",
                            "args": ["--port", "3000"],
                        }
                    }
                }
            )
        )

        configs = load_mcp_configs(config_file)
        assert len(configs) == 1
        assert configs[0].name == "test"
        assert configs[0].command == "test-server"
        assert configs[0].args == ["--port", "3000"]

    def test_returns_empty_for_missing_file(self, tmp_path):
        configs = load_mcp_configs(tmp_path / "nonexistent.json")
        assert configs == []

    def test_returns_empty_for_invalid_json(self, tmp_path):
        config_file = tmp_path / ".mcp.json"
        config_file.write_text("not valid json {{{")

        configs = load_mcp_configs(config_file)
        assert configs == []

    def test_returns_empty_for_empty_servers(self, tmp_path):
        config_file = tmp_path / ".mcp.json"
        config_file.write_text(json.dumps({"mcpServers": {}}))

        configs = load_mcp_configs(config_file)
        assert configs == []


class TestMCPToolWrapperProperties:
    """Test MCPToolWrapper name, description, and schema properties."""

    def _make_wrapper(
        self,
        tool_def: dict,
        server_name: str = "testserver",
    ) -> MCPToolWrapper:
        mock_client = MagicMock(spec=MCPStdioClient)
        return MCPToolWrapper(mock_client, tool_def, server_name)

    def test_name_includes_server_prefix(self):
        wrapper = self._make_wrapper(
            {"name": "read_file", "description": "Read a file"},
            server_name="filesystem",
        )
        assert wrapper.name == "mcp_filesystem_read_file"

    def test_description_includes_base_and_context(self):
        wrapper = self._make_wrapper(
            {"name": "search", "description": "Search the web"},
            server_name="brave",
        )
        desc = wrapper.description
        assert "Search the web" in desc
        assert "brave" in desc
        assert "Model Context Protocol" in desc

    def test_description_handles_missing_base(self):
        wrapper = self._make_wrapper(
            {"name": "do_thing"},
            server_name="srv",
        )
        desc = wrapper.description
        assert "do_thing" in desc
        assert "srv" in desc

    def test_parameters_schema_from_input_schema(self):
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "recursive": {"type": "boolean"},
            },
            "required": ["path"],
        }
        wrapper = self._make_wrapper(
            {"name": "list", "inputSchema": schema},
        )
        assert wrapper.parameters_schema == schema

    def test_parameters_schema_default_when_missing(self):
        wrapper = self._make_wrapper({"name": "no_params"})
        assert wrapper.parameters_schema == {
            "type": "object",
            "properties": {},
        }

    def test_to_spec_returns_valid_toolspec(self):
        wrapper = self._make_wrapper(
            {
                "name": "query",
                "description": "Run a query",
                "inputSchema": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                },
            },
            server_name="db",
        )
        spec = wrapper.to_spec()
        assert spec.type == "function"
        assert spec.function.name == "mcp_db_query"
        assert "Run a query" in spec.function.description


class TestMCPToolWrapperNamePrefix:
    """Verify tool names get the correct mcp_server_ prefix pattern."""

    def test_various_server_names(self):
        mock_client = MagicMock(spec=MCPStdioClient)

        cases = [
            ("fs", "read", "mcp_fs_read"),
            ("github", "create_issue", "mcp_github_create_issue"),
            ("brave_search", "web_search", "mcp_brave_search_web_search"),
            ("a", "b", "mcp_a_b"),
        ]
        for server_name, tool_name, expected in cases:
            wrapper = MCPToolWrapper(
                mock_client,
                {"name": tool_name},
                server_name,
            )
            assert wrapper.name == expected, (
                f"Expected {expected}, got {wrapper.name}"
            )
