# 08 — API and Event Contracts

## 1. API principles

- versioned under `/api/v1`;
- Pydantic request schemas and generated OpenAPI;
- command/query separation where lifecycle semantics require it;
- optional idempotency key on run creation and durable compare-and-set boundaries for
  scheduler dispatch;
- correlation/causation IDs on canonical runtime events;
- optimistic concurrency inside authority-store mutations;
- typed problem details;
- no raw provider secrets in API responses or events;
- UTC timestamps;
- stable typed IDs.

The generated, implementation-authoritative snapshot is
[`../implementation/openapi.json`](../implementation/openapi.json). Regenerate it with
`make openapi`; this section is a human-readable map of that surface.

## 2. Implemented endpoints

### Workspaces
- `POST /api/v1/workspaces`
- `GET /api/v1/workspaces`
- `GET /api/v1/workspaces/{workspace_id}`
- `PATCH /api/v1/workspaces/{workspace_id}`
- `GET /api/v1/workspaces/{workspace_id}/files`
- `GET /api/v1/workspaces/{workspace_id}/files/page`
- `GET|PUT|DELETE /api/v1/workspaces/{workspace_id}/file`
- `POST /api/v1/workspaces/{workspace_id}/files/upload`
- `GET /api/v1/workspaces/{workspace_id}/files/download`
- `GET /api/v1/workspaces/{workspace_id}/archive`
- `GET /api/v1/workspaces/{workspace_id}/git/status`
- `GET /api/v1/workspaces/{workspace_id}/git/diff`

The file listing walks the workspace depth-first in per-directory name order, so a page is
stable rather than an arbitrary sample. It is bounded by `limit` (default 500, maximum 5,000)
and `offset`; `GET .../files` keeps its array body and reports `X-Punty-File-Listing-Limit`,
`-Offset`, `-Count`, `-Truncated`, and `-Next-Offset`, while `GET .../files/page` returns the
same page as a typed envelope with an explicit `truncated` flag. Names containing a backslash
are refused at write, upload, and promotion time because a backslash is a path separator for
archive consumers; an export skips any such name that arrived out of band and records it in the
archive manifest instead of refusing the whole ZIP. Text reads of a non-UTF-8 file answer a
typed 415 naming the download route. Workspace file creates, updates, deletes, and uploads emit
canonical `file.changed` events.

The upload endpoint accepts a raw body plus `filename`, `target_dir`, and `overwrite` query
parameters. It streams at most 100 MiB into a same-directory temporary file before atomic
installation. Download and ZIP export allow only rooted regular files and never follow
symlinks. An archived workspace is read-only: download/export remain available, while uploads,
new runs, and schedules are refused until it is restored.

Git status and diff are operator-authenticated, read-only projections over the persisted
workspace root. A directory without a `.git` repository returns a typed `repository: false`
response rather than an error. Status returns a parsed porcelain-v2 branch and entry model;
diff accepts only bounded `staged`, `path`, and `context_lines` query parameters. The service
constructs fixed Git argv internally, pins the exact Git directory/work tree, disables optional
locks, hooks, fsmonitor, pagers, external diff, text conversion, submodule recursion, interactive
credentials, global/system configuration, and ambient network transports. Repository config and
attributes with command-capable includes, filters, diffs, alternate object stores, or linked
metadata are refused before invocation. Reads have a 10-second deadline, status is bounded to
10,000 entries / 2 MB, and diff returns at most 2 MB with an explicit `truncated` flag. Archived
workspaces retain both projections, matching file download/export semantics.

### Runs
- `POST /api/v1/workspaces/{workspace_id}/runs`
- `GET /api/v1/workspaces/{workspace_id}/runs`
- `GET /api/v1/runs`
- `GET /api/v1/runs/{run_id}`
- `PATCH /api/v1/runs/{run_id}`
- `POST /api/v1/runs/{run_id}/messages`
- `POST /api/v1/runs/{run_id}/cancel`
- run-scoped events, event snapshots, chain verification, contexts, executions, agents, teams,
  tasks, and agent-message queries

`POST .../messages` accepts `content`, `mode`, optional `addressed_agent_id`, optional
`model_profile_override`, and optional `reasoning_effort`. A null/omitted effort means the
provider-native default. A non-null effort is accepted only when the selected model route
advertises that exact native value; the API does not implement prompt-based synthetic effort.

### Tasks
- `GET /api/v1/runs/{run_id}/tasks`
- `POST /api/v1/runs/{run_id}/tasks`
- `PATCH /api/v1/tasks/{task_id}`
- `DELETE /api/v1/tasks/{task_id}`

The governed tools use the same durable records. `task.list` is the dedicated read-only board
query for eligible plan/review turns. `task.manage` retains strict `list`, `create`, and
`update_state` actions during execute turns; arbitrary action names fail schema validation
before execution.

### Agents and teams
- `GET|POST /api/v1/agent-definitions`
- `GET|PUT|DELETE /api/v1/agent-definitions/{definition_id}`
- `GET /api/v1/runs/{run_id}/agents`
- `GET /api/v1/runs/{run_id}/teams`
- `POST /api/v1/agent-messages`
- `GET /api/v1/runs/{run_id}/agent-messages`

Agent definitions are versioned records even though the management endpoint is expressed as
`PUT`. During a root execute turn, strict `agent.spawn` tool calls create real run-scoped,
least-authority leaf instances through the Agent Factory. Same-round calls execute within the
parent's parallel-child limit; completed results become causal tool messages before supervisor
synthesis. Discuss exposes no tools, plan/review expose only granted read-only tools, and an
addressed child never receives `agent.spawn`. Delegated children permit no network access and
at most workspace writes. An unexpected approval-required child call fails explicitly and
must be retried from a new operator turn because this execution slice cannot resume a child
across the approval boundary. Model prose alone is never projected as a child.

### Schedules
- `GET|POST /api/v1/workspaces/{workspace_id}/schedules`
- `GET|PATCH|DELETE /api/v1/schedules/{schedule_id}`
- `POST /api/v1/schedules/{schedule_id}/enable`
- `POST /api/v1/schedules/{schedule_id}/disable`
- `POST /api/v1/schedules/{schedule_id}/run-now`

Supported recurrence kinds are one-time absolute instants, bounded minute/hour/day intervals,
and daily wall-clock times with an IANA timezone. A schedule pins an exact agent definition,
model profile, optional exact model route, interaction mode, prompt, and per-run budget.

### Approvals
- `GET /api/v1/approvals?state=pending`
- `GET /api/v1/approvals/{id}`
- `POST /api/v1/approvals/{id}/decision`

### Models/tools
- `GET /api/v1/model-providers`
- `GET /api/v1/model-providers/{provider_name}/models`
- `GET|POST /api/v1/models`
- `PATCH|DELETE /api/v1/models/{provider}/{model}`
- `POST /api/v1/models/{provider}/{model}/refresh`
- `GET /api/v1/models/health`
- `GET /api/v1/models/leases`
- `GET /api/v1/tools`
- `PATCH /api/v1/tools/{tool_name}`
- `GET|POST /api/v1/tool-packs`
- `GET|PATCH|DELETE /api/v1/tool-packs/{package_id}`
- `POST /api/v1/tool-packs/{package_id}/health`
- `GET|POST /api/v1/tool-connections`
- `GET|PATCH|DELETE /api/v1/tool-connections/{connection_id}`
- `POST /api/v1/tool-connections/{connection_id}/secrets`
- `DELETE /api/v1/tool-connections/{connection_id}/secrets/{name}`
- `POST /api/v1/tool-connections/{connection_id}/test`
- `GET /api/v1/tool-connection-presets`
- `GET|POST /api/v1/mcp-servers`
- `GET|PATCH|DELETE /api/v1/mcp-servers/{server_id}`
- `POST /api/v1/mcp-servers/{server_id}/discover`
- `POST /api/v1/tools/{tool_name}/test`
- `GET /api/v1/tool-calls`

Provider credentials are server environment configuration, not model-catalog fields. The
catalog carries route-specific capability and reasoning metadata; registration cannot assert
server-owned locality or unsupported reasoning levels.

Tool connections expose public route/allowlist configuration and only the names of declared and
configured secret fields, never values. Secret writes replace AES-GCM ciphertext and per-field
DELETE permanently clears it. Host and port allowlists are explicit. Dry-run tool tests validate
schema, handler, provider, independent authority, scopes, reviewed route, configured secret
references, and a side-effect-free adapter plan without decrypting or executing. External writes
create durable approvals and invocation/continuation records and do not execute before approval.
Resume revalidates current authority. A write that may have started before failure or lease
expiry becomes terminally indeterminate and is never automatically replayed; the contract does
not promise strict exactly-once effects across an external provider and runtime event commits.
MCP discovery lists candidates but publishes only explicitly allowed, authority-classified,
version-pinned tools; an empty allowlist is deny-all.

### Context/memory
- `GET /api/v1/runs/{run_id}/contexts`
- `GET /api/v1/contexts/{context_id}`
- `GET|POST /api/v1/workspaces/{workspace_id}/memory`
- `PUT|DELETE /api/v1/memory/{memory_id}`
- `POST /api/v1/workspaces/{workspace_id}/memory/search`

### Artifacts and interactive state
- `GET|POST /api/v1/workspaces/{workspace_id}/artifacts`
- `GET /api/v1/artifacts/{artifact_id}`
- `GET /api/v1/artifacts/{artifact_id}/download`
- `GET /api/v1/artifacts/{artifact_id}/preview`
- `GET|POST /api/v1/artifacts/{artifact_id}/state`
- `POST /api/v1/artifacts/{artifact_id}/state/commit`

Artifact bytes are content-addressed and verified, not merely hashed at creation. A blob is
installed atomically, deduplication re-hashes the pre-existing blob before adopting it, and
every read (download, preview, widget manifest, interactive state) verifies recorded size and
digest. A mismatch is a typed `artifact_integrity_failed` problem response, never bytes. Blobs
within 64 MiB are verified before the response begins; larger blobs are verified incrementally
while streaming and the transfer is aborted on mismatch.

## 3. Streaming endpoints

### SSE
`GET /api/v1/runs/{run_id}/events`

Supports:

- `Last-Event-ID`;
- event filters;
- heartbeat;
- canonical and ephemeral stream parts;
- reconnect.

### Snapshots and chain verification

- `GET /api/v1/runs/{run_id}/events/snapshot`
- `GET /api/v1/workspaces/{workspace_id}/events/snapshot`
- `GET /api/v1/runs/{run_id}/event-chain/verify`
- `GET /api/v1/workspaces/{workspace_id}/event-chain/verify`

Snapshots accept a bounded `limit` (1..1000, default 1000) alongside the cursor
(`after_sequence` for a run, `after_global_sequence` for a workspace; both reject
negatives). The body remains a bare JSON array; pagination state travels in headers so
truncation is never silent:

| Header | Meaning |
|---|---|
| `X-Snapshot-Limit` | the effective page size |
| `X-Snapshot-Count` | rows in this response |
| `X-Snapshot-Has-More` | `true` when the journal continues past this page |
| `X-Snapshot-Next-Cursor` | cursor value to resume from |

`/api/v1/system/event-contract` advertises the parameter and header names, so a client
discovers them instead of hard-coding them.

A run id or workspace id that does not exist is `404`, never an empty-but-valid chain.

Events are hash-chained per run when `run_id` is set and per workspace when it is null,
so the two chains are verified independently by the two verify endpoints. The workspace
verifier covers only the runless chain.

### WebSocket PTY
PTY WebSocket transport is a planned interface, not part of the current OpenAPI surface.
The current Terminal view projects recorded execution output; it does not claim an interactive
host shell.

The eventual PTY protocol is expected to carry:

- input bytes;
- resize;
- signal;
- output bytes;
- exit;
- error.

## 4. Command envelope

```json
{
  "command_id": "cmd_...",
  "command_type": "run.send_message",
  "workspace_id": "ws_...",
  "run_id": "run_...",
  "actor": {"type": "operator", "id": "user_local"},
  "idempotency_key": "...",
  "expected_version": 12,
  "correlation_id": "corr_...",
  "payload": {}
}
```

## 5. Event envelope

```json
{
  "event_id": "evt_...",
  "event_kind": "agent.instance_started",
  "event_version": 1,
  "sequence": 184,
  "occurred_at": "2026-08-07T00:00:00Z",
  "workspace_id": "ws_...",
  "run_id": "run_...",
  "turn_id": "turn_...",
  "task_id": "task_...",
  "agent_instance_id": "agentinst_...",
  "aggregate": {"type": "agent_instance", "id": "agentinst_..."},
  "actor": {"type": "system", "id": "agent_factory"},
  "correlation_id": "corr_...",
  "causation_id": "evt_...",
  "payload": {},
  "metadata": {
    "trace_id": "...",
    "schema_version": 1
  }
}
```

`correlation_id` groups; `causation_id` traverses. `causation_id` is either `null` — the
event begins a causal chain — or the `evt_` id of the event that caused this one. It is
never an aggregate id (`msg_`, `toolcall_`, `approval_`, `modelreq_`): such a value is a
dangling reference that resolves to nothing in the journal. Producers holding only an
aggregate reference put it in the payload and pass the `evt_` id of the event that
recorded it. This is validated at append time and cannot be stored otherwise.

`run.started` is emitted exactly once, on the `created -> running` transition.
Re-entering `running` — a later turn, or a resumption from a checkpoint — is
`run.resumed`. Run start time, run count, and run duration are computed from
`run.started`; emitting it per turn corrupts all three.

## 6. Event vocabulary

### Workspace/session/run
- workspace.created/updated/archived
- session.created/resumed
- run.created/started/interrupted/resumed/completed/failed/cancel_requested/cancelled/forked
- turn.started/completed

### Tasks/plans
- plan.created/updated
- task.created/queued/assigned/started/blocked/completed/failed/cancelled/removed

### Agents/teams
- agent.definition_created/version_created/promoted/deprecated
- agent.proposed/validated/rejected
- agent.instance_created/started/waiting/completed/failed/cancelled/expired
- team.instance_created/member_added/member_removed/completed
- agent.message_sent/delivered/failed

### Graph/checkpoints
- graph.compiled
- graph.node_started/node_completed/node_failed
- checkpoint.created/restored
- graph.interrupted/resumed/forked

### Models
See model specification.

### Tools/execution
- tool.requested/authorized/denied/approval_required
- execution.queued/started/progress/completed/failed/cancel_requested/cancelled/expired
- sandbox.created/destroyed
- file.changed
- artifact.created/promoted

### Approvals/policy
- approval.requested/decided/expired
- policy.evaluated
- capability.grant_computed
- secret.lease_issued/revoked

### Context/memory
- context.manifest_created
- knowledge.ingestion_started/completed/failed
- memory.candidate_created/approved/rejected/version_created/deleted

### System
- worker.registered/heartbeat_lost/recovered
- provider.health_changed
- system.degraded/recovered

## 7. Versioning

- Event kinds are never renamed or reused.
- Payloads have explicit schema versions.
- Readers must tolerate additive fields.
- Breaking changes create a new event version.
- Historical definitions/manifests are immutable.

## 8. Typed IDs

Use prefixed sortable opaque IDs, for example:

- `ws_`
- `sess_`
- `run_`
- `turn_`
- `task_`
- `agentdef_`
- `agentinst_`
- `teamdef_`
- `teaminst_`
- `graph_`
- `thread_`
- `chk_`
- `modelreq_`
- `toolcall_`
- `exec_`
- `approval_`
- `artifact_`
- `mem_`
- `evt_`

Implement one shared ID package and do not pass bare strings internally.
