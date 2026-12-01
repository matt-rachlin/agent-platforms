"""Repair the Skill invocation GrantSet JSON default.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE skill_invocations
        SET effective_capabilities_json='{}'::jsonb
        WHERE effective_capabilities_json IS NULL
           OR effective_capabilities_json='[]'::jsonb
        """
    )
    op.execute(
        "ALTER TABLE skill_invocations "
        "ALTER COLUMN effective_capabilities_json SET DEFAULT '{}'::jsonb"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE skill_invocations "
        "ALTER COLUMN effective_capabilities_json SET DEFAULT '[]'::jsonb"
    )
