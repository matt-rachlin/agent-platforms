"""Add the durable approval continuation dispatch inbox.

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE approvals ADD COLUMN continuation_dispatch_state text NOT NULL DEFAULT 'none'"
    )
    op.execute("ALTER TABLE approvals ADD COLUMN continuation_lease_owner text")
    op.execute("ALTER TABLE approvals ADD COLUMN continuation_lease_expires_at text")
    op.execute(
        "ALTER TABLE approvals ADD COLUMN continuation_attempt_count integer NOT NULL DEFAULT 0"
    )
    op.execute("ALTER TABLE approvals ADD COLUMN continuation_dispatched_at text")
    op.execute("ALTER TABLE approvals ADD COLUMN continuation_last_error text")
    op.execute(
        "CREATE INDEX idx_approvals_continuation_dispatch ON approvals"
        "(continuation_dispatch_state, continuation_lease_expires_at, created_at)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_approvals_continuation_dispatch")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_last_error")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_dispatched_at")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_attempt_count")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_lease_expires_at")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_lease_owner")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_dispatch_state")
