# Punty — Master Specification

**Status:** implementation baseline  
**Audience:** Claude Code orchestrator and implementation agents  
**Product mode:** single-operator, local-first, Fedora/Wayland  
**Primary stack:** Python, FastAPI, Pydantic, LangChain, LangGraph, PostgreSQL, NATS JetStream, LanceDB, React, TypeScript, rootless Podman

---

## 1. Vision

Punty is a persistent operating environment for AI-assisted engineering and research. It combines:

- a dense operator workbench;
- durable conversations, runs, tasks, events, checkpoints, files, and artifacts;
- a root agent that may dynamically assemble teams;
- a catalog of premade and user-defined agents;
- safe, policy-governed ad hoc agent creation;
- model-provider abstraction;
- tool and MCP integration;
- isolated Linux execution;
- context engineering and durable memory;
- observability, cost accounting, provenance, approvals, and replay.

The operator should be able to answer at any time:

- What is the system doing?
- Which agent is responsible?
- Which model was used and why?
- Which tools were called?
- What files changed?
- Which policy permitted or blocked the action?
- What is waiting for approval?
- What did it cost?
- Can the run be resumed, replayed, forked, or audited?

---

## 2. Product boundaries

### 2.1 Harness-owned

The harness owns:

- authoritative IDs and lifecycle;
- workspaces, sessions, runs, turns, tasks, plans, agent/team definitions, and runtime instances;
- policy evaluation, capability grants, approvals, budgets, and resource allocation;
- canonical events and read projections;
- model and tool catalogs;
- dynamic Agent Factory;
- execution-manager contracts;
- context and memory policy;
- artifact metadata and provenance;
- operator UI and external API.

### 2.2 Framework-owned

LangChain may provide:

- messages and content blocks;
- model/tool adapter interfaces;
- agent factories and loops;
- middleware and structured output;
- retriever and store adapters;
- framework callback hooks.

LangGraph may provide:

- typed graph state;
- nodes, edges, reducers, routing, commands, subgraphs, and fan-out/fan-in;
- checkpoints, threads, replay, fork, interrupts, and resume;
- graph-local streaming and state transitions.

Framework state must be mapped into harness IDs, policies, events, and persistence contracts.

### 2.3 Execution-owned

The execution subsystem owns:

- queued execution jobs;
- sandbox creation and teardown;
- scoped workspace mounts;
- resource quotas;
- process and PTY lifecycle;
- network policy enforcement;
- temporary secret injection;
- stdout/stderr/progress streaming;
- file diffs and artifact capture.

The execution subsystem does not interpret high-level agent policy beyond the signed execution envelope supplied by the tool broker.

---

## 3. Approved visual system

The frontend must preserve the information architecture and visual direction of `docs/reference/frontend_mockup_v04.html`.

### Typography

- Display and hierarchy: **Urbanist**
- UI body copy: **Rubik**
- Machine information, IDs, paths, terminal, telemetry: **DM Mono**

### Red Pencil palette

- Canvas: `#faf2e7`
- Primary surface: `#fffaf4`
- Secondary surface: `#f6eee5`
- Graphite: `#36343a`
- Graphite secondary: `#444149`
- Muted text: `#77747c`
- Quiet text: `#9a969e`
- Line: `#cfc3b7`
- Soft line: `#e0d6cc`
- Vermillion: `#c73e28`
- Deep vermillion: `#7f261a`
- Steel blue: `#657782`
- Institutional green: `#526d63`
- Amber: `#9b6e2b`

The UI should feel like a technical instrument panel with a restrained modern editorial quality. It must not look like a generic SaaS dashboard.

---

## 4. Logical layer stack

1. User Interface and Integration Surface
2. API and Realtime Edge
3. Control Plane
4. Agent Architecture and Agent Factory
5. LangChain Integration Layer
6. LangGraph and Multi-Agent Runtime
7. Context and Memory Engine
8. Model Gateway and Inference Fabric
9. Tool and Capability Broker
10. Execution and Sandbox Runtime
11. Workspace, Memory, and Data Plane
12. Deployment and Operations

Cross-cutting planes:

- Security and governance
- Resource governance
- Canonical events and provenance
- Observability and evaluation

---

## 5. Canonical run lifecycle

1. Operator submits a goal.
2. Edge authenticates and binds workspace/session.
3. Control plane creates run, turn, root task, budgets, and initial events.
4. Root agent definition is resolved and instantiated.
5. Context Engine creates the initial inference package.
6. Model Gateway selects a concrete model.
7. Root agent forms or updates the plan.
8. Root agent selects premade agents and/or proposes ad hoc agent definitions.
9. Agent Factory validates definitions, attenuates capabilities, binds resources, freezes versions, and creates runtime instances.
10. LangGraph executes the team topology.
11. Model and tool activity streams as canonical events.
12. Tool requests are authorized and converted into execution envelopes.
13. Execution Manager launches sandbox jobs.
14. Agents update task state, messages, files, memory candidates, and artifacts.
15. Risky actions interrupt for approval.
16. Checkpoints allow resume, retry, replay, and fork.
17. Evaluation and synthesis produce final response and artifacts.
18. Run remains inspectable and resumable.

---

## 6. Normative technology choices for v1

Pin current stable compatible versions at implementation time.

### Backend

- Python `>=3.12`
- `uv` for dependency and workspace management
- FastAPI and Starlette
- Pydantic v2
- SQLAlchemy 2.x and Alembic
- asyncpg
- LangChain 1.x-compatible API
- LangGraph 1.x-compatible API
- structlog
- OpenTelemetry
- pytest, pytest-asyncio, Hypothesis

### Frontend

- React with TypeScript
- Vite
- TanStack Query
- Zustand for local workbench state
- Radix UI primitives where accessibility behavior is valuable
- xterm.js
- Monaco Editor
- React Flow for graph/topology views
- Playwright
- Vitest and React Testing Library
- CSS variables plus CSS Modules; do not implement the interface as utility-class soup
- Custom icon wrapper using a curated modern icon set plus bespoke product icons

### Data and messaging

- PostgreSQL as authoritative relational, event, checkpoint, and projection store
- NATS JetStream for tasks, agent mailboxes, worker dispatch, and transient realtime fan-out
- LanceDB for semantic indexes
- Local content-addressed filesystem artifact store behind an object-store interface
- Optional Redis only if a measured need emerges; do not add it by default

### Deployment

- Rootless Podman
- Podman Compose or systemd Quadlet for the packaged local appliance
- Separate core and execution-manager boundaries
- Ephemeral sibling sandbox containers
- Local and remote worker interfaces

---

## 7. Repository shape

```text
punty/
├── apps/
│   ├── web/
│   ├── api/
│   ├── runtime-worker/
│   └── execution-manager/
├── packages/
│   ├── contracts/
│   ├── event-vocabulary/
│   ├── agent-sdk/
│   ├── model-gateway/
│   ├── tool-sdk/
│   └── ui-system/
├── python/
│   └── punty/
│       ├── control/
│       ├── agents/
│       ├── runtime/
│       ├── context/
│       ├── models/
│       ├── tools/
│       ├── execution/
│       ├── workspace/
│       ├── memory/
│       ├── artifacts/
│       ├── events/
│       ├── policy/
│       └── observability/
├── schemas/
├── migrations/
├── deploy/
├── tests/
├── docs/
├── examples/
├── justfile
├── pyproject.toml
├── package.json
└── CLAUDE.md
```

Do not force every logical layer into a separately deployed service in the first milestone. Preserve package boundaries and contracts while allowing the MVP core to run in one Python process plus workers.

---

## 8. Quality bar

No feature is complete unless it has:

- a typed contract;
- validation;
- authorization behavior;
- emitted events;
- error and cancellation behavior;
- tests;
- observability;
- documentation;
- UI representation where operator-visible;
- migration/versioning strategy where persisted.

---

## 9. Build workflow

Claude Code must use the multi-agent process in `docs/specification/12_MULTI_AGENT_BUILD_PLAYBOOK.md`.

The orchestrator owns:

- plan;
- task graph;
- agent assignment;
- worktree creation;
- contract sequencing;
- integration;
- verification;
- final status.

Specialist agents must not make incompatible architectural decisions in isolation. Shared contracts land before parallel implementation.

---

## 10. Definition of v1 success

A successful v1 allows the operator to:

- open the approved workbench;
- create a workspace and run;
- send a goal to a root agent;
- observe a streamed event transcript;
- see a plan and live agents;
- dynamically spawn at least one premade child agent and one ad hoc child agent;
- route model calls through at least two provider adapters and one local/mock adapter;
- run shell/build/test jobs in an isolated rootless container;
- require approval for network egress;
- inspect effective model, context, workspace, sandbox, capabilities, budgets, and policy;
- resume a checkpointed run after restart;
- create an immutable artifact with provenance;
- retrieve source-linked information through LanceDB;
- audit all significant actions through canonical events;
- pass the acceptance suite in `docs/specification/11_TESTING_ACCEPTANCE.md`.
