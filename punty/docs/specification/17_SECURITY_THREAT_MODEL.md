# 17 — Security Threat Model

## 1. Assets

- operator files and repositories;
- provider/API credentials;
- workspace policy;
- model context;
- private knowledge and memory;
- host resources;
- artifact integrity;
- canonical event history;
- package and sandbox images.

## 2. Adversaries and failure sources

- malicious or compromised external content;
- prompt injection;
- buggy/misaligned models;
- compromised MCP server or API;
- malicious repository/tool output;
- vulnerable sandboxed code;
- replayed execution request;
- compromised provider;
- accidental operator approval;
- defective implementation agent.

## 3. Trust boundaries

- browser to API;
- API to control plane;
- control plane to runtime;
- runtime to model provider;
- runtime to capability broker;
- broker to executor;
- executor to sandbox;
- system to MCP/API/database;
- authoritative store to derived index.

## 4. Primary threats

### T-001 — Instruction smuggling
External content attempts to override operator/system authority.

Mitigation:
- separate instruction authority from content provenance;
- taint labels;
- context ordering;
- tool policy independent of model instructions.

### T-002 — Capability escalation
Parent or child requests broader tools, paths, network, secrets, or budgets.

Mitigation:
- intersection grants;
- immutable effective manifest;
- approval and audit;
- negative tests.

### T-003 — Sandbox escape
Code reaches host filesystem, container socket, PID namespace, or privileged kernel APIs.

Mitigation:
- rootless non-privileged containers;
- no socket mounts;
- read-only root;
- restricted capabilities/seccomp;
- stronger backend for higher risk;
- patching and image scanning.

### T-004 — Secret exfiltration
Secrets appear in prompt, output, log, event, artifact, or external request.

Mitigation:
- references and short leases;
- scoped injection;
- output redaction;
- network deny;
- secret canaries/tests.

### T-005 — Execution replay
An old signed envelope is executed again.

Mitigation:
- nonce;
- expiry;
- single-use job ID;
- executor replay store;
- idempotency classification.

### T-006 — Path and symlink escape
Tool escapes workspace mount.

Mitigation:
- canonical path resolution;
- openat-style safe operations;
- mount boundary;
- symlink rejection/validation;
- tests.

### T-007 — Event tampering
History is modified or omitted.

Mitigation:
- append-only privileges;
- transactional outbox;
- hash chain;
- sequence constraints;
- backup/audit.

### T-008 — Memory poisoning
Untrusted false claims are promoted as durable memory.

Mitigation:
- source/evidence;
- candidate validation;
- conflict/versioning;
- trust and confidence;
- operator review for sensitive memory.

### T-009 — Approval confusion
UI obscures requested scope or reuses approval too broadly.

Mitigation:
- explicit actor/action/resource/scope/duration;
- approve-once default;
- immutable decision;
- no ambiguous keyboard shortcut.

### T-010 — Denial of service
Agents exhaust tokens, cost, workers, disk, or event volume.

Mitigation:
- budgets;
- quotas;
- leases;
- resource limits;
- backpressure;
- cancellation;
- storage alerts.

## 5. Security review triggers

Mandatory review when changing:

- ID or event contracts;
- agent capability model;
- policy/approval;
- secrets;
- tool manifests;
- executor/sandbox;
- network/filesystem;
- context trust;
- memory writes;
- external provider/API adapters;
- installation privileges.
