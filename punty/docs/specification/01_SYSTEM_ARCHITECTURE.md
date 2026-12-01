# 01 — System Architecture

## 1. Architecture style

The product is a modular monolith plus worker processes for v1:

- one API/control-plane process;
- one or more LangGraph runtime workers;
- a separate execution-manager boundary;
- PostgreSQL;
- NATS JetStream;
- LanceDB embedded behind a service interface;
- a local object/artifact store;
- React frontend served as static assets;
- optional local model servers;
- ephemeral sandbox containers.

Logical module boundaries are mandatory even when deployment is compact.

## 2. Primary components

### 2.1 Web Workbench

Responsibilities:

- render read projections and event transcript;
- send commands;
- attach files and context references;
- display live streams;
- manage definitions and policies;
- operate terminals and editors;
- approve or deny interrupts.

It never writes authoritative tables directly.

### 2.2 API and Realtime Edge

Responsibilities:

- local authentication and session cookies;
- request validation;
- workspace/session binding;
- idempotency and correlation;
- REST command endpoints;
- SSE event subscriptions;
- WebSocket PTY;
- upload/download;
- rate and quota checks.

### 2.3 Control Plane

Responsibilities:

- allocate typed IDs;
- persist workspaces, sessions, runs, turns, tasks, definitions, instances, approvals, budgets, schedules, and artifact metadata;
- validate state transitions;
- evaluate policy;
- create runtime assignments;
- write canonical events;
- maintain projections;
- coordinate shutdown/recovery.

It must not execute untrusted tools.

### 2.4 Agent Factory

The Agent Factory converts an agent proposal into a runnable instance.

Pipeline:

1. parse and validate schema;
2. resolve base template and inherited defaults;
3. resolve workspace, user, and parent policy;
4. compute effective capability intersection;
5. resolve model policy;
6. resolve context and memory policy;
7. resolve workspace and sandbox profile;
8. validate delegation depth and budgets;
9. resolve loop/graph implementation;
10. freeze all versions into a manifest;
11. create agent instance and graph thread;
12. emit creation events.

### 2.5 Runtime Directory

Tracks:

- active agent and team instances;
- graph thread/checkpoint;
- assigned runtime worker;
- heartbeat;
- task lease;
- mailbox;
- lifecycle;
- current budgets;
- cancellation state.

Runtime directory data is authoritative in PostgreSQL; NATS carries notifications and delivery.

### 2.6 LangGraph Runtime Workers

Responsibilities:

- load frozen run manifests;
- compile or retrieve graph definitions;
- execute nodes/subgraphs;
- invoke Context Engine;
- request models from Model Gateway;
- request tools from Capability Broker;
- handle interrupts;
- checkpoint;
- emit framework and domain events;
- respond to cancellation.

Workers are stateless outside checkpoint/runtime caches.

### 2.7 Context and Memory Engine

Responsibilities:

- assemble per-inference context;
- enforce visibility and trust;
- retrieve and rerank;
- deduplicate and compress;
- track token allocation;
- bind citations and source references;
- expose explicit memory tools;
- validate memory candidates.

### 2.8 Model Gateway

Responsibilities:

- normalize model requests;
- catalog models and capabilities;
- enforce provider policy;
- route by capability/cost/latency/privacy/health;
- translate messages/tools/structured output;
- stream normalized responses;
- meter usage;
- handle retries/fallback/circuit breakers.

### 2.9 Tool and Capability Broker

Responsibilities:

- catalog tools;
- expose dynamic tool subsets to agents;
- validate arguments;
- compute effective grants;
- apply taint/data/network/filesystem/secret policy;
- interrupt for approvals;
- create signed execution envelopes;
- normalize results.

### 2.10 Execution Manager

Responsibilities:

- accept only signed execution envelopes;
- reserve worker resources;
- create sandbox;
- mount workspace;
- inject temporary secrets;
- start process/tool adapter;
- stream progress;
- enforce quotas and deadlines;
- cancel;
- capture result/diff/artifacts;
- revoke secrets and teardown.

### 2.11 Data Plane

PostgreSQL owns:

- definitions and versions;
- lifecycle records;
- event journal;
- projections;
- task/plan state;
- approvals;
- budgets/costs;
- LangGraph checkpoints;
- artifact metadata;
- memory metadata;
- model/tool registries.

LanceDB owns derived vector indexes.

Object store owns immutable bytes.

NATS JetStream owns task/message delivery, not canonical truth.

## 3. Dependency direction

```text
UI
  ↓
API Edge
  ↓
Application Commands / Queries
  ↓
Control Plane
  ↓
Runtime Assignment
  ↓
LangGraph Worker
  ├── Context Engine
  ├── Model Gateway
  ├── Capability Broker
  │      ↓
  │   Execution Manager
  │      ↓
  │   Sandbox / Worker
  └── Checkpointer / Store

All components → Canonical Events → Projections → UI
```

Domain modules depend on interfaces, not concrete infrastructure adapters.

## 4. Consistency model

- Commands that modify authority use PostgreSQL transactions.
- Events are appended in the same transaction as the state change using an outbox pattern.
- Outbox publisher sends notifications to NATS.
- Consumers are idempotent.
- UI projections are eventually updated but preserve canonical sequence.
- Tool and model streams may arrive before final domain completion; each carries correlation/causation IDs.
- Artifact promotion is transactional with metadata; bytes are written first, verified by hash, then referenced.

## 5. Failure model

### API process failure
Client reconnects. No committed command is lost. Idempotency key prevents duplicates.

### Runtime worker failure
Lease expires. Scheduler assigns recoverable graph thread to another worker. Checkpoint resumes execution.

### Model provider failure
Gateway applies policy-defined retry/fallback. Events record each attempt.

### Execution worker failure
Job lease expires. Retry occurs only if tool manifest allows it. Non-idempotent jobs require operator review.

### NATS failure
Canonical state remains in PostgreSQL. Outbox retries after broker recovery.

### LanceDB failure
Semantic retrieval is degraded. Index can be rebuilt from source records and objects.

### Host restart
Podman/systemd restarts services. Active runs resume from PostgreSQL checkpoints after operator-configured policy.

## 6. Security boundaries

1. Browser boundary
2. API/auth boundary
3. Control-plane authority boundary
4. Runtime worker boundary
5. Capability broker boundary
6. Execution-manager boundary
7. Sandbox boundary
8. External provider/API boundary
9. Data/secret boundary

Cross-boundary payloads must be typed and logged without secret values.

## 7. V1 deployment units

- `web`: static frontend served by API or reverse proxy
- `core`: API, control plane, projections, registries, scheduler
- `runtime-worker`: LangChain/LangGraph worker
- `executor`: execution manager with controlled access to rootless Podman
- `postgres`
- `nats`
- optional local inference servers

LanceDB and local object store may be embedded in `core` behind explicit interfaces in v1.
