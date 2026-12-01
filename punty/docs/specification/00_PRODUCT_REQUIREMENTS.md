# 00 — Product Requirements

## 1. Product statement

Punty is a local-first, single-operator platform for managing AI-assisted engineering and research. It combines a Claude-Code-like workbench with durable multi-agent orchestration, multiple inference providers, governed tools, isolated execution, persistent files, context engineering, memory, artifacts, and observability.

## 2. Primary operator

The v1 operator:

- runs Fedora Linux and Wayland;
- works primarily at a desktop-class display near 2048×1152;
- is comfortable with terminal workflows, repositories, agents, models, MCP servers, and development tools;
- prefers a dense technical interface over consumer-style simplification;
- expects the system to explain authority, state, cost, model choice, file changes, and approvals.

## 3. Functional requirements

### PR-001 — Workspaces

The operator can:

- create, open, rename, archive, export, and delete workspaces;
- associate one or more project roots or repositories;
- configure workspace policy, model allowlists, tool grants, memory sources, artifact retention, and execution defaults;
- inspect storage use, active worktrees, workers, and recent runs.

### PR-002 — Sessions and runs

The operator can:

- begin a new run from the UI, CLI, or API;
- resume a suspended or interrupted run;
- cancel a run;
- fork from a prior turn or checkpoint;
- replay or compare runs;
- pin, archive, search, and export runs;
- see elapsed time, model usage, cost, agents, tasks, tools, artifacts, and approvals.

### PR-003 — Canonical transcript

The center transcript must render a chronological projection of canonical events, including:

- user messages;
- agent responses;
- plans and task changes;
- agent/team creation and lifecycle;
- model requests and responses;
- tool requests, execution progress, results, and failures;
- approvals and decisions;
- file, artifact, and memory changes;
- checkpoints, interrupts, retries, cancellations, and completion.

The transcript must support filtering without changing canonical order.

### PR-004 — Dynamic agents

The root agent can:

- search and inspect agent templates;
- choose premade agents;
- propose ad hoc agent definitions;
- instantiate nested teams;
- delegate tasks;
- send typed messages;
- cancel or replace agents;
- join and synthesize results.

The operator can inspect every effective agent definition and runtime instance.

### PR-005 — Agent Studio

The operator can:

- browse built-in, workspace, user, imported, and deprecated agents;
- create and edit agent definitions through schema-aware forms or YAML;
- diff versions;
- run evaluations;
- promote an ad hoc definition into a reusable template;
- deprecate a version without breaking historical runs;
- inspect model, capability, context, memory, workspace, delegation, and budget policies.

### PR-006 — Team Builder

The operator can:

- create team templates;
- choose topology;
- assign agents or agent selectors;
- define handoff, message, join, evaluation, and failure behavior;
- preview effective grants and model policies;
- test the team against scenario fixtures.

### PR-007 — Task and plan management

Tasks have:

- ID, title, description, state, owner, parent, dependencies, priority;
- acceptance criteria;
- evidence and artifacts;
- retry and failure state;
- timestamps and event lineage.

Agents and operators can create/update tasks under policy.

### PR-008 — Models

The operator can:

- configure providers and logical model profiles;
- test provider connectivity;
- inspect health, capabilities, context size, cost, latency, rate state, privacy class, and current availability;
- define fallback chains and provider allowlists;
- override a model for a run or agent within policy;
- see why the router chose a model.

### PR-009 — Tools and MCP

The operator can:

- browse native tools, APIs, MCP servers, and custom tool packages;
- inspect input/output schemas, side effects, resource profiles, scopes, health, dependencies, and version;
- enable/disable or scope capabilities;
- test tools;
- see every tool invocation and result;
- approve risk classes;
- manage MCP lifecycle and credentials without exposing raw values to agents.

### PR-010 — Terminal and files

The operator can:

- open a scoped PTY associated with a run/agent/workspace;
- view running processes;
- inspect and edit files;
- view Git status/diff/history;
- inspect agent worktrees;
- open artifacts and tool outputs;
- compare branches and approve integration.

### PR-011 — Context and memory

The operator can:

- inspect the exact context package for a model call;
- see sources, token allocation, transformations, citations, and trust labels;
- search knowledge and memory;
- inspect original sources;
- approve or reject durable memory writes;
- delete or correct memory;
- see memory scopes and retention.

### PR-012 — Approvals

Approval cards must include:

- requesting actor;
- exact action;
- affected resource;
- reason;
- effective policy;
- risks and side effects;
- duration/scope;
- choices such as approve once, approve for run, edit, deny;
- immutable decision record.

### PR-013 — Artifacts

Artifacts must:

- be content-addressed;
- include type, title, producer, run/agent/task IDs, input references, model/tool versions, hashes, and timestamps;
- be immutable after promotion;
- support preview, download, compare, and export;
- preserve source and evidence lineage.

### PR-014 — Schedules and automations

The operator can create disabled-by-default schedules or event triggers with:

- workspace;
- agent/team;
- input template;
- model/tool policy;
- budget;
- notification and approval behavior;
- concurrency rules.

### PR-015 — Observability

The operator can inspect:

- run and agent timelines;
- model/tool spans;
- event stream;
- tokens and costs;
- queue and worker state;
- errors, retries, circuit breakers, and latency;
- evaluation results;
- resource and GPU use.

## 4. Non-functional requirements

### NFR-001 — Local first
The product must function entirely on one Fedora workstation except for explicitly configured external providers and services.

### NFR-002 — Restart recovery
A process or host restart must not lose authoritative run state, approvals, tasks, events, or promoted artifacts.

### NFR-003 — Isolation
Untrusted execution must be isolated from the control plane and host according to the sandbox profile.

### NFR-004 — Auditability
Every authority-changing or side-effecting operation must be reconstructable from canonical events.

### NFR-005 — Extensibility
Providers, tools, MCP servers, agent definitions, team patterns, memory backends, and sandbox backends must use stable interfaces.

### NFR-006 — Performance
At the target desktop resolution, the UI must remain responsive while streaming events from multiple agents. Event ingestion must not block model or tool execution.

### NFR-007 — Accessibility
All primary workflows must be keyboard accessible. Focus, state, and approval controls must be visually clear.

### NFR-008 — Data integrity
Use transactions, idempotency keys, unique constraints, and optimistic concurrency for mutation boundaries.

### NFR-009 — Security
No secret may be sent to the browser, event log, model context, or tool output unless explicitly designed as a non-secret derived token.

### NFR-010 — Reproducibility
Historical runs must retain references to the exact versions of agent definitions, prompts, models, tools, policies, graphs, sandbox images, and context manifests used.
