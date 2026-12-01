"""Core authority schema.

Reproduces the semantics of ``punty/store/schema.sql`` as it stood at
the SQLite-only baseline: same tables, same columns, same nullability, same
defaults, same foreign keys with the same delete behaviour, same unique
constraints, same indexes.

Deliberate type mapping:

* ``TEXT`` timestamps stay ``text``. ``occurred_at`` is inside the hashed event
  body, so the stored bytes must be exactly what was hashed.
* ``*_json`` columns become ``jsonb`` (specification 07 §12).
* ``events.global_sequence`` becomes a ``bigint`` identity column, matching
  SQLite ``INTEGER PRIMARY KEY AUTOINCREMENT``.

Revision ID: 0001
Revises:
"""

from __future__ import annotations

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE workspaces (
          id text PRIMARY KEY,
          name text NOT NULL,
          root_path text NOT NULL,
          state text NOT NULL,
          version integer NOT NULL DEFAULT 1,
          created_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE runs (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          title text NOT NULL,
          state text NOT NULL,
          root_agent text NOT NULL,
          model_profile text NOT NULL,
          budget_usd double precision NOT NULL,
          spent_usd double precision NOT NULL DEFAULT 0,
          metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          version integer NOT NULL DEFAULT 1,
          created_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX idx_runs_workspace_created ON runs(workspace_id, created_at DESC)")
    op.execute(
        """
        CREATE TABLE tasks (
          id text PRIMARY KEY,
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          title text NOT NULL,
          description text NOT NULL DEFAULT '',
          state text NOT NULL,
          assignee_agent_instance_id text,
          ordinal integer NOT NULL,
          metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX idx_tasks_run_ordinal ON tasks(run_id, ordinal)")
    op.execute(
        """
        CREATE TABLE agent_definitions (
          id text PRIMARY KEY,
          name text NOT NULL,
          title text NOT NULL,
          description text NOT NULL,
          source text NOT NULL,
          status text NOT NULL,
          version text NOT NULL,
          definition_json jsonb NOT NULL,
          content_hash text NOT NULL,
          created_at text NOT NULL,
          updated_at text NOT NULL,
          CONSTRAINT uq_agent_definitions_name_version UNIQUE (name, version)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE agent_instances (
          id text PRIMARY KEY,
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          definition_id text NOT NULL REFERENCES agent_definitions(id),
          name text NOT NULL,
          title text NOT NULL,
          state text NOT NULL,
          parent_agent_instance_id text,
          model_profile text NOT NULL,
          workspace_path text,
          effective_grants_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX idx_agents_run_created ON agent_instances(run_id, created_at)")
    op.execute(
        """
        CREATE TABLE approvals (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          state text NOT NULL,
          kind text NOT NULL,
          title text NOT NULL,
          summary text NOT NULL,
          details_json jsonb NOT NULL,
          created_at text NOT NULL,
          decided_at text,
          decision_comment text,
          decision_scope text
        )
        """
    )
    op.execute("CREATE INDEX idx_approvals_state_created ON approvals(state, created_at DESC)")
    op.execute(
        """
        CREATE TABLE artifacts (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text REFERENCES runs(id) ON DELETE SET NULL,
          name text NOT NULL,
          media_type text NOT NULL,
          sha256 text NOT NULL,
          size_bytes bigint NOT NULL,
          storage_path text NOT NULL,
          metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE memory_items (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          namespace text NOT NULL,
          kind text NOT NULL,
          state text NOT NULL,
          content text NOT NULL,
          metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          source_refs_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          created_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_memory_workspace_namespace "
        "ON memory_items(workspace_id, namespace, created_at DESC)"
    )
    op.execute(
        """
        CREATE TABLE events (
          global_sequence bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
          event_id text NOT NULL UNIQUE,
          event_kind text NOT NULL,
          event_version integer NOT NULL,
          sequence integer NOT NULL,
          occurred_at text NOT NULL,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text REFERENCES runs(id) ON DELETE CASCADE,
          turn_id text,
          task_id text,
          agent_instance_id text,
          aggregate_type text NOT NULL,
          aggregate_id text NOT NULL,
          actor_type text NOT NULL,
          actor_id text NOT NULL,
          correlation_id text NOT NULL,
          causation_id text,
          payload_json jsonb NOT NULL,
          metadata_json jsonb NOT NULL,
          previous_hash text,
          event_hash text NOT NULL,
          CONSTRAINT uq_events_run_sequence UNIQUE (run_id, sequence)
        )
        """
    )
    op.execute("CREATE INDEX idx_events_run_sequence ON events(run_id, sequence)")
    op.execute("CREATE INDEX idx_events_workspace_global ON events(workspace_id, global_sequence)")
    op.execute("CREATE INDEX idx_events_kind ON events(event_kind)")
    op.execute(
        """
        CREATE TABLE idempotency (
          scope text NOT NULL,
          key text NOT NULL,
          response_json jsonb NOT NULL,
          created_at text NOT NULL,
          PRIMARY KEY (scope, key)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE team_instances (
          id text PRIMARY KEY,
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          topology text NOT NULL,
          state text NOT NULL,
          root_agent_instance_id text,
          member_ids_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          definition_json jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at text NOT NULL,
          updated_at text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX idx_team_instances_run ON team_instances(run_id, created_at)")
    op.execute(
        """
        CREATE TABLE agent_messages (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          task_id text,
          sender_agent_instance_id text NOT NULL,
          recipient_agent_instance_id text,
          message_type text NOT NULL,
          state text NOT NULL,
          content text NOT NULL,
          refs_json jsonb NOT NULL DEFAULT '[]'::jsonb,
          correlation_id text NOT NULL,
          causation_id text,
          created_at text NOT NULL,
          delivered_at text,
          expires_at text
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_agent_messages_mailbox "
        "ON agent_messages(recipient_agent_instance_id, state, created_at)"
    )
    op.execute("CREATE INDEX idx_agent_messages_run ON agent_messages(run_id, created_at)")
    op.execute(
        """
        CREATE TABLE execution_jobs (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          agent_instance_id text NOT NULL,
          tool_call_id text NOT NULL,
          tool_name text NOT NULL,
          backend text NOT NULL,
          state text NOT NULL,
          envelope_json jsonb NOT NULL,
          result_json jsonb,
          created_at text NOT NULL,
          started_at text,
          completed_at text
        )
        """
    )
    op.execute("CREATE INDEX idx_execution_jobs_run ON execution_jobs(run_id, created_at)")
    op.execute(
        """
        CREATE TABLE context_manifests (
          id text PRIMARY KEY,
          workspace_id text NOT NULL REFERENCES workspaces(id),
          run_id text NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          agent_instance_id text NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
          model_profile text NOT NULL,
          manifest_json jsonb NOT NULL,
          created_at text NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_context_manifests_run ON context_manifests(run_id, created_at DESC)"
    )


def downgrade() -> None:
    for table in (
        "context_manifests",
        "execution_jobs",
        "agent_messages",
        "team_instances",
        "idempotency",
        "events",
        "memory_items",
        "artifacts",
        "approvals",
        "agent_instances",
        "agent_definitions",
        "tasks",
        "runs",
        "workspaces",
    ):
        op.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
