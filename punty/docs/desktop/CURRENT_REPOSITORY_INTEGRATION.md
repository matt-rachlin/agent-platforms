# Current Repository Integration Audit

Status: authoritative integration audit, updated after the desktop vertical slice  
Audited and updated: 2026-08-10  
Git base observed: `38f07d10ecb1` on branch `integration`  
Working tree: intentionally dirty; the live files, including uncommitted additions, were treated as authoritative.

## 1. Integration decision

The Python Punty remains the only control plane. The Rust desktop must be a typed command/query client plus local projection and presentation layers. It must not reproduce run, task, agent, model-routing, approval, tool-grant, execution, context, memory, schedule, or event-journal behavior.

The live backend is substantially more capable than the baseline in `punty_rust_desktop_handoff/docs/04_BACKEND_INTEGRATION.md`. It provides the data and commands for the first workspace/run/transcript/task/agent/approval/model/artifact/schedule/tool/knowledge-base vertical slice. The generated OpenAPI now contains 78 paths and 110 operations. Contract description remains a major blocker to a generated production client because many route return types are still `Any` and therefore produce empty or title-only success schemas.

Use the REST and canonical SSE interfaces. Keep all GPUI-facing code above a `PuntyApi`/event-service boundary. Do not generate the domain client directly from the current OpenAPI until the response annotations and SSE media declaration are repaired.

## 2. Evidence inspected

The audit is based on the live implementation, not the older prose specifications:

- API composition and security: `src/punty/api/app.py`, `api/auth.py`, `api/sse.py`, and `api/routers/*.py`
- Pydantic domain shapes: `src/punty/domain.py`, `events/models.py`, `context/models.py`, `execution/models.py`, `models/base.py`, `scheduling/models.py`, and `tools/models.py`
- closed event vocabulary: `schemas/event-vocabulary.json`
- generated contract: `docs/implementation/openapi.json`
- persistence/read projections: `src/punty/store/base.py` and `store/projector.py`
- web behavior: `apps/web/src/App.tsx`, `types.ts`, `lib/api.ts`, `lib/auth.ts`, and the components under `apps/web/src/components/`
- integration evidence: `tests/test_api.py`, `test_operator_auth.py`, `test_events.py`, `test_projector.py`, `test_workspace_file_api.py`, `test_interactive_artifacts.py`, `test_scheduling.py`, `test_reasoning_controls.py`, `test_task_deletion.py`, and `test_tool_platform.py`

Checks run during this audit:

```text
PYTHONPATH=src PUNTY_AUTH_REQUIRED=false .venv/bin/python scripts/export-openapi.py --check
  OpenAPI snapshot is current

PYTHONPATH=src .venv/bin/python scripts/validate-contracts.py
  validated 14 JSON schemas, 5 examples, 188 runtime tools, and 109 event kinds

make release-gate-full
  deterministic/PostgreSQL/digest-pinned Podman phase: 374 passed, 0 skipped
  live local inference phase: 7 passed
  web: 22 tests plus TypeScript and production build passed
  Rust: format, Clippy -D warnings, workspace tests, release build passed
  desktop staged install/uninstall and metadata validation passed

The earlier `TestClient` stall was reproduced as a managed-sandbox restriction:
cross-thread socket wakeups used by AnyIO's blocking portal were denied with
`EPERM`. Running the same suite normally on the target host is green.
```

## 3. Authentication and startup discovery

### 3.1 Current authentication contract

The service is a single-operator application with two supported authentication paths:

| Operation | Contract |
|---|---|
| Discover auth | `GET /api/v1/auth/config` is public and returns `auth_required`, `token_source`, and a non-secret hint. |
| Browser login | `POST /api/v1/auth/session` with `{ "token": "..." }` exchanges the operator token for an in-memory, `HttpOnly`, `SameSite=Strict` cookie and returns a CSRF token. |
| Browser session | `GET /api/v1/auth/session`; `DELETE /api/v1/auth/session` requires the session CSRF value in `X-Punty-CSRF`. |
| Native/automation | `Authorization: Bearer <operator-token>` works for reads and mutations and does not require CSRF. |
| Health | `GET /api/v1/health` is deliberately public even when auth is enabled. |

All non-auth API routers are protected by `require_operator`. Cookie-authenticated mutations require `X-Punty-CSRF`; bearer-authenticated mutations do not. Sessions are process-local and disappear on backend restart. The generated OpenAPI advertises the bearer scheme but incorrectly marks health as requiring it and exposes `X-Punty-CSRF` on reads because the router-wide dependency is reflected mechanically.

Desktop implication: use bearer auth through the transport layer for v1 and store only through an OS keyring/secret-reference adapter. The backend has no narrow or revocable desktop service token; the operator token has full operator authority. A scoped desktop credential is desirable before remote/non-loopback operation.

### 3.2 Startup sequence supported now

1. `GET /api/v1/auth/config`.
2. Obtain the operator credential if required.
3. `GET /api/v1/health` for basic liveness and backend health facts.
4. Authenticated `GET /api/v1/system/capabilities`.
5. Authenticated `GET /api/v1/system/event-contract`; validate the API,
   envelope, vocabulary, and cursor contract before opening SSE.
6. Load workspaces, models, and agent definitions as needed.

`/system/capabilities` reports runtime mode plus feature flags for LangGraph/checkpoints, canonical events/SSE, dynamic agents, model adapters, execution backends, PostgreSQL/NATS/LanceDB, named knowledge bases, scheduler, persistent tool packs, encrypted connections, MCP, governed connectors, and resumable approvals. It also returns numeric registered/native/connector tool counts inside `features`; therefore the web type `Record<string, boolean>` is too narrow and must not be copied into Rust.

`/system/event-contract` returns the API and envelope versions, vocabulary
schema version, closed current kind set, and supported stream cursor behavior.
Per-event payload schema versions and a build identity remain unavailable.

## 4. Current endpoint map

Unless noted as public, every endpoint below is operator-protected. Errors raised through `PuntyError` or `ValueError` use an `application/problem+json` body with `title`, `status`, `detail`, `code`, `instance`, and optional `extra`. Framework validation errors still use FastAPI's normal 422 shape, so clients must currently accept both error envelopes.

### 4.1 Auth, health, and capabilities

| Methods and paths | Behavior |
|---|---|
| `GET /api/v1/auth/config` | Public authentication discovery. |
| `POST/GET/DELETE /api/v1/auth/session` | Cookie session create/read/revoke. |
| `GET /api/v1/health` | Public health, DB/backend identity, execution health, event vocabulary size, NATS, and LanceDB health. |
| `GET /api/v1/system/capabilities` | Runtime and optional-feature discovery. |
| `GET /api/v1/system/event-contract` | Versioned envelope/vocabulary and SSE cursor discovery. |
| `POST /api/v1/demo/reset` | Destructively resets demo data and reseeds it; this must be hidden outside explicit mock/demo UI. |

### 4.2 Workspaces and files

| Methods and paths | Behavior |
|---|---|
| `GET/POST /api/v1/workspaces` | List or create. Create accepts `name` and optional server-local `root_path`; the server validates it against `PUNTY_WORKSPACE_ALLOWED_ROOTS`. |
| `GET/PATCH /api/v1/workspaces/{workspace_id}` | Fetch, rename, archive, or restore through `state`. There is no hard-delete operation. |
| `GET /api/v1/workspaces/{workspace_id}/files?path=...` | Recursively lists from `path`, capped internally at 500 entries. Returns path/kind/size/mtime only. It is not a lazy one-directory page and returns no cursor/truncation flag. |
| `GET /api/v1/workspaces/{workspace_id}/file?path=...` | Reads one UTF-8 regular file, at most 2 MB. |
| `PUT /api/v1/workspaces/{workspace_id}/file` | Atomically creates/replaces one UTF-8 file (`path`, `content`), at most 2 MB. Parent directories are created. |
| `DELETE /api/v1/workspaces/{workspace_id}/file?path=...` | Deletes one regular file. No directory delete or rename endpoint exists. |
| `POST /api/v1/workspaces/{workspace_id}/files/upload?filename=...&target_dir=...&overwrite=...` | Streams a raw body into one file, at most 100 MB. This is not multipart. |
| `GET /api/v1/workspaces/{workspace_id}/files/download?path=...` | Streams one file with download headers. |
| `GET /api/v1/workspaces/{workspace_id}/archive` | Builds and downloads a ZIP, excluding common dependency/VCS directories, capped at 10,000 files/500 MB. The name means export, not state transition. Exclusions and skipped entries are reported in `X-Punty-Archive-*` headers and a JSON manifest in the ZIP comment. |
| `GET /api/v1/workspaces/{workspace_id}/git/status` | Returns a typed repository/branch/porcelain-v2 entry projection, capped at 10,000 entries and 2 MB. A non-repository is represented with `repository: false`. |
| `GET /api/v1/workspaces/{workspace_id}/git/diff?staged=...&path=...&context_lines=...` | Returns a fixed-command, path-authorized diff capped at 2 MB with explicit truncation. |

Archived workspaces remain readable/exportable, including Git status/diff, but reject file writes, new runs, and new schedules. Symlinks are shown but not followed for file operations. The file listing is deterministic (per-directory name order, depth-first) and paginated: `limit`/`offset` query parameters, `X-Punty-File-Listing-*` truncation headers on `GET .../files`, and the typed envelope `GET .../files/page` (`entries`, `limit`, `offset`, `truncated`, `next_offset`). Operator create/update/delete/upload emit canonical `file.changed` events. Missing today: directory mutation, rename, conditional writes/ETags, search, and file-change watch.

### 4.3 Runs, turns, events, and projections

| Methods and paths | Behavior |
|---|---|
| `GET /api/v1/runs?workspace_id=...` | Lists all runs or filters by workspace. |
| `GET /api/v1/workspaces/{workspace_id}/runs` | Lists that workspace's runs. |
| `POST /api/v1/workspaces/{workspace_id}/runs` | Creates a run; accepts `Idempotency-Key`. Body supports title, initial message, root agent/definition, model profile, and budget. |
| `GET /api/v1/runs/{run_id}` | Fetches one run. |
| `PATCH /api/v1/runs/{run_id}` | Changes durable run `model_profile` and optional exact `model_selection`, validated against enabled/healthy catalog routes. It cannot rename/archive/pin a run. |
| `POST /api/v1/runs/{run_id}/messages` | Queues `{content, mode, addressed_agent_id, model_profile_override, reasoning_effort}` and returns a typed `{accepted, run_id, queued_at}` receipt with 202. `Idempotency-Key` makes same-body transport retries return the original receipt and rejects key reuse with a different body. |
| `POST /api/v1/runs/{run_id}/cancel` | Requests cooperative cancellation and returns the run. |
| `GET /api/v1/runs/{run_id}/events/snapshot?after_sequence=...` | Returns up to 1,000 canonical events after a per-run sequence. Page repeatedly until fewer than 1,000. |
| `GET /api/v1/runs/{run_id}/events?after_sequence=...&kinds=a,b` | Infinite SSE stream. See section 6. |
| `GET /api/v1/runs/{run_id}/event-chain/verify` | Returns hash-chain validity, failed event ID, and latest sequence. |
| `GET /api/v1/runs/{run_id}/contexts` and `GET /api/v1/contexts/{context_id}` | Lists/fetches exact model context manifests. |
| `GET /api/v1/runs/{run_id}/executions` | Returns persisted execution jobs with envelope and terminal result/output when available. No single-job or live-log endpoint is public. |

Conversation mapping for desktop v1: **one run is one conversation**. The React UI labels workspace runs as conversations and creates a new run for a new conversation. There is no separate conversation/thread resource, no canonical message-list endpoint, and no rename, pin, archive, search, fork, or conversation summary API. Keep a `ConversationRef` abstraction in the desktop so this mapping can change later.

### 4.4 Tasks, agents, teams, and agent messaging

| Methods and paths | Behavior |
|---|---|
| `GET/POST /api/v1/runs/{run_id}/tasks` | Lists or creates tasks. Create currently accepts an untyped object with title, description, state, and optional run-local assignee. |
| `PATCH /api/v1/tasks/{task_id}` | Changes title, description, lifecycle state, and assignment. |
| `DELETE /api/v1/tasks/{task_id}` | Removes terminal or safe unassigned queued tasks and appends a durable `task.removed` tombstone. |
| `GET /api/v1/runs/{run_id}/agents` | Lists runtime agent instances. |
| `GET /api/v1/runs/{run_id}/teams` | Lists runtime team instances, topology, root, members, and stored definition. |
| `GET /api/v1/runs/{run_id}/agent-messages?recipient_agent_instance_id=...` | Lists durable inter-agent messages, optionally by recipient. |
| `POST /api/v1/agent-messages` | Sends a typed request/reply/delegate/inform/challenge/review/handoff/broadcast/final message. This is principally a runtime/control surface, not the operator chat command. |

There is no get-agent-instance endpoint, current-activity summary, pause/resume/cancel-agent command, task dependency/block-reason/evidence resource, task conditional-update version, or dedicated topology projection. Parent IDs, teams, and agent-message edges are enough to render an initial topology read model without inventing authoritative relationships.

### 4.5 Agent definitions

| Methods and paths | Behavior |
|---|---|
| `GET/POST /api/v1/agent-definitions` | List or create schema-validated definitions. Model override and capability references are validated server-side. |
| `GET/PUT/DELETE /api/v1/agent-definitions/{definition_id}` | Fetch, replace, or retire. PUT cannot change `name`; DELETE sets status `retired` rather than deleting history. |

Clone can be implemented as GET plus POST with a new name/ID; edit remains a complete schema-aware PUT. There are no dedicated clone/export/import, validation-only, version-history/diff, promote/deprecate, or hard-delete endpoints. Status changes can be expressed through PUT where schema rules allow, but availability is not a separate resource.

### 4.6 Models and inference controls

| Methods and paths | Behavior |
|---|---|
| `GET /api/v1/models` | Catalog entries: provider/model, profiles, capabilities, context, locality, enabled/health, priority, costs, metadata. |
| `GET /api/v1/model-providers` | Provider adapters and credential/configuration facts without secrets. |
| `GET /api/v1/model-providers/{provider_name}/models` | Live provider discovery. It can perform network calls and return provider-specific partial capability facts. |
| `POST /api/v1/models` | Registers a route. Credentials remain server environment/configuration, never response data. |
| `PATCH/DELETE /api/v1/models/{provider}/{model}` | Updates route facts or removes operator-created routes. Built-ins may be disabled but not removed. `{model}` is a path parameter and may contain slashes. |
| `POST /api/v1/models/{provider}/{model}/refresh` | Re-probes mutable capabilities; currently Ollama routes only. |
| `GET /api/v1/models/health` | Provider/model health. |
| `GET /api/v1/models/leases` | Local inference admission/VRAM counters. |

The message API supports modes `discuss`, `plan`, `execute`, `review` and native reasoning values `none`, `enabled`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. The server validates that the selected route advertises the exact native control. Do not synthesize multi-pass reasoning in the desktop.

### 4.7 Approvals

| Methods and paths | Behavior |
|---|---|
| `GET /api/v1/approvals?state=...&run_id=...` | Lists approvals globally or for a run. |
| `GET /api/v1/approvals/{approval_id}` | Fetches one. |
| `POST /api/v1/approvals/{approval_id}/decision` | Accepts approve/deny, optional comment, and scope once/run/workspace. Tool approvals resume through the durable tool broker. |

The React UI currently exposes only approve-once/deny. The API supports broader scope, but the desktop must show the scope and policy implications before offering it. There is no separate approval decision history endpoint; canonical approval events retain the audit trail.

### 4.8 Artifacts and interactive state

| Methods and paths | Behavior |
|---|---|
| `GET/POST /api/v1/workspaces/{workspace_id}/artifacts?run_id=...` | Lists or creates an artifact. Operator-created text is capped at 2 MB. |
| `GET /api/v1/artifacts/{artifact_id}/download` | Downloads original bytes. |
| `GET /api/v1/artifacts/{artifact_id}/preview` | Serves a CSP-hardened preview. HTML is bridge-injected; non-HTML receives a restrictive sandbox policy. |
| `GET/POST /api/v1/artifacts/{artifact_id}/state` | Reads state/interactions or records a revision-checked JSON patch for run-attached interactive artifacts. |
| `POST /api/v1/artifacts/{artifact_id}/state/commit` | Commits draft state and optionally sends it to an addressed agent as a canonical operator message. |

Supported rich behavior in the web client is evidence for the desktop renderer contracts: Markdown-like text/code/tables/links, static images/files, sandboxed HTML, and `application/vnd.punty.widget+json` choice-grid artifacts with draft/commit state. HTML uses a narrow postMessage bridge, patch size/rate limits, state revision checks, CSP, no referrer, and denied camera/microphone/geolocation/payment/USB.

Missing today: typed message content blocks, explicit message-to-artifact references, attachment commands, artifact thumbnails/renditions, artifact policy metadata that declares allowed network behavior, and a backend-mediated external-link decision endpoint.

### 4.9 Memory, knowledge bases, schedules, and tools

| Methods and paths | Behavior |
|---|---|
| `GET/POST /api/v1/workspaces/{workspace_id}/memory` | Lists/searches or creates candidate/accepted/archived memory. |
| `POST /api/v1/workspaces/{workspace_id}/memory/search` | Query, optional namespace, bounded limit. |
| `PUT/DELETE /api/v1/memory/{memory_id}` | Replaces editable fields or deletes with control-plane policy/events. |
| `GET/POST /api/v1/workspaces/{workspace_id}/knowledge-bases` | Lists or creates named workspace knowledge bases with attach state, retrieval settings, permissions, memory-write mode, and indexing health metadata. |
| `PATCH /api/v1/knowledge-bases/{knowledge_base_id}` | Attaches/detaches, changes retrieval/permission settings, and requests reindex through authoritative persisted state. |
| `GET/POST /api/v1/workspaces/{workspace_id}/schedules` | Lists (optional `include_archived`) or creates once/interval/daily schedules. |
| `GET/PATCH/DELETE /api/v1/schedules/{schedule_id}` | Fetch, edit, or archive. |
| `POST /api/v1/schedules/{schedule_id}/enable`, `/disable`, `/run-now` | Pause/resume or immediately launch a run. |
| `GET/PATCH /api/v1/tools[/{tool_name}]` | Lists all manifests or globally enables/disables one. This is not a workspace override. |
| `POST /api/v1/tools/{tool_name}/test` | Grant-aware dry/live test requiring run and agent instance. |
| `GET/POST /api/v1/tool-packs`; `GET/PATCH/DELETE /api/v1/tool-packs/{id}`; `POST .../health` | Persistent package CRUD and health. |
| `GET /api/v1/tool-packages` | Undocumented compatibility alias for listing tool packs; excluded from OpenAPI. New clients should use `/tool-packs`. |
| `GET/POST /api/v1/tool-connections`; `GET/PATCH/DELETE /api/v1/tool-connections/{id}` | Encrypted provider connection metadata CRUD, optionally workspace-filtered. |
| `POST /api/v1/tool-connections/{id}/secrets`; `DELETE .../secrets/{name}`; `POST .../test` | Write-only secret replacement/removal and health test. Secret values are never returned. |
| MCP server CRUD plus `POST /api/v1/mcp-servers/{id}/discover` and `/test` | Managed MCP configuration/discovery. |
| `GET /api/v1/tool-connection-presets` | Reviewed non-secret provider starters. |
| `GET /api/v1/tool-calls?run_id=...&limit=...`; `GET/POST /api/v1/tool-invocations/{id}[/resume]` | Durable tool invocation history/details and explicit resume. |

Named knowledge bases are distinct from memory and now have the baseline list/create/attach/detach/retrieval-settings/reindex contract. Missing today: ingestion-source management, progress events, index-job history, and a query-test endpoint backed by an actual retrieval index.

## 5. Authoritative data models

The initial Rust transport/domain crate should mirror the actual JSON below while preserving unknown fields where the server returns extensible objects. These are serialization contracts, not a second lifecycle implementation.

| Model | Current authoritative shape/state |
|---|---|
| Workspace | `id`, `name`, absolute server `root_path`, state `active|archived`, version, timestamps. |
| Run | Workspace/title, state `created|running|interrupted|completed|failed|cancel_requested|cancelled`, root agent and optional definition ID, requested profile/exact selection, budget/spend, version/timestamps. |
| Message command | Text content; mode; optional addressed agent; optional profile override; optional native reasoning effort. Response is a typed accepted receipt; native clients send a unique `Idempotency-Key`. |
| Task | Title/description, state `queued|assigned|running|blocked|completed|failed|cancelled`, optional assignee, ordinal, version/timestamps. |
| Agent instance | Definition/name/title, state `created|running|waiting|completed|failed|cancelled|expired`, parent, model profile, workspace path, version/timestamps. |
| Team instance | Topology, state, root, member IDs, extensible definition, timestamps. |
| Agent message | Typed message class, sender/optional recipient/task, refs, correlation/causation, delivery state/timestamps. |
| Approval | State `pending|approved|denied|expired`, kind/title/summary/details and decision timestamps/comment. |
| Artifact | Name/media type/hash/size plus storage metadata, workspace/run linkage, timestamp. API responses deliberately omit `storage_path`. |
| Context manifest | `schema_version`, `context_id`, workspace/run/agent, model profile and token budgets, included sources with content/trust/authority/transformations, omitted sources, metadata. |
| Execution job | IDs/tool/backend/state, full execution envelope, optional result, lifecycle timestamps. Result contains stdout/stderr, file changes, artifacts, trust string, resource usage, duration, and optional error. |
| Model catalog entry | Provider/model, profiles/capabilities, context, locality, enabled/healthy, priority, prices, extensible metadata. |
| Knowledge base | Workspace/name/description, attach state, retrieval settings, permissions, memory-write mode, reindex status, health metadata, and timestamps. |
| Schedule | Once/interval/daily discriminated timing, prompt/mode/agent/model/budget, enabled/status, next/last/run/error, version/timestamps. |
| Tool manifest/platform objects | Strict Pydantic request models exist; response views exist in `tools/models.py` but most routes erase them to `Any` in OpenAPI. |

IDs are opaque prefixed strings. The desktop should use newtypes for important IDs but must not validate a fixed prefix list at deserialization time; unknown/future aggregate identifiers must survive.

## 6. Canonical event contract and SSE

### 6.1 Actual envelope

The runtime `EventEnvelope` requires:

```text
event_id, event_kind, event_version,
sequence, global_sequence, occurred_at,
workspace_id, run_id?, turn_id?, task_id?, agent_instance_id?,
aggregate { type, id }, actor { type, id },
correlation_id, causation_id?, payload, metadata,
previous_hash?, event_hash
```

`sequence` is the per-run cursor used by the desktop. `global_sequence` orders the complete journal. Event payloads are open JSON objects. Unknown event kinds and additive fields must be retained in raw form and rendered with a safe fallback.

The current web `CanonicalEvent` type omits `event_version`, `global_sequence`, `aggregate`, correlation/causation, metadata, and hash-chain predecessor; do not copy that truncated type.

### 6.2 Closed vocabulary (schema version 1, 109 kinds)

The source of truth is `schemas/event-vocabulary.json`:

- Workspace: `workspace.created`, `workspace.updated`, `workspace.archived`
- Session/run: `session.created`, `session.resumed`, `run.created`, `run.started`, `run.interrupted`, `run.resumed`, `run.completed`, `run.failed`, `run.cancel_requested`, `run.cancelled`, `run.forked`, `turn.started`, `turn.completed`
- Plan/task: `plan.created`, `plan.updated`, `task.created`, `task.queued`, `task.assigned`, `task.started`, `task.blocked`, `task.completed`, `task.failed`, `task.cancelled`, `task.removed`
- Agent/team: `agent.definition_created`, `agent.version_created`, `agent.promoted`, `agent.deprecated`, `agent.proposed`, `agent.validated`, `agent.rejected`, `agent.instance_created`, `agent.instance_started`, `agent.instance_waiting`, `agent.instance_completed`, `agent.instance_failed`, `agent.instance_cancelled`, `agent.instance_expired`, `team.instance_created`, `team.member_added`, `team.member_removed`, `team.completed`, `agent.message_sent`, `agent.message_delivered`, `agent.message_failed`
- Graph: `graph.compiled`, `graph.node_started`, `graph.node_completed`, `graph.node_failed`, `graph.interrupted`, `graph.resumed`, `graph.forked`, `checkpoint.created`, `checkpoint.restored`
- Model: `model.route_requested`, `model.route_selected`, `model.request_started`, `model.response_delta`, `model.request_completed`, `model.request_failed`, `model.request_cancelled`, `model.fallback_started`, `model.rate_limited`, `model.usage_recorded`, `model.health_changed`
- Tool/execution: `tool.requested`, `tool.authorized`, `tool.denied`, `tool.approval_required`, `execution.queued`, `execution.started`, `execution.progress`, `execution.completed`, `execution.failed`, `execution.cancel_requested`, `execution.cancelled`, `execution.expired`, `sandbox.created`, `sandbox.destroyed`, `file.changed`, `artifact.created`, `artifact.promoted`, `artifact.interaction_recorded`, `artifact.state_committed`
- Policy: `approval.requested`, `approval.decided`, `approval.expired`, `policy.evaluated`, `capability.grant_computed`, `secret.lease_issued`, `secret.lease_revoked`
- Context/memory: `context.manifest_created`, `knowledge.ingestion_started`, `knowledge.ingestion_completed`, `knowledge.ingestion_failed`, `memory.candidate_created`, `memory.approved`, `memory.rejected`, `memory.version_created`, `memory.deleted`
- System: `worker.registered`, `worker.heartbeat_lost`, `worker.recovered`, `provider.health_changed`, `system.degraded`, `system.recovered`

A desktop client should load/generate the vocabulary from the JSON rather than an older prose specification.

The vocabulary is a validity ceiling, not an emission guarantee. Static inspection found only 72 vocabulary strings referenced literally in runtime Python. Notably, the current runtime has no literal emitter for `model.response_delta`, `execution.progress`, `artifact.promoted`, the knowledge-ingestion kinds, or provider quota events. `file.changed` is emitted by the operator workspace-file surface (write, delete, upload) but not yet by agent tool writes. Therefore the desktop must support unknown/future kinds, but it cannot claim partial token streaming, progress-log streaming, file watch, or KB ingestion progress until backend emitters exist.

### 6.3 SSE wire behavior

- `GET /runs/{run_id}/events` returns `text/event-stream` at runtime.
- Each event frame has `id: <event_id>` and JSON `data`; no named `event:` value is set.
- Heartbeats are comment frames (`: heartbeat`) every 12 seconds while idle.
- The server queries batches of 250 and drains all events newer than `after_sequence` before waiting.
- `after_sequence` is the canonical resume cursor. The endpoint does **not** read `Last-Event-ID`; its own comment states that event ID and sequence are different.
- Optional comma-separated `kinds` is a server filter. Do not filter the authoritative client store at subscription time unless a widget explicitly requests a disposable view.
- There is no retry field or stream epoch. On reconnect, page the snapshot from the last committed sequence, deduplicate by event ID, validate strict sequence progression, then reconnect SSE with that sequence.

The React client initially loads the snapshot and opens an `EventSource`, de-duplicates by event ID, and invalidates affected queries. It opens SSE at sequence zero and relies on duplicate suppression; its automatic browser reconnect also cannot communicate the sequence. The Rust client must improve this rather than copy it.

### 6.4 Contract conflicts that must be resolved

The standalone JSON schemas are not all aligned with the objects returned by the live Python API:

1. `schemas/event-envelope.schema.json` includes `session_id`/`team_instance_id` that the Pydantic model does not, omits `global_sequence` from required fields, permits a nullable event hash, and does not require all fields that the live `EventEnvelope` requires.
2. `schemas/context-manifest.schema.json` describes an older `context_manifest_id`/`model_request_id`/`token_allocation`/`content_hash` shape. The API returns the `context_id` and token-budget model in `src/punty/context/models.py`.
3. `schemas/execution-result.schema.json` describes `job_id`, `ended_at`, `changed_files`, and structured trust. The API's actual execution result uses `execution_id`, `tool_call_id`, `completed_at`, `file_changes`, inline stdout/stderr, and a trust string.
4. OpenAPI declares the SSE success response as generic `application/json`, not `text/event-stream`, and its body schema is empty.

The contract validator passing means each checked-in schema and example is internally valid; it does not prove equivalence between those schemas and the Pydantic/API models.

## 7. React behavior worth preserving

Preserve these product behaviors behind desktop actions/stores rather than copying component coupling:

1. Authentication exchanges a pasted operator token for a secure browser session, never stores the original token, handles global 401 expiry, and offers an explicit lock action. Native v1 should provide the analogous transport/keyring boundary.
2. Workspace selection persists locally, excludes archived workspaces from normal selection, and resets run/agent selection when the workspace changes.
3. Run selection loads a canonical snapshot, follows SSE, de-duplicates event IDs, refreshes affected projections, and stops polling terminal runs.
4. Active agent is selected per run, falls back to the root/first instance, persists as presentation state, and controls addressing in the composer.
5. The run's exact model/profile can change between turns. A definition-level exact model may override the run default for the active agent and is explained visibly.
6. Thinking controls appear only for native provider/model capabilities and send an exact native value; unavailable controls explain why. No fake “deep thinking” loop is created.
7. Enter submits, Shift+Enter inserts a line, composition events are respected, pending/model-start events drive a clear thinking indicator, and finished runs disable the composer.
8. Chat auto-scroll follows new activity only while the operator is near the bottom. Scrolling away preserves position and shows a “new activity” jump control.
9. Rich transcript cards distinguish operator, agent, artifact, approval, tool/error activity, and retain a raw/fallback path. Promoted artifact source can collapse in the preceding message.
10. HTML artifacts are sandboxed and expandable. Interactive state is revisioned, rate/size limited, shown as draft versus committed, and explicitly submitted to the active agent.
11. The chat operations dock exposes four useful panes—agents, tasks, workspace conversations/runs, and workspace files—with create/edit/remove/select actions rather than decorative summaries.
12. The management views are real control surfaces: workspaces archive/restore/export; tasks CRUD/reassign; agents use schema-aware forms and clone/retire; models discover/register/update; schedules CRUD/pause/run-now; memory CRUD/review; files upload/edit/download/export; tools manage packages/connections/MCP/grants/tests/history.
13. Keyboard navigation includes a command palette and section shortcuts, and loading/error/empty/disabled states remain explicit.

Do not preserve these React limitations: a non-virtualized/transcript-filtered timeline, sequence-zero SSE reconnect, truncated event envelope type, broad query invalidation on every event, limited handwritten Markdown parsing, or DOM-specific artifact transport.

## 8. Missing APIs and conflicts, prioritized

### P0 — remaining work for a generated production client

1. **Type the public API.** Add explicit request/response models (including list models) to the existing FastAPI routes. Many operations still lack a meaningful generated success schema. Correct binary/HTML/SSE media declarations and the runtime health auth exception in OpenAPI.
2. **Reconcile canonical schemas.** Make event/context/execution JSON schemas and Pydantic models describe the same wire objects, then test schema-versus-serialized-object equivalence. Do not maintain a separate Rust interpretation.

Resolved in the current tree: authenticated event-contract discovery, typed
retry-safe message receipts, and desktop consumption of the landed typed Git
status/diff projections.

The initial workbench can start against hand-maintained typed DTOs while these narrow backend fixes land, provided integration tests compare every DTO with live fixtures and the API crate tolerates additive fields.

### P1 — required by the handoff's full acceptance target

1. Lazy directory pages with cursor/truncation, workspace search, file stat, create directory, rename, safe directory delete, conditional write/version conflicts, and canonical file-change/watch events.
2. Conversation metadata/commands: rename, pin, archive, search, fork, summary, and schedule/source metadata. Keep run-as-conversation until the server introduces a distinct resource.
3. Task dependencies, block reasons, evidence/acceptance summaries, cancellation semantics, and optimistic concurrency.
4. Agent-instance detail/activity and pause/resume/cancel commands; definition validation-only, version history/diff, import/export, and explicit availability/deprecation operations.
5. Extend named knowledge bases beyond the landed create/list/attach/detach/settings/reindex baseline with ingestion sources, durable index jobs/progress events, index-backed health, and query test.
6. Rich message content blocks and provenance-preserving attachment refs for files/artifacts/tasks/context, plus media thumbnail/rendition metadata.
7. Filtered/paged execution output or log SSE. Current execution list is adequate for terminal history but not efficient live follow/search over large output. PTY/WebSocket remains optional.
8. Provider quota/subscription-window metrics with source and timestamp, especially the Ollama five-hour/weekly display. `models/leases` is admission telemetry, not provider quota.
9. Desktop-relevant server configuration/default-policy read/update endpoints. Appearance, density, shortcuts, and window state remain local desktop settings.
10. Per-workspace effective tool enablement/policy explanation rather than only global manifest enablement and per-agent grants.

### P2 — valuable but not a first vertical-slice blocker

- Aggregate/run summary projection endpoints for efficient 10,000-event workspaces.
- Dedicated topology/activity projection and graph/checkpoint query endpoints.
- Artifact thumbnail generation and explicit network policy metadata.
- Narrow, revocable desktop service credentials for remote deployments.
- Notification preference metadata, retention/update-channel metadata, and API/server build identity.

## 9. Desktop implementation constraints derived from this audit

- `desktop_api` owns bearer headers, problem-details normalization, binary responses, SSE parsing, cursor recovery, retry policy, and all DTO serialization.
- `desktop_state` owns snapshot paging, event de-duplication, monotonic-sequence validation, unknown event preservation, and projection reducers. Widgets never parse payloads.
- Never retry message submission without an idempotency key. Reads and explicitly idempotent run creation may follow bounded retry policy.
- Treat `Run` as the current conversation resource only inside the API adapter; widgets consume an abstract conversation/read-model interface.
- Treat artifact HTML as untrusted and keep the backend preview/CSP/bridge semantics behind `ArtifactRenderer`. No provider or operator credential enters the artifact renderer.
- Native directory picking returns a path proposal; only a successful backend workspace-create response authorizes it.
- Do not read Git or managed workspace state directly in widgets. If a temporary native file adapter is used for the picker/preview spike, it must not become authoritative.
- Capability absence produces an explained disabled page/widget, not a fake local implementation.
- The desktop model catalog, task list, agent states, schedules, approvals, memory, tools, and files are caches of backend state and canonical events. Mutations remain pending until the response/event reconciles them.

## 10. Minimum backend integration test matrix for the Rust client

1. Public health plus auth-required discovery; valid/invalid bearer behavior.
2. Typed problem-details and FastAPI validation-error normalization.
3. Workspace list/create/select and rejected out-of-policy directory.
4. Run list/create with idempotency, model update, send, and cancel.
5. Snapshot pagination past 1,000 events, SSE heartbeat parsing, reconnect from sequence, duplicate delivery, sequence gap, and unknown event kind.
6. Task and agent/team projection reconciliation from events and query refresh.
7. Approval list/decision/expired-race handling.
8. File list/read/download and binary/error cases; archived workspace behavior.
9. Artifact metadata, safe preview fallback, interactive state revision conflict, and commit.
10. Capability-off fixtures for Git, KB, scheduler, model providers, tools, artifact webview, and runtime stream.
11. Named knowledge-base create/list/attach/detach/reindex, validation, workspace isolation, and migration parity across SQLite/PostgreSQL.

This audit now records the narrow named-KB backend added for the desktop vertical slice. The Python control plane remains authoritative; the Rust client mirrors these contracts and does not own indexing or retrieval lifecycle behavior.
