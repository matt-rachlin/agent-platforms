"""Repair tool-platform columns on databases created before revision 0004 was edited.

Revision ID: 0013
Revises: 0012

Three columns were added to the ``CREATE TABLE`` statements *inside* the already
applied revision 0004 rather than as a forward migration. A database created after
the edit has them; a database created before the edit is stamped 0004 (and now
0012) and never will. The store reads those tables with ``SELECT *`` and indexes
the columns unconditionally, so on an older database every dependent surface fails:
tool connections cannot be created (``UndefinedColumn: allowed_ports_json``), MCP
servers cannot be registered (``tool_authorities_json``), and every read of
``tool_invocations`` raises ``KeyError: 'continuation_dispatched_at'`` — which took
durable tool approvals out entirely.

Revision 0006 is the prior repair of exactly this defect on ``tool_invocations``;
it predates ``continuation_dispatched_at`` and so did not cover it. This revision
is idempotent (``ADD COLUMN IF NOT EXISTS``) and safe on databases that already
have the columns. :mod:`punty.store.conformance` now fails startup loudly
if this class of drift ever reappears.
"""

from __future__ import annotations

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS "
        "allowed_ports_json jsonb NOT NULL DEFAULT '[443]'::jsonb"
    )
    op.execute(
        "ALTER TABLE mcp_servers ADD COLUMN IF NOT EXISTS "
        "tool_authorities_json jsonb NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute(
        "ALTER TABLE tool_invocations ADD COLUMN IF NOT EXISTS continuation_dispatched_at text"
    )


def downgrade() -> None:
    # Canonical revision 0004 already declares all three columns, so a database at
    # revision 0012 is expected to have them. Dropping them here would recreate the
    # very drift this revision repairs.
    pass
