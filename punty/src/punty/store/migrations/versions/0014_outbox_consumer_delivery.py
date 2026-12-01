"""Give every outbox consumer its own durable delivery state.

Revision ID: 0014
Revises: 0013

The transactional outbox had exactly one ``state`` column and two logically
independent consumers: the NATS relay and the read-model projector. Both claimed
pending rows the same way, so whichever claimed a row first consumed it and the
other never saw that event — a structural starvation, not a race that retries fix.

This revision splits progress from intent. ``event_outbox`` keeps one row per
event (the intent, written in the event's own transaction); ``outbox_deliveries``
holds one row per (consumer, event) — the progress. A consumer only ever marks
its own delivery rows, so neither can starve the other, and both survive restart
because progress is committed with the work it represents.

The adoption of existing data is done at runtime by
``SqlStore.bootstrap_outbox_consumers`` rather than here, because the SQLite
adapter has the same history to adopt and does not run Alembic.
"""

from __future__ import annotations

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE outbox_consumers (
          consumer text PRIMARY KEY,
          last_global_sequence bigint NOT NULL DEFAULT 0,
          lease_owner text,
          lease_expires_at text,
          registered_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE outbox_deliveries (
          consumer text NOT NULL REFERENCES outbox_consumers(consumer) ON DELETE CASCADE,
          outbox_id text NOT NULL REFERENCES event_outbox(id) ON DELETE CASCADE,
          global_sequence bigint NOT NULL,
          state text NOT NULL DEFAULT 'pending',
          attempts integer NOT NULL DEFAULT 0,
          created_at text NOT NULL,
          published_at text,
          last_error text,
          PRIMARY KEY (consumer, outbox_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_outbox_deliveries_pending "
        "ON outbox_deliveries(consumer, state, global_sequence)"
    )
    op.execute("CREATE INDEX idx_outbox_deliveries_outbox ON outbox_deliveries(outbox_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS outbox_deliveries")
    op.execute("DROP TABLE IF EXISTS outbox_consumers")
