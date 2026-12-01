# 01 — Rust Desktop Application Specification

## 1. Purpose

The Rust desktop application is the native operator interface for Agent Harness.

It is not a second control plane. It does not decide what an agent may do, execute arbitrary tools, own canonical run state, or maintain an independent chat history. It sends authenticated commands to the existing Agent Harness service, consumes canonical events and projections, and presents the resulting system state in a dense, transparent desktop workbench.

The application should feel like a native synthesis of:

- an agent conversation environment;
- a terminal and developer workbench;
- a live multi-agent operations console;
- a workspace and Git browser;
- a tool, model, memory, and scheduling control surface.

## 2. Product goals

The desktop must:

- preserve the information architecture shown in the visual references;
- be fast and keyboard-friendly;
- display live agent activity and background execution without flooding the conversation;
- support rich message content and HTML artifacts;
- allow the operator to understand effective models, tools, policies, workspaces, budgets, and context;
- expose approvals prominently;
- allow multiple workspaces and workspace-associated conversations;
- support configuration and extension without growing one monolithic view;
- allow future alternate shells, layouts, and interfaces.

## 3. Architectural position

```text
Rust Desktop
    │ commands / queries / file transfer
    │ REST or equivalent typed API
    ▼
Agent Harness API / Control Plane
    │
    ├── canonical event stream → Rust Desktop projections
    ├── model gateway
    ├── tool broker
    ├── execution manager
    ├── context and memory
    └── workspaces and artifacts
```

The desktop owns:

- window lifecycle;
- local presentation state;
- layout and pane state;
- keyboard bindings;
- local caches of projections;
- rendering;
- native file/directory selection;
- local notifications;
- connection/reconnection state.

The desktop does not own:

- authoritative workspaces, runs, tasks, agents, teams, approvals, or artifacts;
- policy;
- execution;
- model selection decisions beyond user-supplied requests/overrides;
- tool authorization;
- memory retention;
- canonical events.

## 4. Target technology

### 4.1 UI framework

Use **GPUI** as the native UI framework.

Requirements:

- pin an exact crate version or Git revision;
- record the revision in an ADR and lockfile;
- create a thin internal adaptation layer;
- keep GPUI types out of API, domain, and service crates;
- expect breaking changes because GPUI is pre-1.0;
- build and test on the operator's Fedora/Wayland system before expanding scope.

Do not spread raw GPUI APIs through every feature module.

### 4.2 Async and networking

Recommended baseline:

- Tokio or an equivalent runtime owned by the service layer;
- `reqwest` or equivalent typed HTTP client;
- an SSE client for canonical events;
- Serde for contracts;
- `tracing` for desktop logs;
- exponential reconnect with cursor-based event resume.

Widgets must not own runtime handles or network clients.

### 4.3 Native integration

Hide each native integration behind a trait:

- directory picker through XDG Desktop Portal;
- clipboard;
- desktop notifications;
- application launcher metadata;
- URL opener;
- keychain/secret reference integration if needed;
- window-state persistence.

### 4.4 Terminal

The main terminal panel initially displays structured background execution and tool output.

Define a terminal interface that supports two modes:

1. `LogStreamSurface` — canonical event/tool stream, required for v1.
2. `PtySurface` — interactive PTY session, optional until backend support exists.

Do not couple the UI to a specific terminal emulator crate.

### 4.5 HTML artifacts

HTML content is untrusted.

Define an `ArtifactRenderer` interface and support at least:

- native text/Markdown/code/image/file renderers;
- HTML preview renderer;
- open-in-isolated-view action;
- fallback renderer if an inline webview backend is unavailable.

The implementation must perform a short technical spike on Fedora Wayland before selecting a webview approach. If using WebKitGTK/Wry or another embedded engine:

- isolate it behind `desktop_artifacts`;
- disable direct filesystem access;
- deny arbitrary network access by default;
- use a strict Content Security Policy;
- use a unique origin per artifact;
- prohibit access to application secrets;
- make all host interaction explicit through a narrow message bridge.

The transcript contract must not depend on the chosen HTML backend.

## 5. Window and layout

### 5.1 Default workbench

The default window is a three-column workbench:

```text
┌─────────────────┬─────────────────────────────────────┬──────────────────┐
│ Left Operations │ Main Conversation / Input / Runtime │ Workspace / Conf │
└─────────────────┴─────────────────────────────────────┴──────────────────┘
```

Target visual reference: `reference/html_mockup_v01.png`.

Reference canvas: 1920×1080.

The app must remain usable at:

- 1660×930;
- 1920×1080;
- 2048×1152;
- common fractional Wayland scale factors.

### 5.2 Layout model

The layout must be described by data, not hard-coded widget nesting.

The model must support:

- columns, rows, tabs, stacks, and split ratios;
- minimum and preferred sizes;
- collapsible panes;
- hidden panes;
- alternate presets;
- per-workspace and global layout persistence;
- future drag/drop and docking.

V1 may expose only resize/collapse/preset actions, but the underlying model must not prevent later rearrangement.

### 5.3 Persisted desktop state

Persist locally:

- window geometry;
- maximized/fullscreen state;
- selected layout preset;
- splitter positions;
- selected workspace/run;
- active configuration tab;
- collapsed panes;
- local filter/search text where appropriate;
- theme and density.

Do not persist secrets in desktop state.

## 6. Canonical data flow

The desktop follows unidirectional data flow:

```text
User input
→ DesktopAction
→ Store / Effect Coordinator
→ Service trait
→ Backend command/query
→ canonical events / response
→ projection reducers
→ read models
→ widgets render
```

No widget may mutate another widget.

No widget may update domain state optimistically unless the action contract defines how the pending state is reconciled with canonical events.

## 7. Workbench regions

See `reference/ui_region_map.png`.

1. Task List
2. Live Agents and Topology
3. Usage Meters and Activity
4. Rich Canonical Transcript
5. Inference Controls
6. Composer
7. Runtime Terminal
8. Workspace, File Explorer, and Git
9. Workspace Conversations
10. Configuration Notebook

Detailed behavior is in `03_UI_WIDGET_CATALOG.md`.

## 8. Keyboard model

The workbench must be operable without a mouse.

Baseline bindings:

- `Ctrl/Cmd+K` — command palette
- `Ctrl/Cmd+P` — workspace file search
- `Ctrl/Cmd+Shift+A` — agent library
- `Ctrl/Cmd+Enter` — send
- `Escape` — close modal/cancel transient state
- `Alt+1..5` — configuration pages
- `Alt+Left/Right` — previous/next conversation or run
- `Ctrl/Cmd+Shift+P` — pause/resume run
- `Ctrl/Cmd+Shift+X` — request run cancellation, with confirmation
- `F6` or configured equivalent — cycle major panes

All bindings must be configurable and exposed through the command registry.

## 9. Accessibility

At minimum:

- visible keyboard focus;
- semantic labels for every control;
- non-color status indicators;
- configurable text scale and density;
- sufficient contrast;
- screen-reader names where supported by GPUI;
- no critical interaction available only through hover;
- reduced-motion setting;
- keyboard-accessible tree, tabs, lists, graph nodes, and approvals.

## 10. Error and connection states

The UI must explicitly handle:

- backend unavailable;
- reconnecting event stream;
- stale projection;
- malformed/unknown event;
- permission denied;
- missing capability;
- provider unavailable;
- workspace missing or moved;
- file changed between read and write;
- run failed/cancelled;
- approval expired;
- artifact renderer unavailable.

Errors should be represented through typed view models, not free-form strings scattered through widgets.
