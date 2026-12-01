# 02 — Frontend Specification

## 1. Visual baseline

The normative mockup is `docs/reference/frontend_mockup_v04.html`.

### Typography

- Urbanist: product identity, section hierarchy, prominent labels, agent names
- Rubik: normal UI text, transcript prose, descriptions, forms
- DM Mono: IDs, timestamps, model names, paths, telemetry, terminal, policy values

### Color system — Red Pencil

Use the exact tokens from the master specification. All colors must be CSS variables. Light surfaces dominate; dark graphite is reserved for the global icon rail and bottom work drawer. Vermillion indicates active state, system attention, and critical hierarchy—not every clickable control.

## 2. Desktop target

Primary design target: approximately 2048×1152.

Minimum supported dense desktop viewport: 1450×760.

The shell must consume the full viewport without unused external bands. Individual panes scroll internally.

## 3. Shell layout

```text
┌────┬────────────────────────────────────────────────────────────────┐
│    │ top system/status bar                                          │
│icon├──────────────┬──────────────────────────────┬───────────────────┤
│rail│ run browser  │ canonical transcript         │ inspector         │
│    │              │                              │                   │
│    │              ├──────────────────────────────┴───────────────────┤
│    │              │ bottom terminal / task / event / diff drawer    │
│    └──────────────┴───────────────────────────────────────────────────┤
│             global health / shortcuts / connection status            │
└───────────────────────────────────────────────────────────────────────┘
```

## 4. Global icon rail

Entries:

1. Workbench
2. Runs
3. Tasks
4. Agents
5. Files
6. Context and Memory
7. Models
8. Tools and MCP
9. Artifacts
10. Automations
11. Observability
12. Settings

Requirements:

- use a consistent 24×24 icon grid;
- rounded joins and restrained line weights;
- small vermillion accents for meaning, not decoration;
- custom product icon wrapper;
- keyboard shortcuts and tooltips;
- active section marked by a left vermillion rail and graphite tile.

## 5. Top status bar

Displays:

- product mark;
- workspace selector;
- current run ID/title;
- project/branch/worktree;
- run state;
- root agent;
- logical and concrete model;
- context use;
- cost;
- connection/health state.

Clicking each item opens the corresponding inspector or command palette target.

## 6. Left run browser

Tabs:

- Runs
- Tasks
- Saved

Capabilities:

- search;
- group by Active, Today, Yesterday, Older;
- states: running, waiting, interrupted, complete, failed, cancelled, archived;
- summary: agents, tools, elapsed, cost, approval count;
- pin/archive;
- context menu;
- drag or keyboard reorder only where semantically meaningful.

The browser shows projections; opening a run subscribes to its event stream.

## 7. Canonical transcript

### Event card types

- user message;
- agent message;
- structured response;
- plan created/updated;
- task change;
- agent/team creation;
- model call;
- tool call;
- execution job;
- approval;
- file change;
- artifact;
- memory;
- checkpoint;
- error/retry;
- run completion.

Every event card supports:

- timestamp;
- actor;
- event type;
- run/turn/task linkage;
- model/tool/workspace where relevant;
- compact and expanded view;
- copy reference;
- open in inspector;
- fork from eligible checkpoint;
- raw payload in developer mode.

### Streaming

Use SSE for event stream and normalized token/update chunks. The client must:

- reconnect with last event ID;
- deduplicate;
- preserve sequence;
- show disconnected/rejoining state;
- render partial token streams without committing them as final messages;
- replace partial cards with canonical completion events.

### Transcript filters

- All
- Messages
- Agents
- Models
- Tools
- Files
- Approvals
- Errors
- Artifacts

Filters do not change canonical order.

## 8. Composer

Supports:

- message input;
- slash commands;
- `@agent` addressing;
- attach context, files, artifacts, tasks;
- run mode: discuss, plan, execute, review;
- model profile override within policy;
- queue message while agent is busy;
- stop/cancel;
- keyboard submit;
- history.

The browser never sees provider secrets.

## 9. Right inspector

Top-level tabs:

- Run
- Agents
- Context
- Approval

Additional tabs may be opened dynamically for model call, tool call, file, artifact, memory, task, or event.

### Run inspector

- state, task progress, elapsed, cost;
- live topology;
- context budget;
- effective environment;
- policy summary;
- checkpoints;
- recent events.

### Agent inspector

- effective frozen definition;
- parent/team lineage;
- current task;
- model policy and concrete selection;
- tools/capabilities;
- workspace/sandbox;
- memory scopes;
- budgets;
- mailbox;
- graph state;
- lifecycle controls.

### Context inspector

- exact context manifest;
- source list;
- token allocation;
- trust/taint;
- transformations;
- citations;
- diff from prior call.

### Approval inspector

- request;
- side effects;
- policy explanation;
- duration/scope;
- edit/approve/deny controls;
- decision history.

## 10. Bottom work drawer

Tabs:

- Terminal
- Tasks
- Problems
- Events
- Git Diff

Requirements:

- resizable and collapsible;
- terminal is xterm.js over a scoped PTY WebSocket;
- drawer can target selected run/agent/workspace;
- task list supports keyboard navigation;
- problems link to logs/events/files;
- Git diff supports file navigation and approval;
- drawer state is local UI preference, not domain state.

## 11. Dedicated screens

### Agent Studio

- catalog list;
- filters by source/status/capability/model/domain;
- schema-aware form and YAML mode;
- version diff;
- evaluation results;
- dependency graph;
- promote/deprecate.

### Team Builder

- topology canvas;
- agent selectors;
- edge/handoff definitions;
- joins/evaluators;
- failure and retry behavior;
- capability preview;
- test fixture runner.

### Models

- providers and model profiles;
- health/capabilities/cost/latency;
- route explanation;
- fallback editing;
- local model load state.

### Tools/MCP

- tool catalog;
- manifest details;
- MCP connection lifecycle;
- test console;
- permissions/scopes;
- health and errors.

### Context/Memory

- knowledge sources;
- ingestion jobs;
- vector index state;
- memory search;
- memory candidates;
- source viewer;
- delete/correct/retention.

### Artifacts

- gallery/list;
- previews;
- lineage;
- versions/comparisons;
- export/download.

### Observability

- run timelines;
- model/tool traces;
- worker and queue health;
- token/cost charts;
- errors/retries;
- evaluation trends.

## 12. Frontend architecture

Recommended packages:

- `features/runs`
- `features/transcript`
- `features/tasks`
- `features/agents`
- `features/teams`
- `features/context`
- `features/models`
- `features/tools`
- `features/approvals`
- `features/files`
- `features/artifacts`
- `features/observability`
- `components/event-cards`
- `components/inspectors`
- `components/workbench`
- `lib/api`
- `lib/events`
- `lib/terminal`
- `lib/design-system`

TanStack Query owns server/cache state. Zustand owns ephemeral workbench layout and selection state. Do not duplicate authoritative run state into a global mutable store.

## 13. Accessibility and keyboard

Minimum shortcuts:

- `Ctrl/Cmd+K`: command palette
- `Ctrl/Cmd+P`: file search
- `Ctrl/Cmd+Shift+A`: agent selector
- `Ctrl/Cmd+J`: toggle bottom drawer
- `Ctrl/Cmd+Enter`: submit
- `Esc`: stop/cancel current interaction or close transient UI
- `Alt+1..9`: switch primary section

Approvals require explicit focused action and cannot be accepted by a single ambiguous keystroke.

## 14. Frontend acceptance

The first frontend milestone is complete when:

- it visually matches v0.4 at the target viewport;
- it renders fixture events for every card type;
- it reconnects and deduplicates SSE events;
- it opens inspector targets;
- terminal connects to a mock PTY;
- layout is keyboard operable;
- Playwright visual snapshots pass at 2048×1152 and 1450×760.
