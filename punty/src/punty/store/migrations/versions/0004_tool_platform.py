"""Persistent packages, encrypted connections, MCP servers, and resumable calls.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    statements = [
        """CREATE TABLE tool_packages (
          id text PRIMARY KEY, name text NOT NULL, version text NOT NULL,
          description text NOT NULL DEFAULT '', source text NOT NULL, version_pin text,
          enabled boolean NOT NULL DEFAULT true, status text NOT NULL DEFAULT 'installed',
          health_status text NOT NULL DEFAULT 'unknown', health_message text,
          created_at text NOT NULL, updated_at text NOT NULL,
          CONSTRAINT uq_tool_packages_name_version UNIQUE(name, version))""",
        """CREATE TABLE tool_manifests (
          name text PRIMARY KEY, package_id text NOT NULL REFERENCES tool_packages(id) ON DELETE CASCADE,
          version text NOT NULL, manifest_json jsonb NOT NULL, enabled boolean NOT NULL DEFAULT true,
          created_at text NOT NULL, updated_at text NOT NULL)""",
        "CREATE INDEX idx_tool_manifests_package ON tool_manifests(package_id, name)",
        """CREATE TABLE tool_connections (
          id text PRIMARY KEY, workspace_id text REFERENCES workspaces(id) ON DELETE CASCADE,
          name text NOT NULL, provider text NOT NULL, transport text NOT NULL, base_url text,
          allowed_hosts_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          allowed_ports_json jsonb NOT NULL DEFAULT '[443]'::jsonb,
          allow_private_network boolean NOT NULL DEFAULT false,
          authorities_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          scopes_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          secret_names_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          config_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          enabled boolean NOT NULL DEFAULT true, status text NOT NULL DEFAULT 'configured',
          health_status text NOT NULL DEFAULT 'unknown', health_message text,
          version integer NOT NULL DEFAULT 1, created_at text NOT NULL, updated_at text NOT NULL)""",
        "CREATE INDEX idx_tool_connections_workspace ON tool_connections(workspace_id, created_at)",
        """CREATE TABLE tool_secrets (
          connection_id text NOT NULL REFERENCES tool_connections(id) ON DELETE CASCADE,
          name text NOT NULL, ciphertext text NOT NULL, key_version integer NOT NULL DEFAULT 1,
          created_at text NOT NULL, updated_at text NOT NULL,
          PRIMARY KEY(connection_id, name))""",
        """CREATE TABLE mcp_servers (
          id text PRIMARY KEY, name text NOT NULL UNIQUE, transport text NOT NULL,
          command_json jsonb NOT NULL DEFAULT '[]'::jsonb, url text, version_pin text NOT NULL,
          connection_id text REFERENCES tool_connections(id) ON DELETE SET NULL,
          enabled boolean NOT NULL DEFAULT true,
          allowed_tools_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          tool_authorities_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          discovered_tools_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          health_status text NOT NULL DEFAULT 'unknown', health_message text,
          version integer NOT NULL DEFAULT 1, created_at text NOT NULL, updated_at text NOT NULL)""",
        """CREATE TABLE tool_invocations (
          id text PRIMARY KEY, tool_call_id text NOT NULL UNIQUE,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          agent_instance_id text NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
          tool_name text NOT NULL, state text NOT NULL,
          approval_id text REFERENCES approvals(id) ON DELETE SET NULL,
          request_json jsonb NOT NULL, envelope_json jsonb NOT NULL, result_json jsonb,
          error text, created_at text NOT NULL, updated_at text NOT NULL, completed_at text,
          continuation_dispatched_at text)""",
        "CREATE INDEX idx_tool_invocations_run ON tool_invocations(run_id, created_at DESC)",
        "CREATE INDEX idx_tool_invocations_approval ON tool_invocations(approval_id)",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for table in (
        "tool_invocations",
        "mcp_servers",
        "tool_secrets",
        "tool_connections",
        "tool_manifests",
        "tool_packages",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
