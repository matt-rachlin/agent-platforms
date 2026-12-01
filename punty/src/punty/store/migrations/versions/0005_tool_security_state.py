"""Durable release-tool enable overrides and approval recovery state.

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE tool_enable_overrides (
        name text PRIMARY KEY, enabled boolean NOT NULL, updated_at text NOT NULL)"""
    )
    op.execute("ALTER TABLE tool_invocations ADD COLUMN lease_expires_at text")
    op.execute("ALTER TABLE tool_invocations ADD COLUMN attempt_count integer NOT NULL DEFAULT 0")
    op.execute(
        "ALTER TABLE tool_invocations ADD COLUMN continuation_state text NOT NULL DEFAULT 'none'"
    )
    op.execute("ALTER TABLE tool_invocations ADD COLUMN continuation_lease_owner text")
    op.execute("ALTER TABLE tool_invocations ADD COLUMN continuation_lease_expires_at text")


def downgrade() -> None:
    op.execute("ALTER TABLE tool_invocations DROP COLUMN IF EXISTS continuation_lease_expires_at")
    op.execute("ALTER TABLE tool_invocations DROP COLUMN IF EXISTS continuation_lease_owner")
    op.execute("ALTER TABLE tool_invocations DROP COLUMN IF EXISTS continuation_state")
    op.execute("ALTER TABLE tool_invocations DROP COLUMN IF EXISTS attempt_count")
    op.execute("ALTER TABLE tool_invocations DROP COLUMN IF EXISTS lease_expires_at")
    op.execute("DROP TABLE IF EXISTS tool_enable_overrides CASCADE")
