# Skills SQL integration contract

The Skills repository deliberately does not create or migrate tables. Integration must
create the following columns with the live migration system. `TEXT` below may be
`VARCHAR`/`TIMESTAMPTZ` and JSON columns may be native `JSONB` on PostgreSQL; values must
remain readable through `SqlStore.loads` semantics.

```sql
CREATE TABLE skill_definitions (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('system','user','workspace','run')),
  workspace_id TEXT NULL REFERENCES workspaces(id),
  owner TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('draft','enabled','disabled','deprecated')),
  version INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX uq_skill_definition_identity
  ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name);

CREATE TABLE skill_versions (
  id TEXT PRIMARY KEY,
  skill_id TEXT NOT NULL REFERENCES skill_definitions(id) ON DELETE RESTRICT,
  semantic_version TEXT NOT NULL,
  command TEXT NOT NULL,
  aliases_json TEXT NOT NULL,
  execution_mode TEXT NOT NULL CHECK (execution_mode IN ('inline','delegate','workflow')),
  manifest_json TEXT NOT NULL,
  compiled_manifest_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  provenance_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(skill_id, semantic_version)
);

CREATE TABLE skill_invocations (
  id TEXT PRIMARY KEY,
  skill_id TEXT NOT NULL REFERENCES skill_definitions(id) ON DELETE RESTRICT,
  skill_version_id TEXT NOT NULL REFERENCES skill_versions(id) ON DELETE RESTRICT,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  run_id TEXT NULL REFERENCES runs(id),
  agent_instance_id TEXT NULL REFERENCES agent_instances(id),
  state TEXT NOT NULL,
  arguments_json TEXT NOT NULL,
  result_json TEXT NULL,
  effective_capabilities_json TEXT NOT NULL,
  approval_id TEXT NULL REFERENCES approvals(id),
  error TEXT NULL,
  correlation_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE skill_evaluations (
  id TEXT PRIMARY KEY,
  skill_version_id TEXT NOT NULL REFERENCES skill_versions(id) ON DELETE RESTRICT,
  status TEXT NOT NULL CHECK (status IN ('running','passed','failed')),
  result_json TEXT NOT NULL,
  evidence_refs_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
```

The four table/column sets above match the agreed M1 contract exactly. The identity index
is additionally required for race-safe scope resolution. No mutable field exists on
`skill_versions`; a changed package must insert a distinct semantic version. Foreign-key
`RESTRICT` is required so historical invocations/evaluations keep their exact version.

Integration must also register these lowercase dotted event kinds in the closed live
vocabulary:

```text
skill.definition_created
skill.version_created
skill.enabled
skill.disabled
skill.deprecated
skill.deleted
skill.resolution_requested
skill.resolved
skill.resolution_failed
skill.invocation_requested
skill.invocation_resolved
skill.invocation_validated
skill.invocation_authorized
skill.invocation_approval_required
skill.invocation_denied
skill.invocation_context_built
skill.invocation_started
skill.invocation_completed
skill.invocation_failed
skill.invocation_cancelled
skill.invocation_timed_out
skill.evaluation_completed
```

The lifecycle-specific additions beyond the continuation document's short list are
required by its separate rule that every invocation state transition emit a canonical
event. All entity IDs, exact definition/version numbers, trust decisions, policy results,
and evidence references are carried in event payloads until the shared event envelope is
extended with first-class Skills identifiers.
