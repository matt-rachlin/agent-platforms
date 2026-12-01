# 16 — Risk Register

| Risk | Impact | Likelihood | Mitigation | Owner |
|---|---|---:|---|---|
| Framework churn leaks into domain contracts | High | Medium | Adapter boundaries, contract tests, version pinning | Architecture |
| Control plane becomes monolith with execution authority | Critical | Medium | Separate executor boundary and dependency rules | Architecture/Security |
| Dynamic agents escalate capability | Critical | Medium | Agent profiles, intersection grants, approval, tests | Agent/Security |
| Event volume overwhelms UI or DB | High | Medium | batching, indexes, projections, retention, virtualization | Data/Frontend |
| Checkpoint behavior differs across nested agent modes | High | Medium | explicit persistence mode, fixtures, recovery tests | Runtime |
| Tool retries duplicate side effects | Critical | Medium | idempotency declaration, keys, review for non-idempotent | Tool/Security |
| Secrets leak into prompts/logs/events | Critical | Medium | references, leases, redaction, adversarial tests | Security |
| Rootless container boundary is insufficient for high-risk code | High | Medium | risk tiers, pluggable stronger sandbox, deny risky tools | Execution |
| Shared workspace produces conflicting edits | High | High | isolated worktrees, single integrator, diff/merge rules | Workspace |
| Model routing changes behavior unexpectedly | Medium | High | route explanation, frozen manifests, evals, provider constraints | Models |
| Memory contamination | High | Medium | candidates, source links, conflict/versioning, deletion | Context |
| Local service complexity harms installability | Medium | Medium | one installer, Quadlets, doctor, compact defaults | Operations |
| Multi-agent Claude build produces incompatible branches | High | High | contract-first work, worktrees, integration owner, exact gate | Build Orchestrator |
