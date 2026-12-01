"""Index the reads that make causal traversal and workspace chain verification cheap.

Causation links are now real, so three access paths became hot and none of them was
indexed: resolving the causing event of a given kind/aggregate within a run, walking
forward from an event to the events it caused, and reading the runless workspace chain
in its own sequence order.

No data is rewritten. Historical rows whose ``causation_id`` holds an aggregate id
cannot be corrected: ``causation_id`` is inside the hashed event body, so editing it
would break every later link in the chain. The contract is enforced forward-only, at
append time.

Revision ID: 0013
Revises: 0012
"""

from __future__ import annotations

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_events_run_kind_sequence "
        "ON events(run_id, event_kind, sequence)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_events_causation ON events(causation_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_events_workspace_run_sequence "
        "ON events(workspace_id, run_id, sequence)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_events_workspace_run_sequence")
    op.execute("DROP INDEX IF EXISTS idx_events_causation")
    op.execute("DROP INDEX IF EXISTS idx_events_run_kind_sequence")
