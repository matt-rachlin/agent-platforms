"""Add Skills, Hooks, Git workspaces, trust, and approval continuation contracts.

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE workspaces ADD COLUMN trust_state text NOT NULL DEFAULT 'trusted'")
    op.execute(
        "ALTER TABLE workspaces ADD COLUMN trust_evidence_json jsonb NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute("ALTER TABLE workspaces ADD COLUMN trusted_at text")
    op.execute("ALTER TABLE approvals ALTER COLUMN run_id DROP NOT NULL")
    op.execute("ALTER TABLE approvals ADD COLUMN continuation_kind text NOT NULL DEFAULT 'runtime'")
    op.execute("ALTER TABLE approvals ADD COLUMN continuation_id text")

    for statement in _CREATE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for table in (
        "git_operations",
        "git_integrations",
        "git_worktrees",
        "git_repositories",
        "hook_invocations",
        "hook_versions",
        "hook_definitions",
        "skill_evaluations",
        "skill_invocations",
        "skill_versions",
        "skill_definitions",
    ):
        op.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
    op.execute("DELETE FROM approvals WHERE run_id IS NULL")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_id")
    op.execute("ALTER TABLE approvals DROP COLUMN continuation_kind")
    op.execute("ALTER TABLE approvals ALTER COLUMN run_id SET NOT NULL")
    op.execute("ALTER TABLE workspaces DROP COLUMN trusted_at")
    op.execute("ALTER TABLE workspaces DROP COLUMN trust_evidence_json")
    op.execute("ALTER TABLE workspaces DROP COLUMN trust_state")


_CREATE_STATEMENTS = (
    """
    CREATE TABLE skill_definitions (
      id text PRIMARY KEY, name text NOT NULL, title text NOT NULL,
      description text NOT NULL, scope text NOT NULL,
      workspace_id text REFERENCES workspaces(id) ON DELETE CASCADE,
      owner text NOT NULL, status text NOT NULL, version integer NOT NULL DEFAULT 1,
      created_at text NOT NULL, updated_at text NOT NULL,
      CONSTRAINT uq_skill_definitions_scope_name UNIQUE (scope, workspace_id, name)
    )
    """,
    "CREATE INDEX idx_skill_definitions_catalog ON skill_definitions(scope, workspace_id, status, name)",
    "CREATE UNIQUE INDEX idx_skill_definitions_scope_name ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name)",
    """
    CREATE TABLE skill_versions (
      id text PRIMARY KEY,
      skill_id text NOT NULL REFERENCES skill_definitions(id) ON DELETE RESTRICT,
      semantic_version text NOT NULL, command text NOT NULL,
      aliases_json jsonb NOT NULL DEFAULT '[]'::jsonb,
      execution_mode text NOT NULL, manifest_json jsonb NOT NULL,
      compiled_manifest_json jsonb NOT NULL, content_hash text NOT NULL,
      provenance_json jsonb NOT NULL DEFAULT '{}'::jsonb, created_at text NOT NULL,
      CONSTRAINT uq_skill_versions_semver UNIQUE (skill_id, semantic_version)
    )
    """,
    "CREATE INDEX idx_skill_versions_command ON skill_versions(command, created_at DESC)",
    """
    CREATE TABLE skill_invocations (
      id text PRIMARY KEY,
      skill_id text NOT NULL REFERENCES skill_definitions(id) ON DELETE RESTRICT,
      skill_version_id text NOT NULL REFERENCES skill_versions(id) ON DELETE RESTRICT,
      workspace_id text NOT NULL REFERENCES workspaces(id),
      run_id text REFERENCES runs(id) ON DELETE SET NULL,
      agent_instance_id text REFERENCES agent_instances(id) ON DELETE SET NULL,
      state text NOT NULL, arguments_json jsonb NOT NULL DEFAULT '{}'::jsonb,
      result_json jsonb, effective_capabilities_json jsonb NOT NULL DEFAULT '{}'::jsonb,
      approval_id text REFERENCES approvals(id) ON DELETE SET NULL, error text,
      correlation_id text NOT NULL, created_at text NOT NULL, updated_at text NOT NULL
    )
    """,
    "CREATE INDEX idx_skill_invocations_workspace ON skill_invocations(workspace_id, created_at DESC)",
    """
    CREATE TABLE skill_evaluations (
      id text PRIMARY KEY,
      skill_version_id text NOT NULL REFERENCES skill_versions(id) ON DELETE RESTRICT,
      status text NOT NULL, result_json jsonb NOT NULL DEFAULT '{}'::jsonb,
      evidence_refs_json jsonb NOT NULL DEFAULT '[]'::jsonb, created_at text NOT NULL
    )
    """,
    """
    CREATE TABLE hook_definitions (
      id text PRIMARY KEY, name text NOT NULL, title text NOT NULL, scope text NOT NULL,
      workspace_id text REFERENCES workspaces(id) ON DELETE CASCADE,
      status text NOT NULL, ordering_class text NOT NULL, trust_class text NOT NULL,
      version integer NOT NULL DEFAULT 1, created_at text NOT NULL, updated_at text NOT NULL,
      CONSTRAINT uq_hook_definitions_scope_name UNIQUE (scope, workspace_id, name)
    )
    """,
    "CREATE INDEX idx_hook_definitions_catalog ON hook_definitions(scope, workspace_id, status, name)",
    "CREATE UNIQUE INDEX idx_hook_definitions_scope_name ON hook_definitions(scope, COALESCE(workspace_id, ''), name)",
    """
    CREATE TABLE hook_versions (
      id text PRIMARY KEY,
      hook_id text NOT NULL REFERENCES hook_definitions(id) ON DELETE RESTRICT,
      semantic_version text NOT NULL, lifecycle_point text NOT NULL, kind text NOT NULL,
      priority integer NOT NULL DEFAULT 100, before_json jsonb NOT NULL DEFAULT '[]'::jsonb,
      after_json jsonb NOT NULL DEFAULT '[]'::jsonb, manifest_json jsonb NOT NULL,
      content_hash text NOT NULL, created_at text NOT NULL,
      CONSTRAINT uq_hook_versions_semver UNIQUE (hook_id, semantic_version)
    )
    """,
    "CREATE INDEX idx_hook_versions_lifecycle ON hook_versions(lifecycle_point, priority, hook_id)",
    """
    CREATE TABLE hook_invocations (
      id text PRIMARY KEY,
      hook_id text NOT NULL REFERENCES hook_definitions(id) ON DELETE RESTRICT,
      hook_version_id text NOT NULL REFERENCES hook_versions(id) ON DELETE RESTRICT,
      workspace_id text NOT NULL REFERENCES workspaces(id),
      run_id text REFERENCES runs(id) ON DELETE SET NULL,
      lifecycle_point text NOT NULL, state text NOT NULL,
      input_json jsonb NOT NULL DEFAULT '{}'::jsonb, result_json jsonb, decision text,
      approval_id text REFERENCES approvals(id) ON DELETE SET NULL, error text,
      correlation_id text NOT NULL, recursion_depth integer NOT NULL DEFAULT 0,
      created_at text NOT NULL, updated_at text NOT NULL
    )
    """,
    "CREATE INDEX idx_hook_invocations_workspace ON hook_invocations(workspace_id, created_at DESC)",
    """
    CREATE TABLE git_repositories (
      id text PRIMARY KEY, workspace_id text NOT NULL UNIQUE REFERENCES workspaces(id) ON DELETE CASCADE,
      canonical_root text NOT NULL, common_git_dir text NOT NULL, default_branch text NOT NULL,
      head_commit text, remote_name text, remote_url text,
      remote_visibility text NOT NULL DEFAULT 'local',
      trust_state text NOT NULL, status text NOT NULL,
      provenance_json jsonb NOT NULL DEFAULT '{}'::jsonb, version integer NOT NULL DEFAULT 1,
      created_at text NOT NULL, updated_at text NOT NULL
    )
    """,
    """
    CREATE TABLE git_worktrees (
      id text PRIMARY KEY, repository_id text NOT NULL REFERENCES git_repositories(id) ON DELETE RESTRICT,
      workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
      run_id text REFERENCES runs(id) ON DELETE SET NULL,
      agent_instance_id text REFERENCES agent_instances(id) ON DELETE SET NULL,
      task_id text REFERENCES tasks(id) ON DELETE SET NULL, path text NOT NULL UNIQUE,
      branch text NOT NULL, base_commit text NOT NULL, current_commit text NOT NULL,
      state text NOT NULL, writable boolean NOT NULL, lease_expires_at text, lock_reason text,
      sandbox_ref text, cleanup_state text NOT NULL DEFAULT 'retained',
      version integer NOT NULL DEFAULT 1, created_at text NOT NULL, updated_at text NOT NULL
    )
    """,
    "CREATE INDEX idx_git_worktrees_repository ON git_worktrees(repository_id, state, branch)",
    "CREATE UNIQUE INDEX idx_git_worktrees_active_agent_writable ON git_worktrees(agent_instance_id) WHERE agent_instance_id IS NOT NULL AND writable = true AND state NOT IN ('released','removed')",
    """
    CREATE TABLE git_integrations (
      id text PRIMARY KEY, repository_id text NOT NULL REFERENCES git_repositories(id) ON DELETE RESTRICT,
      workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
      run_id text REFERENCES runs(id) ON DELETE SET NULL, base_commit text NOT NULL,
      source_refs_json jsonb NOT NULL DEFAULT '[]'::jsonb,
      merge_order_json jsonb NOT NULL DEFAULT '[]'::jsonb, state text NOT NULL,
      conflict_refs_json jsonb NOT NULL DEFAULT '{}'::jsonb,
      evidence_refs_json jsonb NOT NULL DEFAULT '[]'::jsonb, integrated_commit text,
      gate_result_json jsonb NOT NULL DEFAULT '{}'::jsonb,
      promotion_target text, promotion_commit text,
      version integer NOT NULL DEFAULT 1, created_at text NOT NULL, updated_at text NOT NULL
    )
    """,
    "CREATE INDEX idx_git_integrations_workspace ON git_integrations(workspace_id, created_at DESC)",
    """
    CREATE TABLE git_operations (
      id text PRIMARY KEY, repository_id text NOT NULL REFERENCES git_repositories(id) ON DELETE RESTRICT,
      worktree_id text REFERENCES git_worktrees(id) ON DELETE SET NULL,
      integration_id text REFERENCES git_integrations(id) ON DELETE SET NULL,
      operation text NOT NULL, state text NOT NULL, idempotency_key text NOT NULL UNIQUE,
      request_json jsonb NOT NULL DEFAULT '{}'::jsonb,
      result_json jsonb NOT NULL DEFAULT '{}'::jsonb, error text,
      created_at text NOT NULL, updated_at text NOT NULL
    )
    """,
)
