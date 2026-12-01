"""Add workspace knowledge-base attachments.

Revision ID: 0007
Revises: 0006
"""

from __future__ import annotations

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE knowledge_bases (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          name text NOT NULL,
          kind text NOT NULL,
          source text NOT NULL,
          status text NOT NULL,
          attached integer NOT NULL DEFAULT 1,
          permissions_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          retrieval_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          memory_write_mode text NOT NULL DEFAULT 'candidate',
          size_bytes bigint NOT NULL DEFAULT 0,
          created_at text NOT NULL,
          updated_at text NOT NULL,
          CONSTRAINT uq_knowledge_bases_workspace_name UNIQUE (workspace_id, name)
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_knowledge_bases_workspace "
        "ON knowledge_bases(workspace_id, attached, name)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE knowledge_bases")
