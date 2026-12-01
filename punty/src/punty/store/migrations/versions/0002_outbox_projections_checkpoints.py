"""Durable authority: optimistic versions, transactional outbox, read models, checkpoints.

Applied on top of 0001, including on a database that already holds data. Every
added column has a default so existing rows remain valid.

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # Optimistic concurrency for the remaining mutable aggregates.
    op.execute("ALTER TABLE tasks ADD COLUMN version integer NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE agent_instances ADD COLUMN version integer NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE approvals ADD COLUMN version integer NOT NULL DEFAULT 1")

    # Transactional outbox: written in the same transaction as the event row.
    op.execute(
        """
        CREATE TABLE event_outbox (
          id text PRIMARY KEY,
          event_id text NOT NULL UNIQUE REFERENCES events(event_id),
          global_sequence bigint NOT NULL,
          event_kind text NOT NULL,
          topic text NOT NULL,
          workspace_id text NOT NULL,
          run_id text,
          envelope_json jsonb NOT NULL,
          state text NOT NULL DEFAULT 'pending',
          attempts integer NOT NULL DEFAULT 0,
          created_at text NOT NULL,
          published_at text,
          last_error text
        )
        """
    )
    op.execute("CREATE INDEX idx_event_outbox_pending ON event_outbox(state, global_sequence)")

    op.execute(
        """
        CREATE TABLE projector_offsets (
          name text PRIMARY KEY,
          last_global_sequence bigint NOT NULL DEFAULT 0,
          updated_at text NOT NULL
        )
        """
    )

    op.execute(
        """
        CREATE TABLE rm_run_summary (
          run_id text PRIMARY KEY,
          workspace_id text NOT NULL,
          state text NOT NULL,
          event_count integer NOT NULL DEFAULT 0,
          task_total integer NOT NULL DEFAULT 0,
          task_completed integer NOT NULL DEFAULT 0,
          agent_count integer NOT NULL DEFAULT 0,
          model_calls integer NOT NULL DEFAULT 0,
          tool_calls integer NOT NULL DEFAULT 0,
          approvals_pending integer NOT NULL DEFAULT 0,
          cost_usd double precision NOT NULL DEFAULT 0,
          failures integer NOT NULL DEFAULT 0,
          first_event_at text,
          last_event_at text,
          last_event_kind text,
          last_global_sequence bigint NOT NULL DEFAULT 0
        )
        """
    )
    op.execute(
        """
        CREATE TABLE rm_transcript (
          event_id text PRIMARY KEY,
          run_id text NOT NULL,
          workspace_id text NOT NULL,
          sequence integer NOT NULL,
          global_sequence bigint NOT NULL,
          occurred_at text NOT NULL,
          event_kind text NOT NULL,
          actor_type text NOT NULL,
          actor_id text NOT NULL,
          agent_instance_id text,
          task_id text,
          summary text NOT NULL,
          payload_json jsonb NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX idx_rm_transcript_run ON rm_transcript(run_id, sequence)")
    op.execute(
        """
        CREATE TABLE rm_task_board (
          task_id text PRIMARY KEY,
          run_id text NOT NULL,
          title text NOT NULL,
          state text NOT NULL,
          assignee_agent_instance_id text,
          updated_at text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX idx_rm_task_board_run ON rm_task_board(run_id, state)")
    op.execute(
        """
        CREATE TABLE rm_approval_queue (
          approval_id text PRIMARY KEY,
          run_id text,
          workspace_id text NOT NULL,
          state text NOT NULL,
          kind text NOT NULL,
          title text NOT NULL,
          created_at text NOT NULL,
          decided_at text
        )
        """
    )
    op.execute(
        """
        CREATE TABLE rm_cost_ledger (
          run_id text PRIMARY KEY,
          model_calls integer NOT NULL DEFAULT 0,
          input_tokens bigint NOT NULL DEFAULT 0,
          output_tokens bigint NOT NULL DEFAULT 0,
          cost_usd double precision NOT NULL DEFAULT 0,
          updated_at text NOT NULL
        )
        """
    )

    op.execute(
        """
        CREATE TABLE graph_checkpoints (
          thread_id text NOT NULL,
          checkpoint_ns text NOT NULL DEFAULT '',
          checkpoint_id text NOT NULL,
          parent_checkpoint_id text,
          run_id text,
          workspace_id text,
          serializer text NOT NULL,
          checkpoint_b64 text NOT NULL,
          metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at text NOT NULL,
          PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_graph_checkpoints_thread "
        "ON graph_checkpoints(thread_id, checkpoint_ns, created_at DESC)"
    )
    op.execute(
        """
        CREATE TABLE graph_checkpoint_writes (
          thread_id text NOT NULL,
          checkpoint_ns text NOT NULL DEFAULT '',
          checkpoint_id text NOT NULL,
          task_id text NOT NULL,
          task_path text NOT NULL DEFAULT '',
          idx integer NOT NULL,
          channel text NOT NULL,
          serializer text NOT NULL,
          value_b64 text NOT NULL,
          created_at text NOT NULL,
          PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
        )
        """
    )


def downgrade() -> None:
    for table in (
        "graph_checkpoint_writes",
        "graph_checkpoints",
        "rm_cost_ledger",
        "rm_approval_queue",
        "rm_task_board",
        "rm_transcript",
        "rm_run_summary",
        "projector_offsets",
        "event_outbox",
    ):
        op.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
    op.execute("ALTER TABLE approvals DROP COLUMN IF EXISTS version")
    op.execute("ALTER TABLE agent_instances DROP COLUMN IF EXISTS version")
    op.execute("ALTER TABLE tasks DROP COLUMN IF EXISTS version")
