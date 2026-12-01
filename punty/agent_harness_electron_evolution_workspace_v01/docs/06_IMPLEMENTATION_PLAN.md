# 06 — Multi-Agent Implementation Plan

## Milestone 0 — Live audit and contracts

Owner: architecture/integration agent.

- checkpoint repository;
- run existing gates;
- audit live Skills/Hooks/Git/Electron code;
- update OpenAPI/event/schema plan;
- approve ADRs;
- create branch/worktree map.

Gate: no duplicate service and no unreviewed architectural divergence.

## Milestone 1 — Contract and migration foundation

Owners: contract/data agents.

- schemas for Skill, Hook, Git repository/worktree/integration;
- IDs and event vocabulary;
- DB migrations;
- repository interfaces;
- projection models;
- generated client types.

Gate: schema, migration, event and replay tests.

## Milestone 2 — Skills subsystem

Owner: Skills engineer.

- Registry, Compiler, Resolver, Invocation and Evaluation services;
- API/commands/events;
- built-in examples;
- capability non-expansion;
- slash parser/client;
- Skills UI and editor seam.

Gate: all Skills acceptance tests.

## Milestone 3 — Hooks subsystem

Owner: Hooks engineer.

- registry, deterministic ordering, runner and result contract;
- trust gate and sandbox runner;
- lifecycle integration;
- LangChain adapter;
- API/events/UI;
- simulation/test tools.

Gate: ordering, trust, failure, timeout, replay and security tests.

## Milestone 4 — Git workspace service

Owner: Git workspace engineer.

- initialization/import;
- repository records;
- linked worktree lifecycle;
- branch/commit/integration/promotion;
- private remote adapter;
- credential broker boundary;
- Git UI projections.

Gate: concurrent worktree, main protection, exact promotion, recovery and security tests.

## Milestone 5 — Electron widget runtime

Owner: frontend architecture agent.

- packages/contracts;
- widget/layout/config/transcript/artifact/command registries;
- layout manifests/migrations;
- platform adapters;
- story/widget laboratory;
- base workbench shell.

Gate: replacement contract tests.

## Milestone 6 — UI integration

Owners: domain widget agents.

- implement seven config pages;
- connect skills command palette;
- worktree strip and expanded Git widget;
- Hooks page;
- preserve tasks/agents/topology/shells/transcript/terminal;
- fit sidebars across target viewports.

Gate: functional and visual tests.

## Milestone 7 — Security and reliability

Owners: security and QA agents.

- workspace trust abuse tests;
- malicious Skill/Hook packages;
- Git path/symlink/credential tests;
- Electron IPC/CSP review;
- event replay/restart recovery;
- performance and accessibility.

## Milestone 8 — Integration and promotion

One integration owner:

- integrates exact source commits;
- resolves conflicts in integration worktree;
- runs all gates on exact commit;
- records attestation/evidence;
- operator promotes exact commit.

## Required specialist worktrees

```text
ah/evolution/skills
ah/evolution/hooks
ah/evolution/git-workspaces
ah/evolution/widget-runtime
ah/evolution/ui-integration
ah/evolution/security
ah/evolution/qa
ah/integration/electron-evolution
```

Adapt naming to the live branch convention while preserving one worktree per specialist.
