# Codex continuation prompt — build the native Rust application

You are continuing inside the repository where the Agent Harness backend and web bootstrap have already been implemented.

Your next objective is to build the native Fedora/Wayland Rust desktop client described by this handoff.

## First actions

1. Read every document in this package.
2. Inspect the current repository and compare it with `docs/04_BACKEND_INTEGRATION.md`.
3. Do not assume the repository still matches the original bootstrap.
4. Record the current API, event vocabulary, data models, tests, and frontend implementation.
5. Write `docs/desktop/CURRENT_REPOSITORY_INTEGRATION.md` describing:
   - current backend endpoints;
   - current event types;
   - current frontend behavior worth preserving;
   - missing APIs required by the desktop;
   - any conflicts with this specification.
6. Create or update ADRs before making a framework-level decision.
7. Pin the chosen GPUI revision exactly. GPUI is pre-1.0 and must be isolated behind internal crates so later framework changes do not leak through the whole application.

## Mandatory implementation shape

Build a Rust workspace with a thin binary and modular crates. Adapt names to the existing repository, but preserve these boundaries:

```text
apps/desktop/                 native executable and composition root

crates/desktop_app/           application lifecycle, windows, routing
crates/desktop_shell/         dock/layout shell and pane registry
crates/desktop_state/         read models, actions, stores, subscriptions
crates/desktop_api/           typed REST/SSE client and backend capability discovery
crates/desktop_theme/         theme tokens, typography, icons, density
crates/desktop_components/    primitive reusable widgets
crates/desktop_widgets/       workbench widgets; no backend logic
crates/desktop_artifacts/     rich content and HTML-artifact renderer interfaces
crates/desktop_terminal/      log stream and future PTY interface
crates/desktop_testing/       fixtures, mock services, screenshot harness
```

A different split is acceptable only if it retains equally strict boundaries.

## Non-negotiable modularity requirements

- Every major pane is a registered widget with a stable ID and descriptor.
- Widget instances are created by factories through a `WidgetRegistry`.
- The application shell knows only widget contracts, not concrete pane types.
- Layout is serialized and loaded from configuration.
- Widgets do not call HTTP, SSE, filesystem, Git, model, or terminal code directly.
- All external effects pass through typed service traits.
- Widgets communicate through actions and shared read models, not direct references.
- Message content is rendered through a `MessageRendererRegistry`.
- HTML and other artifacts are rendered through an `ArtifactRenderer` interface.
- The Tools, KB, Agent, Cron, and Conf pages are registered configuration-page plugins.
- Theme values come from tokens; widget code contains no product colors or fonts.
- Icons come from one icon registry and one consistent icon language.
- The default three-column layout is one layout preset, not hard-coded application structure.
- It must be possible to:
  1. replace Task List with a different implementation;
  2. add a new right-side configuration page;
  3. add a new transcript message renderer;
  4. add a second application shell/layout;
  5. replace GPUI-facing primitives without changing domain/service crates.

Do not implement unstable Rust dynamic-library plugins in v1. Use compile-time registration and stable process/API extension points. Preserve a future plugin boundary.

## Integration rule

The Python Agent Harness remains authoritative. The desktop must use its API and canonical event stream. Do not duplicate:

- run/task/agent lifecycle;
- policy evaluation;
- approvals;
- model routing;
- tool grants;
- sandbox execution;
- memory or context policy;
- canonical event derivation.

Where the desktop needs missing data, add narrow backend endpoints and tests in the existing service rather than implementing divergent local logic.

## Delivery strategy

Use coordinated worktrees or subagents:

1. Desktop architecture and GPUI spike
2. Design system and primitive component library
3. API/SSE/state integration
4. Workbench widgets
5. Workspace/file/Git surfaces
6. Rich transcript/artifact rendering
7. Terminal/runtime stream
8. Configuration notebook
9. QA, accessibility, and Fedora packaging

Each branch must have a written task brief, tests, and a handoff note. Integrate only after the architecture guardian and QA agent approve the exact combined commit.

## Completion target

Deliver a production-quality native desktop vertical slice that:

- launches on Fedora Wayland;
- connects to the existing Agent Harness;
- lists/selects workspaces and runs;
- streams a canonical transcript;
- displays tasks and live agents;
- displays the live topology graph;
- sends messages with inference/model/mode/thinking selections;
- displays approvals and permits decisions;
- browses workspace files and Git state;
- shows workspace conversations;
- shows runtime/tool output;
- supports the Tools, KB, Agent, Cron, and Conf pages;
- persists layout, theme, window state, and selected workspace/run;
- includes a deterministic mock-data mode;
- visually matches the supplied reference at 1920×1080 and remains usable at the operator's actual display size.

Do not stop at scaffolding. Take the native client through a working, tested vertical slice. Clearly document anything that remains dependent on the target workstation or missing backend features.
