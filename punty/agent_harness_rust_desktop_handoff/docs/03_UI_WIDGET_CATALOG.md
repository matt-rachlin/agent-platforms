# 03 — UI Widget Catalog

The numbered regions refer to `reference/ui_region_map.png`.

## 1. Task List Widget

### Purpose
Allow agents and the operator to inspect and manage the current run plan.

### Displays
- task title and description;
- state: queued, assigned, running, blocked, completed, failed, cancelled;
- assignee agent;
- task color used to associate agents and graph nodes;
- dependency/block reason;
- elapsed time or completion time;
- acceptance/evidence summary.

### Actions
- select task;
- create task;
- mark complete where policy permits;
- reassign;
- request cancellation;
- inspect evidence;
- filter by state/agent.

### Data source
Backend run-task projection. Never maintain a second authoritative task list locally.

## 2. Agent Roster Widget

### Purpose
Show active agents and their task association at a glance.

### Displays
- agent name/title;
- current state;
- assigned task color;
- model profile;
- current activity;
- parent/team relationship;
- waiting/block reason.

### Actions
- select agent;
- open agent inspector;
- address agent in composer;
- request pause/cancel;
- open definition;
- follow agent output.

## 3. Agent Topology Widget

### Purpose
Render the live multi-agent architecture.

### Requirements
- arbitrary topology, not a fixed tree;
- parent/child and peer relationships;
- nested teams;
- active edge highlighting;
- task-color nodes;
- state shape/outline independent of color;
- pan/zoom for large graphs;
- selection and keyboard navigation;
- fallback list view for accessibility.

### Data
Team instances, agent instances, graph-local metadata, and agent-message relationships.

The widget is a renderer of a topology read model. It must not infer authoritative relationships from visual position.

## 4. Usage and Context Meters

### Displays
- Ollama subscription five-hour window;
- Ollama weekly window;
- current conversation/model context use;
- optional run cost/budget;
- provider quota state.

### Requirements
- labels and percentages;
- thresholds;
- timestamps for last refresh;
- unavailable/unknown state;
- provider adapter abstraction;
- no scraping logic inside the widget.

## 5. Activity Indicator

### States
- idle;
- planning;
- thinking;
- executing;
- waiting for tool;
- waiting for approval;
- streaming;
- reconnecting;
- failed;
- completed.

Use text plus color/animation. Respect reduced motion.

## 6. Canonical Transcript Widget

### Purpose
The main run history.

### Requirements
- virtualized list;
- canonical event order;
- user, agent, system, tool, approval, task, artifact, and unknown cards;
- partial streaming updates;
- message renderer registry;
- rich media;
- embedded artifact preview;
- citations and source references;
- expand/collapse verbose details;
- copy/export;
- jump to task/agent/tool/file/artifact;
- filter event kinds without changing canonical order;
- show pending local command state until reconciled.

The transcript is derived from canonical events. It is not a separate chat table.

## 7. Inference Controls Widget

Four initial controls:

- inference provider/profile;
- model;
- mode;
- thinking setting.

The desktop sends these as request preferences or overrides. The backend remains responsible for validating them and selecting a concrete route.

Controls must:

- populate from backend capabilities/catalog;
- show unavailable models;
- preserve per-workspace defaults;
- show the effective routed model after execution;
- distinguish requested from effective values.

## 8. Composer Widget

### Supports
- multiline text;
- send;
- commands;
- address agent;
- attach context;
- attach files/artifacts;
- select mode/model preferences;
- drag/drop;
- history;
- command completion;
- disabled state while disconnected if command cannot queue.

The composer emits a typed action. It never calls the API directly.

## 9. Runtime Terminal Widget

### V1
Show background model/tool/execution events that are too verbose for the transcript:

- tool calls;
- stdout/stderr;
- build/test output;
- artifact capture;
- sandbox lifecycle;
- event diagnostics.

### Future
Interactive PTY sessions.

### Controls
- stream tabs;
- agent/job filter;
- follow/pause;
- search;
- copy;
- clear local view;
- open full terminal window.

Clearing the view must not delete canonical backend logs.

## 10. Workspace Browser Widget

Composed from replaceable subwidgets:

- workspace selector;
- add-directory action;
- file toolbar;
- file tree;
- file preview/editor handoff;
- Git status summary.

### File explorer
- lazy tree loading;
- nested folders;
- icons by file type;
- selected state;
- modified/added/untracked decorations;
- filter/search;
- refresh;
- collapse all;
- keyboard navigation;
- path safety;
- large directory handling;
- symlink treatment defined by backend policy.

### Git summary
- repository root;
- branch;
- upstream;
- ahead/behind;
- worktree;
- dirty counts;
- detached/error states.

The backend should provide Git information. Do not silently use a different local interpretation if the backend owns worktrees.

## 11. Workspace Conversation Browser

The existing backend may represent conversations as runs. The desktop should use the final domain model selected during repository audit.

Displays:

- title;
- summary;
- last activity;
- state;
- agent count;
- active/archived;
- pinned status;
- schedule/source where relevant.

Actions:

- load;
- create;
- rename;
- pin/archive;
- fork;
- search.

## 12. Configuration Notebook

The notebook is a host for registered pages.

### Tools page
- browse native, MCP, API, and workspace tools;
- enable/disable within allowed policy;
- health and version;
- capability scopes;
- approval class;
- details/manifest;
- filters and search.

### KB page
- list vector/knowledge stores;
- attach/detach;
- show type, source, size, index status, permissions;
- retrieval settings;
- memory write mode;
- refresh/reindex actions.

### Agent page
- list premade, workspace, imported, and ad hoc definitions;
- enable/disable availability;
- create, edit, clone, export, deprecate, delete where allowed;
- inspect model, tools, memory, workspace, delegation, limits, and evaluation;
- schema-aware editor;
- validation errors;
- diff/version history.

### Cron page
- list schedules;
- create/edit/remove;
- enable/pause;
- run now;
- show last/next run;
- bind workspace, agent/team, prompt, model policy, and budget;
- cron expression plus human-readable translation;
- timezone.

### Conf page
- appearance;
- density;
- shortcuts;
- connection endpoint;
- default provider/model/mode;
- notification behavior;
- log level;
- retention display;
- update channel;
- developer options.

Do not use Conf as a dumping ground for domain-specific features that deserve their own page.
