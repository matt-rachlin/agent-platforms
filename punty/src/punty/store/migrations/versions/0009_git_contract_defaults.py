"""Repair early Git authority JSON/default contracts without losing evidence.

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE git_repositories SET remote_visibility='local' WHERE remote_visibility IS NULL"
    )
    op.execute("ALTER TABLE git_repositories ALTER COLUMN remote_visibility SET DEFAULT 'local'")
    op.execute("ALTER TABLE git_repositories ALTER COLUMN remote_visibility SET NOT NULL")
    op.execute(
        """
        UPDATE git_integrations
        SET conflict_refs_json = CASE
          WHEN conflict_refs_json IS NULL THEN '{}'::jsonb
          WHEN jsonb_typeof(conflict_refs_json) = 'object' THEN conflict_refs_json
          WHEN jsonb_typeof(conflict_refs_json) = 'array'
               AND jsonb_array_length(conflict_refs_json) = 0 THEN '{}'::jsonb
          ELSE jsonb_build_object('legacy_value', conflict_refs_json)
        END
        """
    )
    op.execute(
        "UPDATE git_integrations SET gate_result_json='{}'::jsonb WHERE gate_result_json IS NULL"
    )
    op.execute(
        "ALTER TABLE git_integrations ALTER COLUMN conflict_refs_json SET DEFAULT '{}'::jsonb"
    )
    op.execute("ALTER TABLE git_integrations ALTER COLUMN conflict_refs_json SET NOT NULL")
    op.execute("ALTER TABLE git_integrations ALTER COLUMN gate_result_json SET DEFAULT '{}'::jsonb")
    op.execute("ALTER TABLE git_integrations ALTER COLUMN gate_result_json SET NOT NULL")
    op.execute("UPDATE git_operations SET result_json='{}'::jsonb WHERE result_json IS NULL")
    op.execute("ALTER TABLE git_operations ALTER COLUMN result_json SET DEFAULT '{}'::jsonb")
    op.execute("ALTER TABLE git_operations ALTER COLUMN result_json SET NOT NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE git_operations ALTER COLUMN result_json DROP NOT NULL")
    op.execute("ALTER TABLE git_operations ALTER COLUMN result_json DROP DEFAULT")
    op.execute("ALTER TABLE git_integrations ALTER COLUMN gate_result_json DROP NOT NULL")
    op.execute("ALTER TABLE git_integrations ALTER COLUMN gate_result_json DROP DEFAULT")
    op.execute(
        "ALTER TABLE git_integrations ALTER COLUMN conflict_refs_json SET DEFAULT '[]'::jsonb"
    )
    op.execute("ALTER TABLE git_repositories ALTER COLUMN remote_visibility DROP NOT NULL")
    op.execute("ALTER TABLE git_repositories ALTER COLUMN remote_visibility DROP DEFAULT")
