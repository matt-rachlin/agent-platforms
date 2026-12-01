# Build Status

**Snapshot:** 2026-08-13 adversarially audited and hardened build

**Hardening pass (2026-08-12/13):** an independent 12-agent audit found 80 defects, 64
proven by execution — including that the *previous* pass's own status table asserted a
change (the event-journal offload) that was never committed, backed by a test that could
not fail. Ten agents across two waves remediated it; 107 mutation claims were
independently re-executed and none was false. Read the **Correction** section of
`docs/implementation/PRODUCTION_HARDENING_AUDIT.md` and the 2026-08-12/13 entry in
`docs/implementation/IMPLEMENTATION_LOG.md` before trusting any "Working" row below —
in particular, the state machines, compare-and-set writes, and stream cursors described
there are new, and their race paths are proven only against SQLite.

**Intent:** local-first multi-agent application with an offline profile and production adapters

**Target-host audit:** see `docs/implementation/LOCAL_PLAN.md` §2 for corrections applied after running the bootstrap gate on the operator's Fedora 44 machine.

**Deployment:** the control plane and the Electron workbench are deployed on this host and
running the remediated build (migration head `0015`). See
`docs/implementation/DEPLOYMENT_RUNBOOK.md` for the procedure.

**Verification:** a ten-agent sweep over every interface found that the earlier
"deployed and verified" claim was wrong — the tool loop, cancellation, the durable graph
path, read-model projections, sandboxed hooks, and tool approvals were all broken in ways
the release gate structurally could not observe. Those are fixed and re-verified against
the live service. Read the 2026-08-11 verification entry in
`docs/implementation/IMPLEMENTATION_LOG.md`, in particular the section on why the gate did
not catch them, before trusting any "Working" row below.

## Functional now

| Area | Status | Notes |
|---|---|---|
| API application | Working | FastAPI, CORS scoped to the Electron workbench origin, API-served zero-build browser workbench, typed problem responses |
| Operator security | Working | High-entropy local operator token, HttpOnly SameSite session, per-session CSRF, Bearer automation, lock UI, and safe non-loopback/HTTPS startup constraints |
| Persistence | Working | SQLite offline fallback plus PostgreSQL authority store, migrations, outbox, projectors, and graph checkpoints written into the same authority store (`graph_checkpoints`/`graph_checkpoint_writes`) rather than a side file |
| Workspaces | Working | Create, select, rename, reversible archive/restore, managed roots, binary upload/download, text editing, and safe ZIP export; archived workspaces are read-only |
| Runs/tasks | Working | Run creation/navigation/model updates plus durable task create/edit/assign/status controls shared by UI and agent tools |
| Scheduler | Working | Durable one-time, bounded interval, and timezone-aware daily schedules; pause/resume, run-now, archive, occurrence leases, exact agent-definition pinning, and optional exact-model pinning |
| Canonical events | Working | Closed vocabulary, sequences, hashes, chain verification, SSE |
| Conversational runtime | Working | Durable multi-turn history; direct active-agent addressing; distinct discuss/plan/review/execute policy; exact model propagation |
| Agent Registry/Factory | Working | Structured definition create/edit/clone/retire, active selection, schema validation, lineage, and capability attenuation |
| Team instances/messaging | Working | Root execute turns can create real least-authority child instances; same-round delegations run within the configured parallel limit and return causal results before supervisor synthesis |
| LangGraph runtime | Working, configuration-dependent | Root graph, explicit dynamic fan-out/join, durable checkpoints in the authority store, interrupt/resume, restart recovery, and cancellation. The root graph is entered for a new turn only when a team planner is configured (`PUNTY_TEAM_PLANNER=default_team`); with the default `none`, an execute turn is answered by the root agent and any team is created by its own `agent.spawn` calls, so no checkpoint is written until an interrupted thread is resumed. `/api/v1/system/capabilities` reports this as `durable_graph_path_active` |
| LangChain provider adapter | Implemented, optional | `init_chat_model` adapter registered only when dependency and model config exist |
| Model Gateway | Working | Exact run/agent routes; catalog, discovery, registration, and invocation-readiness health APIs; Ollama local/cloud, OpenRouter, generic OpenAI-compatible, OpenAI, Anthropic, Google Gemini, Amazon Bedrock, and deterministic fake adapters |
| Native reasoning controls | Working, capability-dependent | Per-message native controls validated against exact route metadata; unsupported levels are rejected, opaque continuation state is preserved across tool rounds, and route pinning prevents cross-provider leakage |
| Tool platform | Working | 188 registered tools (93 native, 95 built-in integrations), persistent packages, built-in revocation, encrypted write-only connections, 22 reviewed presets, exact operation scopes, MCP discovery/classification, health/test console, durable approvals/invocations, and live-grant revocation |
| Tool Broker | Working | Registered tool schemas, active-agent grants, mode attenuation, bounded model tool loop, policy preflight, durable approvals, current-authority revalidation, taint, and normalized results |
| Native tool executor | Working, capability-dependent | 76 native tools work in the standard API profile; 10 code/container/media tools require the hardened Podman worker and seven unsafe developer process tools require explicit opt-in. None silently fall back to host execution |
| Local dev executor | Working | Development only; rooted cwd, argv execution, timeout; not production isolation |
| Rootless Podman executor | Working when enabled | Digest-pinned, rootless worker with SELinux/cgroup/adversarial coverage; live readiness depends on the configured image and target host |
| Execution job records | Working | Envelope/result persistence and canonical lifecycle events |
| Workspace manager | Working | Rooted browse/read/write, symlink-aware listings, 100 MiB streamed operator uploads, regular-file download, temporary safe ZIP export, and 2 MB governed agent publication |
| Artifact store | Working | SHA-256 content addressing, automatic fenced-content capture, sandboxed previews, downloads, and interactive widget state/revisions |
| Context engine | Working | Source-linked manifests, instruction authority labels, token budgeting, and authorized content-only inference injection |
| Memory store | Working | Create/review/accept/archive/remove controls and accepted-only inference context; the authority database remains canonical and LanceDB is an optional retrieval index |
| Named knowledge bases | Working baseline | Workspace-scoped create/list, attach/detach, retrieval settings, permissions, memory-write mode, reindex status, SQLite schema, and PostgreSQL migration; ingestion jobs and query-test remain future depth |
| Static workbench | Supported browser surface | Zero-build workbench served by the API for bare installations and browser access |
| Electron workbench | Working, primary UI | Registry-driven composition over shared contracts, widget runtime, and projection store; live transcript, tasks, agents, topology, editors; thin security-bounded host that starts no backend and gives the renderer no filesystem/Git/shell/process/credential API |
| Native Rust desktop | Automated gate green; manual release approval pending | Native Wayland GPUI shell with typed REST/SSE client, event-contract negotiation, retry-safe message transport, authored/assigned tasks, editable schedules, transcript/tasks/agents/topology, approvals, files/Git, bounded resource viewer, runtime output, KB/config pages, XDG persistence, packaging, and deterministic fixtures |
| Verification | Working, with known blind spots | `make release-gate-full` requires and exercises PostgreSQL, a digest-pinned rootless Podman worker, local inference, 946 non-live plus 8 live Python tests, 71 web/contract tests and builds, Ruff, strict mypy, contracts, secret scan, OpenAPI, Rust format/Clippy/180 tests/release build, smoke, and both desktop and Electron workbench packaging |
| Deployment | Deployed and verified on this host | PostgreSQL (migrated to `0012`), NATS JetStream, LanceDB, hash-locked API dependencies, API/worker containers, fail-closed Compose secrets, Quadlet, native-host systemd unit, and rootless Podman integration; `/api/v1/health` reports every adapter live. See `docs/implementation/DEPLOYMENT_RUNBOOK.md` |
| Electron workbench packaging | Working | `deploy/electron/` bundles a self-contained runtime plus built main/preload/renderer, installs a launcher, desktop entry, icon, and AppStream metadata, and is gated by `deploy/electron/validate.sh` in the release gate. The launcher carries no credential |
| Claude orchestration | Ready | Specialist agents, worktree commands, system probe, prioritized local mission |

## Deliberately deferred or environment-dependent

1. Add an audited outbound-egress proxy before enabling Podman network profiles beyond `deny`.
2. Select gVisor/Firecracker or a tiered backend only if measured requirements justify it.
3. Load-test PostgreSQL projections and NATS consumers under a multi-node deployment.
4. Add domain-specific embedding/reranking providers on top of the working LanceDB index.
5. Configure and independently validate credentials for each additional cloud provider an
   operator chooses to use; credentials are never bundled with the application.
6. Tune Ollama/vLLM and GPU leases for each deployment's actual workload and VRAM.
7. Implement PTY WebSocket streaming against a sandboxed process.
8. Add multi-user authentication/authorization if the local single-operator boundary changes.
9. Exercise backup/restore and upgrade rollback for each deployment before relying on it for
   irreplaceable production data.
10. Complete native-desktop manual visual acceptance on the real compositor at 125% and 150%,
    including keyboard/pointer scrolling, IME, accessibility, and hardware rendering.
11. Install and validate a Compose provider on deployment hosts that use the Compose topology;
    the current audited host uses Podman/Quadlet and has no `podman-compose` provider installed.
12. Activate the installed systemd user unit. `deploy/systemd/install.sh` renders and installs
    the unit and its mode-0600 environment file but deliberately never runs `systemctl`, so
    reboot-persistent supervision requires an explicit operator `systemctl --user enable --now`.
    Until then the API runs as an unsupervised host process.
13. Complete Electron workbench manual visual acceptance at 125% and 150% scaling, including
    keyboard/pointer scrolling, IME, and accessibility, as already tracked for the native
    desktop in item 10.

## Known demo-mode shortcuts

- SQLite remains the deterministic offline/test fallback; local production uses PostgreSQL.
- In-process event fan-out serves SSE while the transactional outbox is durably relayed to NATS JetStream.
- The fake model provider is available only for deterministic offline/tests when enabled.
- The local subprocess executor is development-only.
- The API serves the zero-build browser workbench. The React single-page app was removed; the Electron workbench is the operator UI.
- Provider-native reasoning controls appear only when an exact model route advertises them;
  automatic routing keeps the provider default and never fabricates an effort level.
- Brokered delegated children are limited to no network access and at most workspace writes.
  An unexpected approval-required child call fails explicitly and must be retried from a new
  operator turn; the current child execution slice is not resumable across that boundary.
- Browser sessions are intentionally in-memory: restarting the API logs the operator out without
  rotating the underlying mode-0600/operator-environment token.
- Governed external writes use durable approval and execution leases. A write that may have
  started before a crash is quarantined as indeterminate and is not automatically replayed;
  strict exactly-once effects are not claimed across third-party systems.

Claude Code must preserve the boundaries and replace adapters rather than rewrite domain contracts.
