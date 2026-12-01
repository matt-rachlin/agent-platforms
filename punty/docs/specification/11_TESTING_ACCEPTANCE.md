# 11 — Testing and Acceptance

## 1. Test layers

- unit;
- schema/property;
- database;
- contract;
- component;
- integration;
- end-to-end;
- security;
- restart/recovery;
- performance;
- visual regression.

## 2. Promotion gate

A phase cannot merge unless:

- formatting passes;
- lint passes;
- Python type checking passes;
- TypeScript type checking passes;
- unit tests pass;
- contract tests pass;
- migrations apply from empty DB;
- affected integration tests pass;
- security checks pass;
- visual snapshots pass where UI changed;
- documentation and ADRs are updated.

Recommended command:

```bash
just promote
```

`just promote` should run and attest the exact integration commit.

## 3. Core end-to-end scenarios

### E2E-001 — Create run and stream transcript
Create workspace/run, send goal, receive ordered events, reconnect SSE, verify no duplicates.

### E2E-002 — Root agent checkpoint recovery
Start run, checkpoint, terminate runtime worker, restart, resume and complete.

### E2E-003 — Premade child agent
Root agent selects premade Implementation Engineer, delegates task, receives result, UI shows topology.

### E2E-004 — Ad hoc child agent
Root proposes bounded specialist, factory attenuates grants, creates ephemeral definition/instance, agent completes.

### E2E-005 — Capability escalation denied
Child requests tool/network outside parent ceiling. Factory/broker denies and event records reason.

### E2E-006 — Tool approval
Agent requests network egress. Graph interrupts. Operator approves once. Job resumes. Approval scope expires.

### E2E-007 — Sandbox filesystem
Job can write isolated worktree but cannot read/write outside mounted paths.

### E2E-008 — Sandbox network
Default network denied. Allowlist works. Disallowed destination fails.

### E2E-009 — Model fallback
Primary fake provider fails transiently. Gateway selects allowed fallback and records route attempts.

### E2E-010 — Context provenance
Model request context inspector shows sources, hashes, tokens, citations, and trust labels.

### E2E-011 — Artifact lineage
Tool creates file; artifact promoted; immutable bytes and full lineage visible.

### E2E-012 — Memory candidate
Agent proposes memory; operator approves; later retrieval returns source-linked item.

### E2E-013 — Cancellation
Cancel run while model/tool active. Processes terminate, leases release, states settle, events complete.

### E2E-014 — Fork
Fork from checkpoint; child run has lineage and independent continuation.

### E2E-015 — Host restart
Restart entire stack during waiting approval and during active checkpointed graph. State recovers.

## 4. Security acceptance

- no raw secret in API responses;
- no raw secret in events/logs;
- no container socket in sandbox;
- non-root;
- no privileged mode;
- path traversal blocked;
- symlink escapes blocked;
- tool argument validation;
- approval cannot be replayed outside scope;
- execution envelopes authenticated and replay-protected;
- tainted content cannot authorize external writes;
- child capability is subset;
- resource limits enforced;
- sandbox cleanup verified.

## 5. Frontend acceptance

At 2048×1152:

- no external unused vertical band;
- all four main columns and bottom drawer fit;
- transcript remains primary;
- no accidental page scroll;
- pane scrolling works;
- focus order is coherent;
- active states use Red Pencil palette;
- Urbanist/Rubik/DM Mono load and render;
- visual snapshot matches approved tolerance.

At 1450×760:

- shell remains usable;
- no horizontal content clipping beyond intended minimum;
- controls remain reachable;
- terminal drawer can collapse.

## 6. Performance targets for v1

On target workstation:

- API p95 read query under 200 ms locally;
- command acceptance under 300 ms excluding external work;
- SSE event display under 250 ms from append;
- 10 concurrent active agents without UI degradation;
- event journal handles at least 100 events/second sustained in local test;
- transcript renders 10,000 events using virtualization;
- sandbox startup p95 under 3 seconds for warm local image;
- cancellation signal reaches worker under 1 second.

These are initial targets, not promises about external provider latency.

## 7. Test fixtures

Provide:

- fake model provider with scripted streams/errors/tool calls;
- fake tool adapter;
- fake executor;
- deterministic graph fixtures;
- sample workspaces/repos;
- agent/team definitions;
- event streams;
- approval fixtures;
- malicious path/network/secret inputs.
