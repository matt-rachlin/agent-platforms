"""Durable workspace schedules and atomic dispatch claims.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE schedules (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          title text NOT NULL,
          prompt text NOT NULL,
          mode text NOT NULL,
          agent_definition_id text NOT NULL REFERENCES agent_definitions(id),
          model_profile text NOT NULL,
          model_selection text,
          budget_usd double precision NOT NULL,
          enabled boolean NOT NULL DEFAULT true,
          status text NOT NULL,
          schedule_json jsonb NOT NULL,
          next_run_at text,
          last_run_at text,
          last_run_id text REFERENCES runs(id) ON DELETE SET NULL,
          last_error text,
          claim_token text,
          claimed_at text,
          version integer NOT NULL DEFAULT 1,
          created_at text NOT NULL,
          updated_at text NOT NULL,
          archived_at text
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_schedules_workspace_created ON schedules(workspace_id, created_at DESC)"
    )
    op.execute("CREATE INDEX idx_schedules_due ON schedules(status, enabled, next_run_at)")
    op.execute(
        """
        CREATE TABLE schedule_occurrences (
          id text PRIMARY KEY,
          schedule_id text NOT NULL REFERENCES schedules(id),
          scheduled_for text NOT NULL,
          state text NOT NULL,
          claim_token text NOT NULL,
          claimed_at text,
          run_id text REFERENCES runs(id) ON DELETE SET NULL,
          handed_off_at text,
          dispatch_started_at text,
          dispatched_at text,
          error text,
          created_at text NOT NULL,
          updated_at text NOT NULL,
          CONSTRAINT uq_schedule_occurrence UNIQUE (schedule_id, scheduled_for)
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_schedule_occurrences_pending "
        "ON schedule_occurrences(state, handed_off_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS schedule_occurrences CASCADE")
    op.execute("DROP TABLE IF EXISTS schedules CASCADE")
