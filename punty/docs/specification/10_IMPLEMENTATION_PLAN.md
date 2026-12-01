# 10 — Implementation Plan

## 1. Strategy

Build the vertical spine first:

```text
command → state transition → canonical event → projection → UI
```

Then add:

```text
runtime → model gateway → tool broker → executor → context/memory
```

Do not build every screen before the authoritative event path exists.

## 2. Milestone 0 — Repository and contracts

Deliver:

- monorepo;
- Python/TypeScript toolchains;
- CI;
- formatting/linting/type checking;
- shared typed IDs;
- error model;
- event envelope/vocabulary;
- JSON schemas;
- base DB migration;
- justfile;
- dev containers;
- reference artifacts copied into docs.

Gate:

- clean install;
- all checks pass;
- ID and schema tests;
- event append/outbox test.

## 3. Milestone 1 — Static workbench and fixture system

Deliver:

- React shell matching v0.4;
- design tokens;
- icon system;
- pane layout;
- event-card registry;
- mock run fixtures;
- inspector;
- bottom drawer;
- responsive/visual tests.

No backend dependency required beyond fixture API.

## 4. Milestone 2 — Control plane and event streaming

Deliver:

- workspace/session/run/turn/task APIs;
- event journal and hash chain;
- outbox;
- projections;
- SSE with reconnect/dedup;
- run browser and transcript on real events;
- local auth/session;
- idempotent commands.

## 5. Milestone 3 — Single-agent LangGraph runtime

Deliver:

- runtime worker;
- graph thread/checkpoints;
- root agent definition;
- fake model gateway;
- message streaming;
- interrupts;
- cancel/resume/restart recovery;
- runtime directory.

## 6. Milestone 4 — Agent Factory and dynamic teams

Deliver:

- agent/team schemas and registry;
- effective grant compiler;
- premade agents;
- ad hoc proposal/validation;
- dynamic tool-wrapped child agent;
- static subgraph team;
- live topology UI;
- agent inspector;
- task delegation/message contracts.

## 7. Milestone 5 — Model Gateway

Deliver:

- logical profiles;
- provider catalog;
- fake provider;
- OpenAI-compatible adapter;
- one additional remote provider adapter;
- Ollama/local adapter;
- route explanation;
- usage/cost;
- fallback;
- UI model catalog.

## 8. Milestone 6 — Tool Broker and Executor

Deliver:

- tool manifests;
- native filesystem/shell/Git/build/test tools;
- effective grant calculation;
- approval interrupt;
- execution envelopes;
- executor service;
- rootless Podman sandbox;
- PTY;
- result envelope;
- tool/terminal UI.

## 9. Milestone 7 — Context, knowledge, and memory

Deliver:

- context manifests;
- token allocation;
- file/tool/message inputs;
- source registry;
- ingestion;
- LanceDB;
- hybrid retrieval;
- explicit memory tools;
- memory candidate approval;
- context/memory UI.

## 10. Milestone 8 — Artifacts, approvals, observability

Deliver:

- content-addressed artifact store;
- previews/download;
- approval console;
- OpenTelemetry;
- run timelines;
- evaluation registry;
- cost dashboards;
- export/fork/replay improvements.

## 11. Milestone 9 — Hardening and local packaging

Deliver:

- Podman Compose/Quadlet;
- installer;
- `punty doctor`;
- backup/restore;
- resource limits;
- security test suite;
- restart and chaos tests;
- documentation;
- performance tuning;
- release candidate.

## 12. Parallel work rules

Parallelize only after shared contracts merge.

Safe examples:

- frontend shell vs database migrations after contract freeze;
- provider adapters against model interface;
- tool adapters against tool manifest;
- event-card renderers against event fixtures;
- premade agent definitions against schema.

Unsafe examples:

- multiple agents editing event vocabulary;
- multiple agents designing same API;
- executor and broker independently inventing envelope;
- UI and backend independently defining event semantics.

## 13. Phase artifacts

Each milestone produces:

- implementation plan;
- ADRs;
- code;
- migrations;
- tests;
- fixture data;
- security review;
- updated docs;
- gate attestation.
