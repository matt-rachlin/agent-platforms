"""Repair tool-invocation recovery columns on early 0005 databases.

Revision ID: 0006
Revises: 0005

During development, revision 0005 was applied on some local databases before its
lease/continuation columns were added.  Those databases are already stamped 0005,
so changing 0005 cannot repair them.  This idempotent forward migration brings both
the early and final 0005 layouts to the same schema without touching invocation data.
"""

from __future__ import annotations

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE tool_invocations ADD COLUMN IF NOT EXISTS lease_expires_at text")
    op.execute(
        "ALTER TABLE tool_invocations ADD COLUMN IF NOT EXISTS "
        "attempt_count integer NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE tool_invocations ADD COLUMN IF NOT EXISTS "
        "continuation_state text NOT NULL DEFAULT 'none'"
    )
    op.execute(
        "ALTER TABLE tool_invocations ADD COLUMN IF NOT EXISTS continuation_lease_owner text"
    )
    op.execute(
        "ALTER TABLE tool_invocations ADD COLUMN IF NOT EXISTS continuation_lease_expires_at text"
    )


def downgrade() -> None:
    # Canonical 0005 already declares these columns.  Downgrading the repair stamp
    # must therefore preserve them so the database actually matches revision 0005.
    pass
