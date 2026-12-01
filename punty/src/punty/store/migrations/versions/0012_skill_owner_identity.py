"""Make Skill definition identity owner-aware.

Revision ID: 0012
Revises: 0011
"""

from __future__ import annotations

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE skill_definitions DROP CONSTRAINT IF EXISTS uq_skill_definitions_scope_name"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_definitions_scope_name "
        "ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name)"
    )


def downgrade() -> None:
    """Restore the legacy constraint only when no valid owner split would be lost."""

    op.execute(
        """
        DO $skill_owner_identity$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM skill_definitions
            WHERE workspace_id IS NOT NULL
            GROUP BY scope, workspace_id, name
            HAVING COUNT(*) > 1
          ) THEN
            RAISE EXCEPTION USING MESSAGE =
              'cannot downgrade Skill owner identity: distinct owners share a scoped name';
          END IF;
          ALTER TABLE skill_definitions
            ADD CONSTRAINT uq_skill_definitions_scope_name
            UNIQUE (scope, workspace_id, name);
        END
        $skill_owner_identity$;
        """
    )
