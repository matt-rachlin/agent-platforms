# 06 — Implementation Plan

## Phase 0 — Repository audit and technical spikes

Deliver:

- current integration report;
- ADR for GPUI revision and pin;
- minimal GPUI window on Fedora Wayland;
- async service integration spike;
- SSE reconnect spike;
- HTML artifact rendering spike;
- screenshot harness spike;
- final Rust workspace/module plan.

Do not begin broad widget implementation before these spikes pass.

## Phase 1 — Foundation

Build:

- Rust workspace;
- GPUI adaptation crate;
- application lifecycle;
- theme tokens;
- icon registry;
- primitive component storybook/gallery;
- action/store/effect architecture;
- widget registry;
- config-page registry;
- renderer registries;
- layout model and persistence;
- mock services and deterministic fixture mode.

Acceptance:
- shell renders from a layout file;
- placeholder widgets register through factories;
- a test can replace a widget.

## Phase 2 — Backend client and projections

Build:

- typed API client;
- capabilities discovery;
- SSE stream and cursor resume;
- event reducers;
- connection status;
- workspace/run selection;
- offline/error states;
- mock backend.

Acceptance:
- desktop connects to existing service;
- event stream updates a run read model;
- reconnect resumes without duplicate events.

## Phase 3 — Core workbench

Parallel tasks:

- Task List;
- Agent Roster;
- Agent Topology;
- Usage/Activity;
- Transcript;
- Inference Controls;
- Composer;
- Approvals.

Acceptance:
- live run vertical slice works end-to-end.

## Phase 4 — Workspace and runtime surfaces

Build:

- workspace selector and portal directory picker;
- file tree;
- Git summary;
- conversation browser;
- runtime log terminal;
- file/artifact actions;
- missing backend endpoints and tests.

## Phase 5 — Configuration notebook

Build registered pages:

- Tools;
- KB;
- Agent;
- Cron;
- Conf.

Each page has its own module, tests, services, and action handlers.

## Phase 6 — Rich content and artifacts

Build:

- renderer registry;
- Markdown/code/image/file renderers;
- tool and plan cards;
- HTML artifact preview/backend;
- isolated artifact view;
- large content virtualization;
- attachment upload.

## Phase 7 — Quality and packaging

- keyboard and command palette;
- accessibility;
- visual regression;
- performance profiling;
- error-state review;
- crash recovery;
- desktop file and app launcher;
- rootless local startup integration;
- release bundle;
- user-systemd/launcher documentation if required.

## Multi-agent implementation workflow

Recommended concurrent worktrees:

1. `desktop-architecture`
2. `desktop-design-system`
3. `desktop-api-state`
4. `desktop-core-widgets`
5. `desktop-workspace-git`
6. `desktop-rich-content`
7. `desktop-terminal`
8. `desktop-config-pages`
9. `desktop-qa`

Rules:

- every task brief identifies contracts touched;
- agents may not edit another worktree;
- shared-contract changes require architecture approval;
- each branch includes tests and a handoff note;
- integration is performed in dependency order;
- final promotion tests the exact combined commit.

## Definition of done

A feature is not done because it renders.

It is done when:

- its contract is documented;
- mock and real service modes work;
- empty/loading/error/permission states exist;
- keyboard operation works;
- accessibility labels exist;
- tests pass;
- screenshot scenarios exist;
- no concrete-widget coupling was added;
- backend changes have their own tests;
- event/state reconciliation is correct.
