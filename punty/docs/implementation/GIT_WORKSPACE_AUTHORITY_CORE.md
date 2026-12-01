# Git Workspace Authority Core

This milestone makes Git repository, worktree, commit, integration, verification,
promotion, and recovery operations backend-authoritative. The Electron and browser
clients remain projection/command clients and must not invoke Git directly.

## Integration-owned SQL contract

`GitWorkspaceRepository` requires the following columns exactly. Canonical SQL uses
`?` parameters and `SqlStore` translates them for PostgreSQL. JSON columns may be
SQLite `TEXT` or PostgreSQL `JSONB`; `SqlStore.json_param` and `loads` handle both.

### `git_repositories`

| Column | Requirement |
| --- | --- |
| `id` | primary key; `repo_` ULID |
| `workspace_id` | non-null, unique, foreign key to `workspaces(id)` |
| `canonical_root` | non-null canonical selected worktree root |
| `common_git_dir` | non-null canonical common Git directory |
| `default_branch` | non-null managed branch name |
| `head_commit` | nullable full commit ID for an unborn repository |
| `remote_name` | nullable preferred remote name |
| `remote_url` | nullable credential-free/redacted URL |
| `remote_visibility` | `local`, `private`, `public`, or `unknown` |
| `trust_state` | `untrusted` or `trusted` |
| `status` | `initializing`, `active`, `blocked`, or `recovery_required` |
| `provenance_json` | non-null JSON object |
| `version` | non-null optimistic concurrency version |
| `created_at`, `updated_at` | non-null UTC timestamps |

### `git_worktrees`

| Column | Requirement |
| --- | --- |
| `id` | primary key; `worktree_` ULID |
| `repository_id`, `workspace_id` | non-null foreign keys |
| `run_id`, `agent_instance_id`, `task_id` | nullable attribution foreign keys |
| `path` | non-null globally unique canonical host path |
| `branch` | non-null; unique with `repository_id` while retained |
| `base_commit`, `current_commit` | non-null full commit IDs |
| `state` | allocating/active/locked/released/retained/missing/blocked/removed |
| `writable` | non-null boolean |
| `lease_expires_at` | nullable UTC timestamp |
| `lock_reason`, `sandbox_ref` | nullable |
| `cleanup_state` | none/eligible/retained/unmerged/repair_required/cleaned |
| `version` | non-null optimistic concurrency version |
| `created_at`, `updated_at` | non-null UTC timestamps |

Add a database constraint preventing more than one active writable worktree for the
same non-null `agent_instance_id`. Paths and branches remain reserved while work is
retained; cleanup must never bypass merge/retention policy.

### `git_integrations`

| Column | Requirement |
| --- | --- |
| `id` | primary key; `integration_` ULID |
| `repository_id`, `workspace_id` | non-null foreign keys |
| `run_id` | nullable attribution foreign key |
| `base_commit` | non-null exact base commit |
| `source_refs_json` | requested refs, resolved commits, per-source state |
| `merge_order_json` | non-null ordered exact commit IDs |
| `state` | preparing/integrating/conflicted/ready/verified/promoted/aborted/blocked |
| `conflict_refs_json` | worktree ID, progress, paths, retained/abort metadata |
| `evidence_refs_json` | immutable evidence references |
| `integrated_commit` | nullable exact candidate commit |
| `gate_result_json` | exact commit, pass/fail, checks and evidence |
| `promotion_target`, `promotion_commit` | nullable exact promotion result |
| `version` | non-null optimistic concurrency version |
| `created_at`, `updated_at` | non-null UTC timestamps |

### `git_operations`

| Column | Requirement |
| --- | --- |
| `id` | primary key; `gitop_` ULID |
| `repository_id` | non-null foreign key |
| `worktree_id`, `integration_id` | nullable correlation foreign keys |
| `operation` | non-null fixed operation name |
| `state` | running/completed/failed/recovery_required |
| `idempotency_key` | non-null globally unique key |
| `request_json`, `result_json` | non-null canonical JSON objects |
| `error` | nullable bounded diagnostic without credentials |
| `created_at`, `updated_at` | non-null UTC timestamps |

Do not cascade-delete worktrees, integrations, or operations. Authority records and
unmerged filesystem state are evidence and require explicit retention decisions.

## Closed event vocabulary seam

The service emits only these reserved kinds:

- `git.repository_initialized`
- `git.repository_imported`
- `git.remote_configured`
- `git.branch_deleted`
- `git.branch_retained`
- `git.worktree_allocated`
- `git.worktree_locked`
- `git.worktree_unlocked`
- `git.worktree_moved`
- `git.worktree_released`
- `git.worktree_removed`
- `git.worktree_repaired`
- `git.worktree_pruned`
- `git.commit_created`
- `git.integration_started`
- `git.integration_conflicted`
- `git.integration_completed`
- `git.integration_aborted`
- `git.integration_verified`
- `git.integration_promoted`
- `git.operation_recovered`

Every payload carries `repository_id` and the relevant `worktree_id` or
`integration_id`. Run/task/agent correlation is also copied into the canonical event
envelope. The migration/foundation branch must add these names before composing the
real `EventJournal`; the focused service tests use a recording sink.

## Composition seams

- `GitWorkspaceService` needs `SqlStore`, `WorkspaceManager`, an external
  `worktree_root`, and the canonical event journal.
- `PrivateRemoteProvider` owns hosted-provider credentials and network calls. Its
  result contains metadata/evidence only and must report `private` visibility.
- `ExactCommitVerifier` runs the configured full gate against one immutable checkout.
  The default provider and verifier fail closed.
- The API currently composes the fail-closed defaults at
  `settings.data_dir / "worktrees"`. Final application composition should inject a
  configured external state root, provider, and verifier without changing route or
  service contracts.
- Startup must call `recover(repository_id, system_actor)` for active repositories
  before scheduling agents. Recovery reports orphan paths, reconciles durable records,
  and marks interrupted operations for exact repair; it never implicitly prunes or deletes.
- Agent allocation should call `allocate_worktree` only after run/task/agent identity
  exists, then place the returned worktree ID in the execution envelope and mount the
  returned path read-write or read-only according to `writable`.
- Sandbox composition must mount only working files. Never mount `common_git_dir`, a
  credential helper, provider token, or host SSH configuration.

## Fixed command and retention posture

The service uses argv arrays exclusively. Repository configuration, linked-worktree
pointers, common-directory ownership, backlinks, in-tree attributes, hooks, filters,
merge drivers, editors, external diff, credential prompts, SSH execution, fsmonitor,
submodule recursion, and alternate object stores are disabled or refused.

Main promotion is role-gated, requires a clean primary worktree on the configured
default branch, requires a successfully gated exact commit, rechecks the integration
HEAD immediately before fast-forward, and verifies the resulting main HEAD. Abort and
release are logical retention operations and never invoke cleanup.

Explicit lifecycle commands remain backend contracts rather than raw Git surfaces:

- unlock renews a lease only for an exact locked worktree with no unmerged paths;
- move accepts only a locked or retained, unmounted worktree with no live lease, moves
  it inside the managed state root, verifies its common-directory/branch identity, and
  relocks it before changing the durable path;
- repair accepts only a missing/blocked repair record and an operator-verified candidate
  under the managed root, runs fixed `git worktree repair` argv, then retains and locks
  the repaired worktree rather than silently reactivating it;
- remove accepts only a released/retained linked worktree with no lease or sandbox,
  exact clean HEAD, no unmerged/dirty state, no integration binding, no material
  `Punty-Evidence` trailer, and ancestry already reachable from protected main;
- removal retains the branch and immutable worktree record by default. A separate
  exact-commit cleanup command may retain it again or delete only that merged ref with
  compare-and-delete semantics; protected main, changed, unmerged, or evidence-bearing
  refs are never deleted;
- prune is repository-global in Git, so the service invokes it only when every prunable
  metadata entry maps to an exact terminal `removed` record. Any unknown or repairable
  entry makes the entire prune a retention-only result.

All lifecycle mutations require an ACTIVE+TRUSTED workspace, an authorized actor,
optimistic expected versions, durable idempotency keys/operation intents, and the
repository-scoped serialization lock. No cleanup command uses force, reset, clean, or shell strings,
and repository-controlled hooks/configuration remain disabled.

## Contract validation

`scripts/validate-contracts.py` automatically syntax-checks every
`schemas/*.schema.json`, including `workspace-git-policy.schema.json`. The example is
validated, including adversarial secure-default rejection, by
`tests/test_git_workspace_service.py::test_workspace_git_policy_example_is_strictly_valid`.
