# API and State Integration Handoff

Status: Phase 2 contract complete  
Scope: `crates/desktop_api`, `crates/desktop_state`  
Authoritative backend audit: `docs/desktop/CURRENT_REPOSITORY_INTEGRATION.md`

## Outcome

The desktop now has a GPUI-free boundary for the existing Python control plane:

- typed REST DTOs and a task-oriented `PuntyApi` facade;
- a bearer credential-provider boundary with redacted secret values;
- a concrete `reqwest` client with bounded response bodies, per-request REST deadlines, and
  normalized/redacted transport errors;
- a chunk-safe SSE decoder and canonical event stream;
- deterministic, explicitly scripted mock transport;
- immutable desktop read-model snapshots, framework-neutral actions, selectors, and reducers;
- snapshot paging, cursor validation, duplicate/gap detection, unknown-event retention, and a
  runtime-neutral reconnect policy.

Neither crate imports GPUI, shell/component/widget code, the filesystem, Git, a terminal runtime,
or Python control-plane logic.

## Crate boundaries

### `desktop_api`

| Module | Responsibility |
|---|---|
| `dto` | Wire-only request/response types, open state strings, and opaque newtype IDs. |
| `auth` | `CredentialProvider`, redacted `BearerCredential`, no-auth and mutable test providers. |
| `error` | Transport/protocol errors and normalization of harness problem details plus FastAPI 422 bodies. |
| `service` | Async `PuntyApi` query/command facade and boxed event stream. |
| `client` | HTTP(S), bearer headers, safe path/query encoding, size bounds, REST implementation, SSE connection. |
| `sse` | Incremental LF/CRLF parser, comments/heartbeats, multiline data, ID validation, event-size limit. |
| `mock` | Deterministic queries/streams and explicitly scripted command responses. |

### `desktop_state`

| Module | Responsibility |
|---|---|
| `action` | Effect-neutral `DesktopAction`, stable action/config IDs, and replaceable `ActionDispatcher`. |
| `model` | Serializable `DesktopReadModel`, connection/pending/resource state, topology and transcript projections, selectors. |
| `event_log` | Per-run cursor, event-ID dedupe, sequence conflict/gap detection, retained raw envelopes. |
| `store` | Locked store with immutable snapshots, local presentation reducers, query replacements, conservative event projections. |
| `sync` | Snapshot-to-empty paging, one-connection stream consumption, validation reports, bounded reconnect schedule. |

## Wire coverage

The DTO/client layer covers the vertical-slice resources requested by the desktop:

- auth discovery, health, and mixed-value capabilities;
- workspaces and workspace runs;
- run creation/model update/message/cancellation;
- tasks, runtime agents, teams, contexts, and executions;
- agent-definition list/get/create/replace/retire;
- approvals and scoped decisions;
- model catalog/providers/discovery/register/update/remove/refresh/health/leases;
- artifact list/create/download/preview and revisioned interactive state update/commit;
- schedule list/create/update/archive/enable/disable/run-now;
- tool list and enablement update;
- workspace file list/read/write/delete/raw upload/download and ZIP export;
- canonical event snapshot, SSE stream, and hash-chain verification.

The important IDs are opaque newtypes. Deserialization deliberately does not enforce a closed
prefix set. Backend states and event kinds are open strings so future valid values do not break the
desktop. Extensible response objects retain additive JSON fields.

## Shared widget contract

Widgets receive an immutable `DesktopReadModel` value and emit `DesktopAction` through an
`ActionDispatcher`. They do not hold `PuntyApi` or a mutable store.

Local-only actions are reduced immediately by `DesktopStore::apply_local_action`:

- select workspace/run/active agent;
- open a file or artifact;
- switch configuration page;
- update per-run turn preferences.

`InferencePreferences` is shared per run between Composer and Inference Controls:

- default mode is `discuss`;
- `model_profile_override = None` means Auto/run routing;
- `reasoning_effort = None` means provider/model native Auto;
- `UpdateTurnPreferences` uses an outer option for “leave unchanged” and an inner option for
  “clear to Auto.”

The exact durable run profile/selection remains on the backend-owned `Run`. Updating that route is
the separate effectful `DesktopAction::UpdateInference`.

Management widgets also have typed effectful intents for create/replace/retire agent definition,
global tool enablement, and schedule create/update/archive/enable/disable/run-now. Large definition
and schedule request payloads are boxed inside `DesktopAction` to keep the shared enum compact. The
effect coordinator calls the existing backend APIs and then refreshes/applies query state; reducers
do not simulate those management mutations. No knowledge-base action is exposed because the live
backend has no named-KB management contract.

The read model includes backend query caches for workspaces, runs, tasks, agents, teams, agent
definitions, approvals, artifacts/state, contexts, executions, models/providers/discovery,
schedules, tools, and `workspace_files`. `files_for_selected_workspace()` is the workspace-browser
selector. File mutations do not originate in reducers; effects execute them through `PuntyApi`
and replace the authoritative listing with `StateUpdate::FilesLoaded`.

## Effect coordinator rules

The application coordinator should follow this order for an effectful action:

1. dispatch and allocate an `ActionId`;
2. apply `StateUpdate::ActionPending`;
3. call the matching `PuntyApi` method;
4. apply the returned query DTO where it is authoritative, or mark the action as awaiting its
   canonical event;
5. reconcile through event/query refresh;
6. finish or retain a visible failure through the pending-action states.

Do not optimistically invent run/task/approval/agent lifecycle transitions. The deterministic mock
enforces the same boundary: it records commands but every command result must be explicitly
scripted. It never simulates policy or runtime behavior.

`UpdateTurnPreferences` is the exception: it is presentation-only, is already handled by
`apply_local_action`, and must perform no HTTP call.

## Snapshot and SSE recovery

For a newly selected run:

1. obtain the committed cursor from `DesktopStore::event_cursor` (zero for a new run log);
2. call `SnapshotPager::load_missing` after that cursor;
3. apply every returned envelope in sequence as `StateUpdate::CanonicalEvent(Box::new(event))`;
4. open `PuntyApi::event_stream` after the resulting cursor;
5. feed one connection through `consume_stream_once`, applying each accepted event to the store;
6. treat heartbeat comments as liveness evidence, not transcript entries.

On EOF or a transient transport error, set `ConnectionState::Reconnecting` and schedule the next
attempt with `ReconnectPolicy::delay_for`. The sync module intentionally does not own Tokio, sleep,
task spawning, or GUI scheduling. Before reopening SSE, page the snapshot again from the store's
last committed cursor.

The SSE decoder dispatches only frames terminated by the protocol's required empty line. It drops a
pending frame at EOF so a connection truncated in transit cannot advance the committed sequence;
snapshot recovery retrieves that event again from the last accepted cursor. The stream request
uses `after_sequence` and deliberately does not send `Last-Event-ID`, because the backend event ID
and sequence cursor are different values.

On a sequence gap, wrong-run envelope, stale-sequence conflict, or snapshot no-progress result:

1. do not apply the suspect envelope;
2. set `ConnectionState::Stale` with the evidence;
3. fetch snapshot data from the last committed cursor;
4. reconnect only after the contiguous snapshot is applied.

Event IDs are deduplicated and sequence must advance exactly by one. Same-sequence/different-ID
evidence fails closed. Every accepted event, including an unknown event kind or an unrecognized
payload, remains in the raw per-run transcript. Reducers project only complete known DTO payloads;
terse events remain raw and should trigger a targeted query refresh in the coordinator.

Do not subscribe the authoritative store with a filtered `kinds` list. Filters are suitable only
for disposable secondary views.

## Retry and security invariants

- `send_message` creates a unique `Idempotency-Key`, keeps it stable for a
  transport retry, and receives a typed receipt. A key must never be regenerated
  while retrying the same logical command.
- Run creation exposes the backend `Idempotency-Key`. Other commands are not automatically retried
  by this crate.
- Automatic retry decisions belong to the effect coordinator and require both a transient error
  and a known idempotent operation.
- Base URLs are HTTP(S) only and reject embedded credentials. Path parameters are encoded as URL
  segments, including provider model IDs that contain slashes.
- Every ordinary JSON, upload, and binary REST request has a whole-request deadline (60 seconds by
  default, configurable through `with_rest_request_timeout`). The deadline is attached to each
  request, not the shared Reqwest client, so it never terminates a healthy long-lived SSE response.
  Application composition must continue to configure a connection timeout but no client-wide
  response timeout.
- JSON responses are capped at 16 MiB, SSE events at 2 MiB, uploads at the backend's 100 MiB limit,
  and downloads at 512 MiB. Error bodies use the smaller JSON limit.
- `BearerCredential` cannot print its value, authorization header values are marked sensitive by
  Reqwest, and normalized transport errors strip request URLs before entering UI state. Production
  composition must implement
  `CredentialProvider` with the desktop keyring; tokens must not enter read models, layout files,
  logs, artifact documents, or widget state.
- Artifact preview bytes remain untrusted. This API does not authorize rendering HTML in the GPUI
  process; the artifact renderer must preserve the sandbox/process boundary described by ADR-0004.

## Validation

Commands run against the integrated workspace:

```text
cargo test -p desktop_api --offline
  19 passed (13 unit + 6 integration)

cargo test -p desktop_state --offline
  7 passed

cargo clippy -p desktop_api -p desktop_state --all-targets --offline -- -D warnings
  passed

rustfmt --edition 2024 --check <all desktop_api and desktop_state Rust sources/tests>
  passed

git diff --check -- crates/desktop_api crates/desktop_state
  passed
```

The full-workspace `cargo fmt --all --check` could not complete during parallel construction because
`desktop_widgets/src/composer.rs` had not landed yet; owned files were checked directly. This is an
integration-timing condition, not an owned-crate formatting failure.

Tests cover additive wire fields, nullable patches, credential/header/error redaction, URL safety,
ordinary-request deadline wiring without an SSE deadline, exact SSE media-type validation,
incremental SSE fragmentation/CRLF/multiline/heartbeat behavior, truncated-frame EOF rejection,
sustained heartbeats, response error normalization, deterministic mock commands/streams, immutable
snapshots/selectors, file and Git read-model loading, topology, local inference preferences,
canonical projection, unknown-event retention, snapshot pagination, duplicate handling, cursor
progress, and sequence gaps/conflicts.

## Known backend dependencies

The client is hand-written because the live OpenAPI success schemas are mostly empty. Before using
generated DTOs, resolve the P0 items in the repository audit:

1. type public response bodies and binary/SSE media in OpenAPI;
2. reconcile the event/context/execution JSON schemas with live Pydantic responses;
3. (resolved) consume event vocabulary/version/cursor discovery;
4. (resolved) keep message idempotency keys stable across retries;
5. (resolved) consume the backend-authoritative Git status/diff projections in
   the file/Git service and read model.

Additional full-product surfaces still need backend contracts for lazy/paged file browsing, file
watch, conversation metadata, task dependencies/evidence, agent-instance control, named knowledge
bases, rich message content blocks, live execution logs, provider quota windows, and effective
per-workspace tool policy. Capability absence must remain an explained disabled state; none of
these should be approximated as a divergent Rust control plane.
