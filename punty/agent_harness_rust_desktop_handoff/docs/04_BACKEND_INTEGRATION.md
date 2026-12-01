# 04 — Existing Backend Integration

## 1. Rule

The live repository is the source of truth. Codex must audit it before implementing this plan.

The original bootstrap exposed a FastAPI `/api/v1` service with canonical SSE events and endpoints for workspaces, runs, messages, tasks, contexts, agents, teams, agent messages, executions, definitions, models, tools, approvals, files, artifacts, and memory search.

The current Codex build may have added or changed those contracts.

## 2. Baseline endpoint map from the bootstrap

| Desktop need | Baseline endpoint |
|---|---|
| Health | `GET /api/v1/health` |
| Capabilities | `GET /api/v1/system/capabilities` |
| Workspaces | `GET/POST /api/v1/workspaces` |
| Workspace runs | `GET /api/v1/workspaces/{workspace_id}/runs` |
| Runs | `GET /api/v1/runs`, `GET /api/v1/runs/{run_id}` |
| Send message | `POST /api/v1/runs/{run_id}/messages` |
| Cancel run | `POST /api/v1/runs/{run_id}/cancel` |
| Event stream | `GET /api/v1/runs/{run_id}/events` |
| Event snapshot | `GET /api/v1/runs/{run_id}/events/snapshot` |
| Verify chain | `GET /api/v1/runs/{run_id}/event-chain/verify` |
| Tasks | `GET /api/v1/runs/{run_id}/tasks` |
| Contexts | `GET /api/v1/runs/{run_id}/contexts` |
| Agents | `GET /api/v1/runs/{run_id}/agents` |
| Teams | `GET /api/v1/runs/{run_id}/teams` |
| Agent messages | `GET /api/v1/runs/{run_id}/agent-messages` |
| Executions | `GET /api/v1/runs/{run_id}/executions` |
| Agent definitions | `GET/POST /api/v1/agent-definitions` |
| Models | `GET /api/v1/models` |
| Model health | `GET /api/v1/models/health` |
| Tools | `GET /api/v1/tools` |
| Approvals | `GET /api/v1/approvals` |
| Approval decision | `POST /api/v1/approvals/{approval_id}/decision` |
| Workspace files | `GET /api/v1/workspaces/{workspace_id}/files` |
| File read | `GET /api/v1/workspaces/{workspace_id}/file` |
| Artifacts | `GET /api/v1/workspaces/{workspace_id}/artifacts` |
| Artifact download | `GET /api/v1/artifacts/{artifact_id}/download` |
| Memory search | `POST /api/v1/workspaces/{workspace_id}/memory/search` |

## 3. Required desktop client layers

### Transport client
Owns HTTP, SSE, retries, headers, and serialization.

### API facade
Exposes task-focused methods:

```rust
trait HarnessApi {
    async fn list_workspaces(&self) -> Result<Vec<Workspace>>;
    async fn list_runs(&self, workspace: WorkspaceId) -> Result<Vec<Run>>;
    async fn send_message(&self, request: SendMessage) -> Result<CommandReceipt>;
    async fn decide_approval(&self, request: DecideApproval) -> Result<Approval>;
    // ...
}
```

### Event client
- connects per selected run;
- resumes after the last sequence;
- handles heartbeat/reconnect;
- preserves unknown events;
- validates monotonic sequence;
- reports stale/disconnected state.

### Projection reducers
Translate canonical events into desktop read models.

Widgets should not parse event payloads.

## 4. Backend capability discovery

On startup:

1. call health;
2. call system capabilities;
3. fetch event vocabulary/schema version if exposed;
4. enable/disable UI features accordingly;
5. show missing-capability explanations.

The app must work against a backend that lacks optional features.

## 5. API gaps likely required for the desktop

Codex must compare these with the current build.

### Workspace and files
- native directory registration validation;
- directory picker result → create workspace;
- file stat/metadata;
- file write/create/rename/delete if allowed;
- lazy directory pagination;
- workspace search;
- Git status, branch, upstream, ahead/behind;
- Git diff and worktree metadata;
- filesystem watch or canonical file events.

### Conversations
If conversation is distinct from run:
- list workspace conversations;
- create/load/rename/archive/pin;
- list runs within conversation.

If conversation equals run in v1, document that mapping and keep the desktop contract abstract.

### Tasks
- create/update/reassign/complete/cancel;
- dependencies and block reasons;
- task evidence.

### Agents
- get definition;
- update/version;
- enable/disable availability;
- clone/export/deprecate/delete;
- request pause/cancel;
- agent activity summary.

### Tools
- workspace-effective enablement;
- manifest detail;
- health;
- MCP server detail;
- update policy override where allowed.

### Knowledge bases
- list available;
- attach/detach per workspace/run;
- metadata and health;
- retrieval settings;
- index/reindex;
- query test.

### Schedules
- CRUD;
- enable/pause;
- run now;
- last/next execution.

### Configuration
- read/update desktop-relevant server defaults;
- provider/model default policy;
- notification/policy metadata.

### Usage
- Ollama subscription window metrics or generic provider quota projection;
- timestamp and source;
- unavailable state.

### Runtime stream
The canonical event stream may be enough. If not:
- filtered execution/log SSE;
- optional PTY WebSocket with explicit session lifecycle.

### Rich messages and artifacts
- message content blocks and artifact references;
- HTML artifact retrieval;
- media thumbnails;
- attachment upload;
- safe artifact metadata.

## 6. Local direct access

Prefer backend APIs.

A direct local adapter is allowed only for native operations that belong to the desktop:

- directory picker;
- clipboard;
- notifications;
- open external URL/file;
- window state.

If direct Git or filesystem reads are introduced for responsiveness, they must be behind `WorkspaceDataSource` and reconciled with backend authority. Do not allow them to create a divergent state model.

## 7. Security

- bind to localhost by default;
- never expose provider credentials to the desktop;
- do not store API secrets in layout/config files;
- use narrow auth token/service identity if authentication is enabled;
- validate workspace paths server-side;
- require approvals through backend;
- treat artifact HTML as untrusted;
- do not execute terminal commands inside the desktop process.
