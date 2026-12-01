# Punty Task Board

## Completed in bootstrap

- [x] Python package, FastAPI application, local config, CLI and doctor.
- [x] Typed monotonic IDs and closed event vocabulary.
- [x] SQLite development store and hash-chained canonical event journal.
- [x] SSE event stream, snapshots, idempotent run creation, problem responses.
- [x] Declarative Agent Registry and Agent Factory with capability attenuation.
- [x] Functional dynamic-team demo with model, tool, approval, interrupt and resume events.
- [x] Model Gateway with fake, Ollama, and OpenAI-compatible providers.
- [x] Tool Registry, policy preflight, execution envelope, local development executor.
- [x] Rooted workspace manager, artifact store, context manifest, memory baseline.
- [x] Functional zero-build workbench and Electron workbench source.
- [x] Backend unit/integration tests.
- [x] Rootless Podman backend implementation, disabled pending target validation.
- [x] Container, Compose, Quadlet, worker image and runtime-profile templates.
- [x] Claude Code specialist agents, system probe and local completion instructions.

> The L1–L5 checkboxes below have not been reconciled against the implemented tree and
> understate it; several are complete and a few (PTY WebSocket streaming, egress proxy,
> backup/restore) remain deliberately deferred. `BUILD_STATUS.md` is the authoritative
> per-area status. Reconcile these boxes item by item before relying on them.

## Milestone L1 — target-system baseline

- [ ] Run and review `local/system-info/latest.md`.
- [ ] Create lockfiles using compatible Python and Node versions.
- [ ] Build API and worker images rootlessly.
- [ ] Validate SELinux labels, subuid/subgid, cgroup v2, user systemd and storage paths.
- [ ] Run the static and Electron workbenches at the actual 2560×1440 display size (probe-confirmed; the earlier 2048×1152 figure was wrong).

## Milestone L2 — durable production adapters

- [ ] PostgreSQL repository and Alembic migrations.
- [ ] Transactional event outbox and read-model projector.
- [ ] NATS JetStream task, message and control subjects with dedupe/redelivery/DLQ tests.
- [ ] LanceDB knowledge and memory index with source-linked rebuild.
- [ ] Backup/restore and deletion propagation.

## Milestone L3 — production agent runtime

- [ ] Install/pin current LangChain and LangGraph.
- [ ] Implement root graph and compiled team/subgraph patterns.
- [ ] PostgreSQL checkpointer; interrupt and restart recovery.
- [ ] Durable agent mailboxes distinct from graph-local state.
- [ ] Agent definition promotion/evaluation flow.

## Milestone L4 — hardened execution

- [ ] Validate Podman backend adversarially and set `production_safe` only with evidence.
- [ ] Enforce approved egress through a proxy/network policy service.
- [ ] Implement secret leases, PTY streaming, file-diff/artifact collection, cancellation and cleanup.
- [ ] Add remote worker enrollment and signed job/result transport if required.

## Milestone L5 — inference and UI

- [ ] Configure one real cloud/OpenAI-compatible route and one local route.
- [ ] Implement GPU/resource leases and local model lifecycle.
- [ ] Finish Electron workbench, keyboard navigation, virtualized event stream, PTY WebSocket and visual tests.
- [ ] Add model route, context manifest, tool request and provenance inspectors.

## Milestone L6 — local deployment

- [x] Rootless PostgreSQL and NATS JetStream services running and reachable.
- [x] Authority store migrated to head (`0012`).
- [x] Hardened worker image rebuilt and pinned to an immutable repo digest.
- [x] `make release-gate-full` passing on the target host.
- [x] Control plane deployed and reporting every adapter live at `/api/v1/health`.
- [x] Operator authentication verified against the live service.
- [x] A real turn verified end to end over HTTP against the live local model.
- [x] Electron workbench packaged, installed, and verified against the live control plane.
- [x] Native-host systemd user unit and mode-0600 environment file rendered and installed.
- [ ] Activate the systemd user unit (`systemctl --user enable --now punty-api.service`);
      operator action, see `BUILD_STATUS.md` deferred item 12.
- [ ] Electron workbench manual visual acceptance at 125% and 150% scaling.
