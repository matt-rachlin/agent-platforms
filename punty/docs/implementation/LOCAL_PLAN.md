# Local Completion Plan

**Author:** integration owner (Claude Code)
**Date:** 2026-08-09
**Base commit:** `442d9c1` (`Add bootstrap package manifest and checksums`)
**Probe:** `local/system-info/latest.md` / `latest.json` (generated 2026-08-09T18:59:37Z)

---

## 1. Detected target system

No secrets, credentials, or environment variable values appear below or in the probe report.

| Facet | Detected value |
|---|---|
| OS | Fedora Linux 44, kernel 7.1.6-201.fc44.x86_64 |
| CPU / RAM | 24 logical CPUs, 62.6 GiB RAM |
| Free space (repo fs) | ~806 GiB |
| Session | Wayland, Hyprland, session type `wayland`, local (not remote) |
| Display | single monitor `DP-2`, **2560×1440 @ 165 Hz, scale 1** |
| SELinux | `Enforcing` |
| cgroups | v2 |
| Rootless IDs | uid/gid 1000; `subuid`/`subgid` = 524288:65536 |
| Container runtime | Podman present; Docker absent; NVIDIA Container Toolkit CLI 1.19.1 |
| GPU | 1× NVIDIA GeForce RTX 3080 Ti, 12288 MiB VRAM, driver 610.43.03 |
| Local inference | Ollama 0.32.6 live on 11434; local models include `qwen3:8b`, `dolphin3:latest`; cloud-routed aliases also present |
| Toolchain | git 2.55.0, uv 0.11.32, node v22.23.1, npm 10.9.8, system python 3.14.6 |
| user systemd | running but `degraded` (pre-existing unrelated lab units failed; not caused by this project) |
| Ports | 8000, 5432, 4222, 8222, 8001 free; **5173 already in use** by an unrelated dev server; 11434 held by Ollama |
| Local images already pulled | `postgres`, `pgvector/pgvector:pg18`, `nats:2.12-alpine`, `valkey`, `alpine`, `playwright` |

### Facts established by direct execution, not by reading docs

1. **The bootstrap gate passes on this host.** `scripts/prepare-claude-workspace.sh` completed: 14 JSON schemas + 5 examples + 105 event kinds validated, 15/15 backend tests pass, smoke run reached `status: completed` with 57 events.
2. **Python 3.14.6 is the system interpreter but the project is not installed against it.** A dedicated `.venv` on **CPython 3.13.14** (uv-managed) was created; `pip install -e '.[dev]'` resolves cleanly there. 3.13 was chosen over 3.14 because the deferred `production` extra (asyncpg, lancedb) has materially better 3.13 wheel coverage.
3. **The `agents` extra resolves today** to langchain-core 1.5.3 / langgraph 1.2.10 / langgraph-checkpoint 4.2.0 / langchain-openai 1.4.2 / langchain-anthropic 1.5.4. One conflict exists: `uvicorn[standard]` wants `websockets==17`, `langgraph-sdk` pins `websockets==15`. This must be resolved deliberately, not by install order.
4. **Rootless Podman already satisfies the core sandbox posture on this host.** A direct probe run (`--network=none --read-only --user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges`) started, reported `uid=10001 gid=10001`, and showed `CapInh/CapPrm/CapEff/CapBnd/CapAmb` all zero. This is *evidence the flags take effect*, not yet evidence the backend is safe.
5. **The React workbench does not currently build.** `npm install` succeeds (58 packages, pinned versions all resolvable) and `vitest` passes 3/3, but `npm run build` fails with two real TypeScript errors (see §2).
6. **PostgreSQL and NATS are not running and `psql` is not on PATH**, but both container images are already local, so bring-up is offline-capable.

---

## 2. Corrections to stale status before any new work

`BUILD_STATUS.md` and `TASKS.md` overstate three things. These are corrected in this pass *before* planning on top of them.

| Claim | Reality on this host | Action |
|---|---|---|
| BUILD_STATUS: "React workbench source — **Substantial**, unbuilt here… target npm install/build required" | The source is functionally complete (all five panes, typed API client, real `EventSource` SSE subscription, react-query cache updates) but **it does not compile**. `tsc -b` fails on (a) `src/lib/api.ts:3` `import.meta.env` — missing `vite/client` types; (b) `tsconfig.node.json` — `allowImportingTsExtensions` set without `noEmit`/`emitDeclarationOnly`. | Reword to "complete but non-compiling"; fix both errors in L1. |
| TASKS L1: "Run static and React workbenches at the actual **2048×1152** display size" and acceptance checklist item of the same | The actual display is **2560×1440, scale 1**. 2048×1152 is not this machine. | Correct both documents to 2560×1440 and treat that as the visual acceptance viewport. |
| BUILD_STATUS: "LangGraph adapter — Implemented, optional" | `runtime/langgraph_adapter.py` exists and is coherent, but `grep` shows **zero call sites** anywhere in `src/`, `tests/`, or `scripts/`. It is dead code today, not an optional path. The LangChain *provider* by contrast **is** wired (`api/app.py:74`). | Reword to "implemented, not yet wired to any caller"; wiring is L3. |

Two further accuracy notes, not corrections: `apps/web/index.html`-adjacent `styles.css` opens with a Google Fonts `@import`, so the React workbench currently makes an **external network request on load** — undesirable for a local-first control plane. This is *not* fixed in this pass: dropping the webfonts would silently change the approved typography in `docs/reference/frontend_mockup_v04.html`, and self-hosting adds redistributed binary assets. Both are design decisions that need an ADR, so this is recorded as a known gap instead. And the `punty doctor` `summary.required_ok` is `true` while the Podman executor is correctly still disabled.

---

## 3. Assumptions

1. The operator wants a locally validated system, not a public deployment; single-operator placeholder auth stays.
2. Postgres/NATS/LanceDB run as **rootless sibling containers** under user systemd, not host services — the host's own PostgreSQL 18 (db `m`) belongs to an unrelated personal system and must not be reused as the harness store.
3. `PUNTY_MODE=demo` with SQLite + fake provider remains the default and must keep passing offline after every change.
4. Real provider credentials are supplied by the operator through `cs` (never files, prompts, logs, or browser state). Until then, "one real remote route" is exercised against an OpenAI-*compatible* local endpoint and marked as such.
5. Port 5173 stays occupied; the React dev server binds an alternate port for this pass.

---

## 4. Risks

| # | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| R1 | `websockets` 17 vs 15 conflict silently downgrades the API server's WS stack when the `agents` extra is installed | High | Medium | Pin explicitly in the lockfile; add a test asserting the installed `websockets` major; do not let install order decide |
| R2 | Declaring the Podman backend `production_safe` on the strength of the happy-path probe in §1 fact 4 | Medium | **Critical** | The flag stays `False` until the full adversarial suite in L4 passes; escape/traversal/cancellation tests are the gate, not the flag |
| R3 | SELinux `:Z` relabeling on a workspace mount under `~/workspaces` relabels operator files | Medium | High | Sandbox workspaces are allocated under `.local/workspaces/` only; assert the mount source is inside the artifact root before any `:Z` |
| R4 | LanceDB or asyncpg lacks a 3.13 wheel and forces a source build | Low | Medium | Resolve the `production` extra as a dry run before committing to it; fall back to 3.12 if needed |
| R5 | Rewriting domain contracts while swapping SQLite→Postgres | Medium | High | Adapter substitution only; `store/` interface frozen (§6) before parallel work starts |
| R6 | GPU contention — 12 GiB VRAM shared with the operator's other local workloads | Medium | Medium | GPU lease is mandatory before any local-model route is enabled; single-lease default |
| R7 | Scope: L1–L5 is far more than one pass | **High** | Medium | Execute strictly in the priority order of §7; report unfinished milestones explicitly rather than thinning them |

---

## 5. Dependency graph

```
L1 baseline (lockfiles, TS build fix, images, viewport)
  ├──► L4 sandbox hardening (needs worker image from L1)
  ├──► L3 agent runtime (needs pinned agents extra from L1)
  │       └──► needs L2 Postgres for the durable checkpointer
  ├──► L2 durable adapters (independent of L3/L4 at the storage layer)
  └──► L5 inference + UI (needs L1 build; GPU lease independent)
                └──► PTY streaming needs L4 sandbox process
Promotion (exact combined commit + full gate + completion report)
```

Critical path: **L1 → L2 (Postgres) → L3 (checkpointer) → promotion.** L4 and the model/GPU half of L5 are parallelizable off L1.

---

## 6. Contracts frozen before parallel work

Frozen at commit `442d9c1`; changing any of these requires an ADR first, per `CLAUDE.md`:

- `schemas/*.json` and `schemas/event-vocabulary.json` (105 event kinds — closed set)
- `src/punty/ids.py` — typed monotonic ID meanings and prefixes
- `src/punty/events/models.py` — canonical envelope and hash-chain fields
- `src/punty/execution/models.py` — `ExecutionEnvelope` / `ExecutionResult` / `ExecutionState`
- `src/punty/execution/backends/base.py` — `ExecutionBackend` ABC
- `src/punty/models/base.py` — `ModelProvider` interface
- ~~`src/punty/store/__init__.py` — store interface~~ **CORRECTED 2026-08-09:** this file is
  0 bytes. There was no store interface to freeze; the de-facto contract was `LocalStore`'s public surface.
  The real ABC now lives in `src/punty/store/base.py` (`SqlStore`), introduced on `l2-postgres`.
  That module is the frozen artifact going forward.
- `docs/reference/frontend_mockup_v04.html` — approved visual reference

## 7. Worktree assignments and execution order

Each specialist works in an isolated worktree under `.claude/worktrees/`, branches from `442d9c1`, and must land tests plus evidence. Integration (this session) owns all conflict resolution and runs `make check` on the exact combined commit.

| Order | Worktree / branch | Specialist | Scope | Acceptance test |
|---|---|---|---|---|
| 1 | `l1-baseline` | local-platform-engineer | `uv.lock` + `package-lock.json`, fix the two TS errors, self-host or drop webfonts, build API + worker images rootlessly, correct the two stale docs | `npm run build` exits 0; `podman images` shows both images; `make test-backend` still 15/15 |
| 2a | `l4-sandbox` | sandbox-hardening-engineer + security-reviewer | adversarial Podman suite: UID map, SELinux label, cap set, read-only rootfs, PID/mem/CPU/time limits, egress deny, path/symlink escape, cancellation kills the tree, cleanup, artifact capture before teardown | new `tests/test_podman_sandbox.py` passes on-host; `production_safe` flips only with the suite green |
| 2b | `l2-postgres` | postgres-events-engineer | Postgres repo + Alembic migrations behind the frozen store interface, transactional outbox, read projector | migrations apply to empty **and** upgraded DB; state transition + outbox row proven atomic under an injected failure |
| 2c | `l5-models` | model-gateway-engineer + gpu-inference-engineer | one OpenAI-compatible remote route, one Ollama local route, fallback recording every attempt, GPU lease preventing overcommit | live call through each route with redacted telemetry; second concurrent lease request is refused, not queued into OOM |
| 3 | `l3-runtime` | agent-runtime-engineer | wire `LangGraphRuntimeAdapter` to a real caller, Postgres checkpointer, interrupt + **restart** recovery, durable mailboxes | approval interrupt survives a full process restart and resumes to `completed` |
| 4 | `l2-nats` | postgres-events-engineer | JetStream subjects with dedupe/redelivery/DLQ | redelivery does not duplicate a state transition; DLQ inspectable |
| 5 | `l5-ui` | frontend-engineer | workbench parity vs `frontend_mockup_v04.html` at 2560×1440, virtualized event stream, keyboard nav, PTY WebSocket against an L4 sandbox process | visual check at 2560×1440 with no clipping; PTY streams from a sandboxed process |
| 6 | `l2-lance` | context-memory-engineer | LanceDB derived index, rebuildable from Postgres | index dropped and rebuilt with identical retrieval results |
| 7 | — | qa-integration-engineer | Quadlet/user-systemd startup, health checks, backup/restore, clean shutdown | unit starts on login, restart preserves checkpoints |

## 8. Acceptance tests for this pass

Beyond `local/LOCAL_ACCEPTANCE_CHECKLIST.md` (which remains the full bar), this pass is accepted only if all of:

1. `make test-backend` — 15/15 or more, still passing offline with no external services.
2. `make contracts` — schemas, examples, and the 105-kind vocabulary validate.
3. `make smoke` — end-to-end demo run reaches `completed` with a verifiable hash chain.
4. `npm run build` in `apps/web` exits 0 and produces `dist/`.
5. Every claim in the updated `BUILD_STATUS.md` is traceable to a command in `docs/implementation/LOCAL_COMPLETION_REPORT.md`.
6. No component is labelled production-safe without adversarial evidence recorded in the report.
7. The demo path (SQLite + fake provider + local dev executor + static workbench) is unchanged and still default.

## 9. Explicit non-goals for this pass

- No gVisor/Firecracker evaluation (BUILD_STATUS item 2) — no measured requirement yet justifies it.
- No remote worker enrollment or signed job transport (L4 tail item).
- No multi-operator authentication.
- No Redis/Valkey introduction — `CLAUDE_LOCAL_FINISH_PROMPT.md` forbids it without a measured need.
