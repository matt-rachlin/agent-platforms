# 12 — Multi-Agent Build Playbook for Claude Code

## 1. Objective

Claude Code should build this project as an orchestrated engineering program, not as one long undifferentiated coding session.

## 2. Orchestrator responsibilities

The top-level Claude Code session:

- reads all specifications;
- identifies conflicts and blocking questions;
- maintains the phase plan;
- creates worktrees and specialist tasks;
- freezes shared contracts;
- tracks dependencies;
- integrates branches;
- runs promotion gate;
- updates status and ADRs;
- does not delegate final architectural responsibility.

## 3. Specialist agents

### Architecture Guardian
Owns contract consistency, boundaries, ADR review, and dependency direction.

### Frontend Engineer
Owns React workbench, design system, event cards, inspectors, terminal UI, accessibility, visual tests.

### Control Plane Engineer
Owns workspaces, runs, tasks, lifecycle, policy integration, events, projections, API commands.

### Agent Runtime Engineer
Owns agent schemas, Agent Factory, LangChain integration, LangGraph runtime, checkpoints, dynamic teams.

### Model Gateway Engineer
Owns model catalog, profiles, provider adapters, routing, fallback, usage.

### Tool and Execution Engineer
Owns tool manifests, capability broker, executor, sandbox profiles, PTY, result envelope.

### Context and Memory Engineer
Owns context manifests, retrieval, ingestion, LanceDB, memory candidates.

### Security Reviewer
Reviews capability attenuation, secrets, sandbox, network/filesystem, taint, approvals, logging.

### QA and Integration Engineer
Owns fixtures, integration tests, E2E, recovery, promotion gate, merge verification.

### Documentation Engineer
Maintains docs, examples, generated API/schema references, operator/developer guides.

## 4. Worktree protocol

- branch format: `phase-XX/<agent>/<task>`
- one worktree per specialist branch;
- no shared uncommitted files;
- task brief names exact owned files and contracts;
- agent commits before handoff;
- orchestrator reviews diff and tests;
- integration branch is created from the exact base;
- conflicts are resolved by integration owner, not hidden by rebasing agents.

## 5. Contract-first sequence

Before parallel implementation, merge:

- typed IDs;
- error model;
- event envelope/vocabulary;
- Agent Definition schema;
- Model Request/Response;
- Tool Manifest;
- Execution Envelope/Result;
- Context Manifest;
- API command envelope.

Specialists build against these contracts.

## 6. Task brief template

Every delegated task includes:

- objective;
- source documents;
- files owned;
- interfaces consumed;
- interfaces produced;
- acceptance criteria;
- required tests;
- prohibited changes;
- security considerations;
- exact verification commands;
- return format.

## 7. Agent handoff format

Specialist returns:

- summary;
- commits;
- files changed;
- contracts implemented;
- tests and results;
- migrations;
- security notes;
- deviations/open issues;
- integration instructions.

## 8. Review pattern

For important changes:

1. implementer;
2. independent reviewer;
3. security reviewer if authority/execution/data;
4. integration owner;
5. full gate.

Reviewers should inspect code and tests, not rely on implementer summary.

## 9. Phase board

Maintain `docs/implementation/STATUS.md` with:

- milestone;
- tasks;
- dependencies;
- owner/worktree;
- state;
- commit;
- gate result;
- blockers.

## 10. Merge and promotion

`just promote` must:

- verify clean tree;
- identify exact integration commit;
- run migration tests;
- run all mandatory checks;
- run relevant integration/E2E/security/visual checks;
- generate attestation with commit, manifest, commands, tool versions, and results;
- merge/promote only on success.

## 11. Use of lower-cost agents

Use faster/cheaper agents for:

- bounded documentation extraction;
- fixture creation;
- mechanical adapters;
- repetitive tests;
- style cleanup.

Use stronger agents for:

- architecture;
- event/data models;
- concurrency;
- security;
- dynamic orchestration;
- integration debugging.

## 12. Failure behavior

When a specialist fails:

- keep branch/worktree;
- record failure;
- do not merge partial code;
- assign diagnostic reviewer;
- refine task;
- retry or replace agent;
- preserve useful artifacts.

When two branches pass alone but conflict together:

- construct exact integration commit;
- run full gate;
- fix interaction in dedicated integration branch;
- never claim both are complete until integrated gate passes.
