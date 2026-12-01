# 03 — Git-Native Workspace and Worktree Specification

## 1. Objective

Every Agent Harness workspace is backed by a Git repository so that agent work is attributable, isolated, reviewable, reversible and promotable.

Git is part of the workspace authority model, not merely a shell tool exposed to agents.

## 2. Privacy posture

### Local default

A newly selected workspace becomes a local Git repository if it is not already one. A local repository has no remote and is private to the machine/user account.

### Remote posture

Adding a remote is explicit. The UI must show the destination and visibility before creation.

If the operator asks the Harness to create a hosted repository, visibility defaults to **private**. Never create a public repository implicitly.

Remote credentials remain in the host credential helper/secrets service and are not mounted into agent sandboxes.

## 3. Workspace initialization

### Empty/new directory

1. validate and trust the path;
2. create workspace record;
3. `git init --initial-branch=main`;
4. write approved `.gitignore` and Harness metadata outside tracked content where possible;
5. create initial commit when policy permits;
6. record repository identity and HEAD;
7. emit events.

### Existing directory without Git

1. trust and scan path;
2. show initialization plan and ignored/generated files;
3. operator confirms;
4. initialize and baseline commit;
5. preserve all existing files.

### Existing repository

1. validate repository root and linked-worktree state;
2. detect branch, remotes, dirty state and submodules;
3. never rewrite history or replace remote configuration automatically;
4. register repository with its current identity.

### Existing linked worktree

Resolve the common Git directory and repository identity. Do not initialize a nested repository.

## 4. Main worktree ownership

The primary/main worktree is reserved for:

- operator work;
- integration owner;
- final promotion/merge;
- emergency repair.

Agents cannot receive a writable mount to the main worktree by default.

## 5. Agent worktrees

Each writable agent task receives:

- one dedicated branch;
- one linked worktree;
- one worktree record and lease;
- one sandbox mount scoped to that worktree;
- task/run/agent attribution.

Recommended branch names:

```text
ah/run/<run-short>/<agent-short>/<task-slug>
ah/integration/<run-short>
ah/review/<run-short>/<reviewer-short>
```

Recommended worktree root:

```text
$XDG_STATE_HOME/agent-harness/worktrees/<workspace-id>/<run-id>/<agent-instance-id>/
```

Keeping linked worktrees outside the project root avoids recursive indexing, accidental commits of worktrees and confusing workspace traversal.

## 6. Read-only reviewers

A reviewer that does not need to modify files receives:

- a read-only snapshot or read-only worktree mount;
- `git diff`/inspection tools;
- no commit or push capability.

## 7. Commit policy

Agents commit only to their assigned branch.

Commit metadata includes trailers:

```text
Harness-Run: <run_id>
Harness-Agent: <agent_instance_id>
Harness-Task: <task_id>
Harness-Worktree: <worktree_id>
Harness-Evidence: <artifact_or_event_ref>
```

The Git service records exact parent and resulting commit IDs.

## 8. Integration and promotion

1. specialist branches complete with evidence;
2. integration owner creates/updates `ah/integration/<run-short>` from the exact base;
3. branches are merged or cherry-picked in declared order;
4. conflicts are resolved in the integration worktree;
5. full gates run against the exact integration commit;
6. security/review approval is recorded;
7. operator/integrator promotes the exact commit to main;
8. optional push uses the Git broker and private remote policy;
9. cleanup occurs only after retention policy.

Agents never directly merge to main.

## 9. Git Workspace Service

Required responsibilities:

- initialize/import repository;
- inspect status/branch/remotes;
- create/list/lock/unlock/move/remove/prune/repair linked worktrees;
- create/delete branches under policy;
- stage/commit with trailers;
- diff/log/show;
- create integration branch;
- integrate declared branches;
- detect and report conflicts;
- run exact-commit promotion gate;
- create/bind private remote through provider adapter;
- push/fetch through host credential broker;
- maintain leases and cleanup.

Do not implement these as arbitrary shell strings. Use argument arrays and structured results.

## 10. Data model

### Repository

- `repository_id`;
- `workspace_id`;
- canonical root;
- common Git directory;
- default branch;
- current HEAD;
- remote metadata and visibility;
- trust/status;
- creation/import provenance.

### Worktree

- `worktree_id`;
- repository/workspace/run/agent/task IDs;
- path;
- branch;
- base commit;
- current commit;
- lifecycle state;
- writable/read-only;
- lease/TTL;
- lock reason;
- sandbox refs;
- cleanup state.

### Integration record

- base commit;
- source branches/commits;
- merge order;
- conflict/evidence refs;
- exact integrated commit;
- gate result;
- promotion target/result.

## 11. API and events

Required capabilities:

```text
POST /workspaces/{id}/git/initialize
GET  /workspaces/{id}/git/status
POST /workspaces/{id}/git/remotes
POST /workspaces/{id}/worktrees
GET  /workspaces/{id}/worktrees
POST /worktrees/{id}/commit
POST /worktrees/{id}/lock
POST /worktrees/{id}/release
POST /workspaces/{id}/integrations
POST /integrations/{id}/verify
POST /integrations/{id}/promote
POST /workspaces/{id}/git/fetch
POST /workspaces/{id}/git/push
```

Canonical events cover repository initialization/import, remote changes, branch/worktree lifecycle, commit, conflict, integration, gate, promotion, push and cleanup.

## 12. UI

Workspace panel shows:

- repository root;
- private/local/remote status;
- branch and upstream;
- ahead/behind and dirty state;
- main/operator worktree;
- agent worktrees;
- integration branch;
- worktree status and lease;
- diff/inspect/open actions;
- remote visibility.

A dedicated larger Git/worktree widget can replace the compact strip when deeper operations are needed.

## 13. Security

- Validate paths after symlink resolution.
- Worktrees are mounted to sandboxes by ID, not arbitrary agent paths.
- No agent receives `.git` credential data.
- Network/push is approval-gated.
- Project Git hooks are disabled or trust-gated; Harness hooks are separate from Git executable hooks.
- Main branch protection is enforced by the Git service and capability policy, not only convention.
- Cleanup must not delete unmerged work; preserve and report orphaned branches/worktrees.

## 14. Tests

- new/existing/non-Git/linked-worktree initialization;
- local-only privacy;
- private remote creation adapter;
- symlink/path escape;
- one writable worktree per agent;
- main-worktree write denial;
- branch naming/collision;
- commit trailers and attribution;
- conflict preservation;
- exact-commit integration and promotion;
- restart/recovery and repair;
- worktree lock/prune/cleanup;
- credential isolation;
- concurrent agents.
