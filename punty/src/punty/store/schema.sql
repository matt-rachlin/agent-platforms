PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS workspaces (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  root_path TEXT NOT NULL,
  state TEXT NOT NULL,
  trust_state TEXT NOT NULL DEFAULT 'trusted',
  trust_evidence_json TEXT NOT NULL DEFAULT '{}',
  trusted_at TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  root_agent TEXT NOT NULL,
  model_profile TEXT NOT NULL,
  budget_usd REAL NOT NULL,
  spent_usd REAL NOT NULL DEFAULT 0,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_workspace_created ON runs(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL,
  assignee_agent_instance_id TEXT,
  ordinal INTEGER NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_run_ordinal ON tasks(run_id, ordinal);

CREATE TABLE IF NOT EXISTS agent_definitions (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  source TEXT NOT NULL,
  status TEXT NOT NULL,
  version TEXT NOT NULL,
  definition_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(name, version)
);

CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  title TEXT NOT NULL,
  prompt TEXT NOT NULL,
  mode TEXT NOT NULL,
  agent_definition_id TEXT NOT NULL REFERENCES agent_definitions(id),
  model_profile TEXT NOT NULL,
  model_selection TEXT,
  budget_usd REAL NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL,
  schedule_json TEXT NOT NULL,
  next_run_at TEXT,
  last_run_at TEXT,
  last_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  last_error TEXT,
  claim_token TEXT,
  claimed_at TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  archived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_schedules_workspace_created
  ON schedules(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_schedules_due
  ON schedules(status, enabled, next_run_at);

CREATE TABLE IF NOT EXISTS schedule_occurrences (
  id TEXT PRIMARY KEY,
  schedule_id TEXT NOT NULL REFERENCES schedules(id),
  scheduled_for TEXT NOT NULL,
  state TEXT NOT NULL,
  claim_token TEXT NOT NULL,
  claimed_at TEXT,
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  handed_off_at TEXT,
  dispatch_started_at TEXT,
  dispatched_at TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(schedule_id, scheduled_for)
);
CREATE INDEX IF NOT EXISTS idx_schedule_occurrences_pending
  ON schedule_occurrences(state, handed_off_at);

CREATE TABLE IF NOT EXISTS agent_instances (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  definition_id TEXT NOT NULL REFERENCES agent_definitions(id),
  name TEXT NOT NULL,
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  parent_agent_instance_id TEXT,
  model_profile TEXT NOT NULL,
  workspace_path TEXT,
  effective_grants_json TEXT NOT NULL DEFAULT '[]',
  metadata_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agents_run_created ON agent_instances(run_id, created_at);

CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT REFERENCES runs(id) ON DELETE CASCADE,
  state TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT NOT NULL,
  details_json TEXT NOT NULL,
  continuation_kind TEXT NOT NULL DEFAULT 'runtime',
  continuation_id TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  decided_at TEXT,
  decision_comment TEXT,
  decision_scope TEXT,
  continuation_dispatch_state TEXT NOT NULL DEFAULT 'none',
  continuation_lease_owner TEXT,
  continuation_lease_expires_at TEXT,
  continuation_attempt_count INTEGER NOT NULL DEFAULT 0,
  continuation_dispatched_at TEXT,
  continuation_last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_state_created ON approvals(state, created_at DESC);

-- Versioned Skills -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS skill_definitions (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  scope TEXT NOT NULL,
  workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
  owner TEXT NOT NULL,
  status TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_definitions_catalog
  ON skill_definitions(scope, workspace_id, status, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_definitions_scope_name
  ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name);

CREATE TABLE IF NOT EXISTS skill_versions (
  id TEXT PRIMARY KEY,
  skill_id TEXT NOT NULL REFERENCES skill_definitions(id) ON DELETE RESTRICT,
  semantic_version TEXT NOT NULL,
  command TEXT NOT NULL,
  aliases_json TEXT NOT NULL DEFAULT '[]',
  execution_mode TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  compiled_manifest_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  provenance_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  UNIQUE(skill_id, semantic_version)
);
CREATE INDEX IF NOT EXISTS idx_skill_versions_command ON skill_versions(command, created_at DESC);

CREATE TABLE IF NOT EXISTS skill_invocations (
  id TEXT PRIMARY KEY,
  skill_id TEXT NOT NULL REFERENCES skill_definitions(id) ON DELETE RESTRICT,
  skill_version_id TEXT NOT NULL REFERENCES skill_versions(id) ON DELETE RESTRICT,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  agent_instance_id TEXT REFERENCES agent_instances(id) ON DELETE SET NULL,
  state TEXT NOT NULL,
  arguments_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT,
  effective_capabilities_json TEXT NOT NULL DEFAULT '{}',
  approval_id TEXT REFERENCES approvals(id) ON DELETE SET NULL,
  error TEXT,
  correlation_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_invocations_workspace
  ON skill_invocations(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS skill_evaluations (
  id TEXT PRIMARY KEY,
  skill_version_id TEXT NOT NULL REFERENCES skill_versions(id) ON DELETE RESTRICT,
  status TEXT NOT NULL,
  result_json TEXT NOT NULL DEFAULT '{}',
  evidence_refs_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);

-- First-class Harness Hooks --------------------------------------------------
CREATE TABLE IF NOT EXISTS hook_definitions (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  title TEXT NOT NULL,
  scope TEXT NOT NULL,
  workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
  status TEXT NOT NULL,
  ordering_class TEXT NOT NULL,
  trust_class TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(scope, workspace_id, name)
);
CREATE INDEX IF NOT EXISTS idx_hook_definitions_catalog
  ON hook_definitions(scope, workspace_id, status, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_hook_definitions_scope_name
  ON hook_definitions(scope, COALESCE(workspace_id, ''), name);

CREATE TABLE IF NOT EXISTS hook_versions (
  id TEXT PRIMARY KEY,
  hook_id TEXT NOT NULL REFERENCES hook_definitions(id) ON DELETE RESTRICT,
  semantic_version TEXT NOT NULL,
  lifecycle_point TEXT NOT NULL,
  kind TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 100,
  before_json TEXT NOT NULL DEFAULT '[]',
  after_json TEXT NOT NULL DEFAULT '[]',
  manifest_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(hook_id, semantic_version)
);
CREATE INDEX IF NOT EXISTS idx_hook_versions_lifecycle
  ON hook_versions(lifecycle_point, priority, hook_id);

CREATE TABLE IF NOT EXISTS hook_invocations (
  id TEXT PRIMARY KEY,
  hook_id TEXT NOT NULL REFERENCES hook_definitions(id) ON DELETE RESTRICT,
  hook_version_id TEXT NOT NULL REFERENCES hook_versions(id) ON DELETE RESTRICT,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  lifecycle_point TEXT NOT NULL,
  state TEXT NOT NULL,
  input_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT,
  decision TEXT,
  approval_id TEXT REFERENCES approvals(id) ON DELETE SET NULL,
  error TEXT,
  correlation_id TEXT NOT NULL,
  recursion_depth INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hook_invocations_workspace
  ON hook_invocations(workspace_id, created_at DESC);

-- Git-native workspace authority --------------------------------------------
CREATE TABLE IF NOT EXISTS git_repositories (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL UNIQUE REFERENCES workspaces(id) ON DELETE CASCADE,
  canonical_root TEXT NOT NULL,
  common_git_dir TEXT NOT NULL,
  default_branch TEXT NOT NULL,
  head_commit TEXT,
  remote_name TEXT,
  remote_url TEXT,
  remote_visibility TEXT NOT NULL DEFAULT 'local',
  trust_state TEXT NOT NULL,
  status TEXT NOT NULL,
  provenance_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS git_worktrees (
  id TEXT PRIMARY KEY,
  repository_id TEXT NOT NULL REFERENCES git_repositories(id) ON DELETE RESTRICT,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  agent_instance_id TEXT REFERENCES agent_instances(id) ON DELETE SET NULL,
  task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
  path TEXT NOT NULL UNIQUE,
  branch TEXT NOT NULL,
  base_commit TEXT NOT NULL,
  current_commit TEXT NOT NULL,
  state TEXT NOT NULL,
  writable INTEGER NOT NULL,
  lease_expires_at TEXT,
  lock_reason TEXT,
  sandbox_ref TEXT,
  cleanup_state TEXT NOT NULL DEFAULT 'retained',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_git_worktrees_repository
  ON git_worktrees(repository_id, state, branch);
CREATE UNIQUE INDEX IF NOT EXISTS idx_git_worktrees_active_agent_writable
  ON git_worktrees(agent_instance_id)
  WHERE agent_instance_id IS NOT NULL AND writable = 1 AND state NOT IN ('released','removed');

CREATE TABLE IF NOT EXISTS git_integrations (
  id TEXT PRIMARY KEY,
  repository_id TEXT NOT NULL REFERENCES git_repositories(id) ON DELETE RESTRICT,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  base_commit TEXT NOT NULL,
  source_refs_json TEXT NOT NULL DEFAULT '[]',
  merge_order_json TEXT NOT NULL DEFAULT '[]',
  state TEXT NOT NULL,
  conflict_refs_json TEXT NOT NULL DEFAULT '{}',
  evidence_refs_json TEXT NOT NULL DEFAULT '[]',
  integrated_commit TEXT,
  gate_result_json TEXT NOT NULL DEFAULT '{}',
  promotion_target TEXT,
  promotion_commit TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_git_integrations_workspace
  ON git_integrations(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS git_operations (
  id TEXT PRIMARY KEY,
  repository_id TEXT NOT NULL REFERENCES git_repositories(id) ON DELETE RESTRICT,
  worktree_id TEXT REFERENCES git_worktrees(id) ON DELETE SET NULL,
  integration_id TEXT REFERENCES git_integrations(id) ON DELETE SET NULL,
  operation TEXT NOT NULL,
  state TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  request_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT NOT NULL DEFAULT '{}',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Persistent tool platform ---------------------------------------------------
CREATE TABLE IF NOT EXISTS tool_packages (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  version TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL,
  version_pin TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'installed',
  health_status TEXT NOT NULL DEFAULT 'unknown',
  health_message TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(name, version)
);

CREATE TABLE IF NOT EXISTS tool_manifests (
  name TEXT PRIMARY KEY,
  package_id TEXT NOT NULL REFERENCES tool_packages(id) ON DELETE CASCADE,
  version TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_manifests_package ON tool_manifests(package_id, name);

CREATE TABLE IF NOT EXISTS tool_enable_overrides (
  name TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_connections (
  id TEXT PRIMARY KEY,
  workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  provider TEXT NOT NULL,
  transport TEXT NOT NULL,
  base_url TEXT,
  allowed_hosts_json TEXT NOT NULL DEFAULT '[]',
  allowed_ports_json TEXT NOT NULL DEFAULT '[443]',
  allow_private_network INTEGER NOT NULL DEFAULT 0,
  authorities_json TEXT NOT NULL DEFAULT '[]',
  scopes_json TEXT NOT NULL DEFAULT '[]',
  secret_names_json TEXT NOT NULL DEFAULT '[]',
  config_json TEXT NOT NULL DEFAULT '{}',
  enabled INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'configured',
  health_status TEXT NOT NULL DEFAULT 'unknown',
  health_message TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_connections_workspace ON tool_connections(workspace_id, created_at);

CREATE TABLE IF NOT EXISTS tool_secrets (
  connection_id TEXT NOT NULL REFERENCES tool_connections(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  ciphertext TEXT NOT NULL,
  key_version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(connection_id, name)
);

CREATE TABLE IF NOT EXISTS mcp_servers (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  transport TEXT NOT NULL,
  command_json TEXT NOT NULL DEFAULT '[]',
  url TEXT,
  version_pin TEXT NOT NULL,
  connection_id TEXT REFERENCES tool_connections(id) ON DELETE SET NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  allowed_tools_json TEXT NOT NULL DEFAULT '[]',
  tool_authorities_json TEXT NOT NULL DEFAULT '{}',
  discovered_tools_json TEXT NOT NULL DEFAULT '[]',
  health_status TEXT NOT NULL DEFAULT 'unknown',
  health_message TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_invocations (
  id TEXT PRIMARY KEY,
  tool_call_id TEXT NOT NULL UNIQUE,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  agent_instance_id TEXT NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
  tool_name TEXT NOT NULL,
  state TEXT NOT NULL,
  approval_id TEXT REFERENCES approvals(id) ON DELETE SET NULL,
  request_json TEXT NOT NULL,
  envelope_json TEXT NOT NULL,
  result_json TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  completed_at TEXT,
  lease_expires_at TEXT,
  attempt_count INTEGER NOT NULL DEFAULT 0,
  continuation_state TEXT NOT NULL DEFAULT 'none',
  continuation_lease_owner TEXT,
  continuation_lease_expires_at TEXT,
  continuation_dispatched_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tool_invocations_run ON tool_invocations(run_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_invocations_approval ON tool_invocations(approval_id);

CREATE TABLE IF NOT EXISTS artifacts (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  name TEXT NOT NULL,
  media_type TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  storage_path TEXT NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_items (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  namespace TEXT NOT NULL,
  kind TEXT NOT NULL,
  state TEXT NOT NULL,
  content TEXT NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  source_refs_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_workspace_namespace ON memory_items(workspace_id, namespace, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_bases (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  source TEXT NOT NULL,
  status TEXT NOT NULL,
  attached INTEGER NOT NULL DEFAULT 1,
  permissions_json TEXT NOT NULL DEFAULT '[]',
  retrieval_json TEXT NOT NULL DEFAULT '{}',
  memory_write_mode TEXT NOT NULL DEFAULT 'candidate',
  size_bytes INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(workspace_id, name)
);
CREATE INDEX IF NOT EXISTS idx_knowledge_bases_workspace ON knowledge_bases(workspace_id, attached, name);

CREATE TABLE IF NOT EXISTS events (
  global_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  event_kind TEXT NOT NULL,
  event_version INTEGER NOT NULL,
  sequence INTEGER NOT NULL,
  occurred_at TEXT NOT NULL,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT REFERENCES runs(id) ON DELETE CASCADE,
  turn_id TEXT,
  task_id TEXT,
  agent_instance_id TEXT,
  aggregate_type TEXT NOT NULL,
  aggregate_id TEXT NOT NULL,
  actor_type TEXT NOT NULL,
  actor_id TEXT NOT NULL,
  correlation_id TEXT NOT NULL,
  causation_id TEXT,
  payload_json TEXT NOT NULL,
  metadata_json TEXT NOT NULL,
  previous_hash TEXT,
  event_hash TEXT NOT NULL,
  UNIQUE(run_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_events_run_sequence ON events(run_id, sequence);
CREATE INDEX IF NOT EXISTS idx_events_workspace_global ON events(workspace_id, global_sequence);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(event_kind);
-- Resolve the causing event of a kind (optionally an aggregate) inside one run.
CREATE INDEX IF NOT EXISTS idx_events_run_kind_sequence ON events(run_id, event_kind, sequence);
-- Walk forward from an event to the events it caused.
CREATE INDEX IF NOT EXISTS idx_events_causation ON events(causation_id);
-- Read the runless workspace chain in its own sequence order.
CREATE INDEX IF NOT EXISTS idx_events_workspace_run_sequence ON events(workspace_id, run_id, sequence);

CREATE TABLE IF NOT EXISTS idempotency (
  scope TEXT NOT NULL,
  key TEXT NOT NULL,
  response_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(scope, key)
);

CREATE TABLE IF NOT EXISTS team_instances (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  topology TEXT NOT NULL,
  state TEXT NOT NULL,
  root_agent_instance_id TEXT,
  member_ids_json TEXT NOT NULL DEFAULT '[]',
  definition_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_team_instances_run ON team_instances(run_id, created_at);

CREATE TABLE IF NOT EXISTS agent_messages (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  task_id TEXT,
  sender_agent_instance_id TEXT NOT NULL,
  recipient_agent_instance_id TEXT,
  message_type TEXT NOT NULL,
  state TEXT NOT NULL,
  content TEXT NOT NULL,
  refs_json TEXT NOT NULL DEFAULT '[]',
  correlation_id TEXT NOT NULL,
  causation_id TEXT,
  created_at TEXT NOT NULL,
  delivered_at TEXT,
  expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_mailbox ON agent_messages(recipient_agent_instance_id, state, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_messages_run ON agent_messages(run_id, created_at);

CREATE TABLE IF NOT EXISTS execution_jobs (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  agent_instance_id TEXT NOT NULL,
  tool_call_id TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  backend TEXT NOT NULL,
  state TEXT NOT NULL,
  envelope_json TEXT NOT NULL,
  result_json TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_execution_jobs_run ON execution_jobs(run_id, created_at);

CREATE TABLE IF NOT EXISTS context_manifests (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  agent_instance_id TEXT NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
  model_profile TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_context_manifests_run ON context_manifests(run_id, created_at DESC);

-- Transactional outbox -------------------------------------------------------
-- One row per canonical event, written in the SAME transaction as the event
-- and as the state mutation that produced it. Relays and projectors read from
-- here; nothing publishes straight off a state change.
CREATE TABLE IF NOT EXISTS event_outbox (
  id TEXT PRIMARY KEY,
  event_id TEXT NOT NULL UNIQUE REFERENCES events(event_id),
  global_sequence INTEGER NOT NULL,
  event_kind TEXT NOT NULL,
  topic TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  run_id TEXT,
  envelope_json TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  published_at TEXT,
  last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_event_outbox_pending ON event_outbox(state, global_sequence);

-- One row per registered outbox consumer. The NATS relay and the read-model
-- projector are independent subscribers to the same journal: giving them one
-- shared claim let whichever asked first consume a row the other then never saw.
CREATE TABLE IF NOT EXISTS outbox_consumers (
  consumer TEXT PRIMARY KEY,
  last_global_sequence INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_expires_at TEXT,
  registered_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- One row per (consumer, event): the durable, per-consumer delivery state. Rows
-- are created in the same transaction as the event itself.
CREATE TABLE IF NOT EXISTS outbox_deliveries (
  consumer TEXT NOT NULL REFERENCES outbox_consumers(consumer) ON DELETE CASCADE,
  outbox_id TEXT NOT NULL REFERENCES event_outbox(id) ON DELETE CASCADE,
  global_sequence INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  published_at TEXT,
  last_error TEXT,
  PRIMARY KEY (consumer, outbox_id)
);
CREATE INDEX IF NOT EXISTS idx_outbox_deliveries_pending
  ON outbox_deliveries(consumer, state, global_sequence);
CREATE INDEX IF NOT EXISTS idx_outbox_deliveries_outbox ON outbox_deliveries(outbox_id);

CREATE TABLE IF NOT EXISTS projector_offsets (
  name TEXT PRIMARY KEY,
  last_global_sequence INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

-- Read models ----------------------------------------------------------------
-- Derived and rebuildable: every table below can be dropped and reprojected
-- from the events table alone.
CREATE TABLE IF NOT EXISTS rm_run_summary (
  run_id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  state TEXT NOT NULL,
  event_count INTEGER NOT NULL DEFAULT 0,
  task_total INTEGER NOT NULL DEFAULT 0,
  task_completed INTEGER NOT NULL DEFAULT 0,
  agent_count INTEGER NOT NULL DEFAULT 0,
  model_calls INTEGER NOT NULL DEFAULT 0,
  tool_calls INTEGER NOT NULL DEFAULT 0,
  approvals_pending INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0,
  first_event_at TEXT,
  last_event_at TEXT,
  last_event_kind TEXT,
  last_global_sequence INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS rm_transcript (
  event_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  sequence INTEGER NOT NULL,
  global_sequence INTEGER NOT NULL,
  occurred_at TEXT NOT NULL,
  event_kind TEXT NOT NULL,
  actor_type TEXT NOT NULL,
  actor_id TEXT NOT NULL,
  agent_instance_id TEXT,
  task_id TEXT,
  summary TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rm_transcript_run ON rm_transcript(run_id, sequence);

CREATE TABLE IF NOT EXISTS rm_task_board (
  task_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  assignee_agent_instance_id TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rm_task_board_run ON rm_task_board(run_id, state);

CREATE TABLE IF NOT EXISTS rm_approval_queue (
  approval_id TEXT PRIMARY KEY,
  run_id TEXT,
  workspace_id TEXT NOT NULL,
  state TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  created_at TEXT NOT NULL,
  decided_at TEXT
);

CREATE TABLE IF NOT EXISTS rm_cost_ledger (
  run_id TEXT PRIMARY KEY,
  model_calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

-- LangGraph checkpoints ------------------------------------------------------
-- Harness-owned durable storage for the runtime graph checkpointer. The blobs
-- are serializer-tagged and opaque to the control plane.
CREATE TABLE IF NOT EXISTS graph_checkpoints (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  parent_checkpoint_id TEXT,
  run_id TEXT,
  workspace_id TEXT,
  serializer TEXT NOT NULL,
  checkpoint_b64 TEXT NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS idx_graph_checkpoints_thread ON graph_checkpoints(thread_id, checkpoint_ns, created_at DESC);

CREATE TABLE IF NOT EXISTS graph_checkpoint_writes (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  task_path TEXT NOT NULL DEFAULT '',
  idx INTEGER NOT NULL,
  channel TEXT NOT NULL,
  serializer TEXT NOT NULL,
  value_b64 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
