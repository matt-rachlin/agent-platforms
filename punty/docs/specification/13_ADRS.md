# 13 — Architecture Decision Records

These ADRs are accepted unless explicitly amended.

## ADR-001 — Event-sourced operator truth

**Decision:** All operator-visible run history is rendered from canonical events and projections.

**Reason:** Prevents divergence between chat history, tool state, task state, and audit history.

**Consequence:** Event vocabulary and projection tests are foundational.

## ADR-002 — Declarative agents

**Decision:** Agents are versioned declarative definitions compiled into runtime instances.

**Reason:** Enables premade, user, imported, and safe ad hoc agents through one model.

**Consequence:** Arbitrary model-generated Python agent code is out of scope for v1.

## ADR-003 — Capability attenuation

**Decision:** Delegation computes an intersection of policy/grants.

**Reason:** Parent agents must not create privilege.

**Consequence:** Agent Factory and Tool Broker share a common capability model.

## ADR-004 — LangChain/LangGraph are behind harness contracts

**Decision:** Framework objects do not become public domain contracts.

**Reason:** Protects architecture from framework churn and preserves system authority.

## ADR-005 — PostgreSQL is authoritative

**Decision:** PostgreSQL owns durable control data, events, checkpoints, and projections.

**Reason:** Transactions, integrity, local operability, and unified backup.

**Consequence:** NATS and LanceDB are rebuildable/secondary.

## ADR-006 — NATS JetStream for delivery

**Decision:** Use NATS JetStream for work dispatch, agent mailboxes, notifications, and stream fan-out.

**Reason:** Durable consumers, request/reply, simple local deployment, and clear separation from database truth.

## ADR-007 — SSE for canonical event stream; WebSocket for PTY

**Decision:** UI run events use SSE; terminal uses WebSocket.

**Reason:** SSE gives simple ordered reconnect semantics; PTY needs full duplex.

## ADR-008 — Separate execution-manager authority

**Decision:** A dedicated executor launches rootless Podman sandboxes.

**Reason:** Core and runtime processes must not expose container authority to agents.

## ADR-009 — Rootless Podman baseline

**Decision:** V1 sandbox baseline is rootless Podman with network deny by default.

**Reason:** Fedora fit, manageable isolation, and operational simplicity.

**Consequence:** Stronger backends remain pluggable.

## ADR-010 — Context manifests

**Decision:** Every inference call stores a source-linked context manifest.

**Reason:** Debugging, trust, reproducibility, and operator inspection.

## ADR-011 — Explicit memory writes

**Decision:** Durable memory uses candidate/validation/promotion flow.

**Reason:** Avoids contamination and uncontrolled retention.

## ADR-012 — Local content-addressed artifacts

**Decision:** V1 stores artifact bytes locally by hash behind an object-store interface.

**Reason:** Local-first operation without requiring S3.

## ADR-013 — Frontend design baseline

**Decision:** Urbanist/Rubik/DM Mono and Red Pencil palette are the approved v1 visual system.

**Reason:** User-selected baseline.

## ADR-014 — Single-operator v1

**Decision:** Build local single-user operation first while preserving workspace/actor/scoping fields.

**Reason:** Avoid premature multi-tenancy while preventing a dead end.

## ADR-015 — Hybrid dynamic team implementation

**Decision:** Use stable orchestration graphs, tool-wrapped subagents, and compiled subgraphs depending on persistence/inspection needs.

**Reason:** Avoid recompiling every delegation while supporting durable complex teams.

## ADR-016 — Event vocabulary v3: `run.updated` and the `schedule.*` group

**Decision:** Extend the closed event vocabulary (`schemas/event-vocabulary.json`,
`schema_version` 2 → 3) with `run.updated` and a new `schedule` group:
`schedule.created`, `schedule.updated`, `schedule.enabled`, `schedule.disabled`,
`schedule.archived`, `schedule.run_requested`.

**Reason:** Both surfaces mutated authority with no canonical record.
`PATCH /runs/{id}` repointed a run's model profile and exact `provider:model`
selection — which model an agent is permitted to use — and bumped the row version
while appending nothing. Schedule create/update/pause/resume/archive/run-now decide
when unattended work runs, under which agent definition, and on which model route,
and emitted nothing at all; there was no answer to "who paused this schedule". That
contradicts the invariant that every state mutation emits a correlated event.

**Alternatives rejected:** Reusing `workspace.updated` for schedules would make the
schedule ID a payload detail rather than the aggregate, and reusing `run.created`
for a repointing would falsify the run's own history.

**Consequence:** The change is additive — no kind was renamed, removed, or given a
new meaning — so existing consumers keep working, but `vocabulary_schema_version`
now reports 3 and any consumer that pins 2 must be updated. Schedule events are
workspace-scoped with `run_id` unset; they appear on the workspace event stream,
not on a run stream.

## ADR-017 — Agent definition `(name, version)` is immutable

**Decision:** Re-registering an existing `(name, version)` pair with different
content is refused with `409 Conflict`. Content changes publish a new version, which
receives its own definition ID. Lifecycle status transitions (`draft`/`active`/
`deprecated`/`retired`) are not content changes and need no version bump. Definitions
whose stored and incoming `source` are both `builtin` are exempt, because they ship
with the code and a release that edits one is a deployment rather than an authority
change made through the API; `source: "builtin"` is rejected on the API create and
update routes so that exemption cannot be claimed by a client.

**Reason:** `agent.instance_created` records `definition_version` as lineage. While
`(name, version)` could be redefined, a `POST /api/v1/agent-definitions` that
escalated `maximum_side_effect` from `workspace_write` to `destructive` returned 201
and updated the existing row in place — same ID, same version, escalated authority —
so the lineage pointer no longer identified what any recorded instance ran with.

**Consequence:** `PUT /api/v1/agent-definitions/{id}` with an edited body and an
unchanged version now returns 409; supplying a new version publishes a new
definition with a new ID.

## ADR-018 — Interactive managed shells are the sandbox boundary, not a second one

**Decision:** An operator PTY session runs `/bin/bash -i` or `/bin/sh -i` inside a
rootless Podman container planned by `PodmanExecutor.plan_container` from a real
`ExecutionEnvelope`. `plan_container` is the single place any container argv is built;
the interactive plan differs from the one-shot plan by exactly `-i -t` and a `TERM`
value, and nothing else. The host `process.*` tool family — which executes on the API
host through the development executor — is not involved and stays disabled. Sessions
are bounded by a maximum concurrent count (global and per workspace), an idle timeout,
a wall-clock ceiling, output byte and rate ceilings, input byte ceilings, and a
workspace-growth watchdog, and are torn down by killing the container by name before
its `podman run` client.

**Reason:** A PTY is interactive I/O across an execution boundary. Given a second code
path for building the container it would drift, and the posture asserted by
`tests/test_podman_sandbox.py` would stop covering the surface an operator actually
types into. Building on `process.*` would have put an interactive shell on the control
plane, which is documented as not an isolation boundary.

**Alternatives rejected:** Reusing `process.*` with a sandbox flag (the control plane
would still be the execution host). A detached container plus `podman attach` (a second
lifecycle with its own orphan modes, and no `podman resize` CLI verb to drive from).

**Consequence:** The vocabulary is unchanged. Interactive sessions reuse the existing
`tool_execution` kinds: `execution.queued` on admission, `sandbox.created` and
`execution.started` at spawn, `execution.progress` for aggregated structural I/O
counters, `execution.completed`/`failed` on exit, `execution.cancelled` on operator
close, client disconnect or shutdown, `execution.expired` on either timeout, and
`sandbox.destroyed` with the verified removal result. `schema_version` stays 3.
No terminal byte is journalled, persisted or logged: the envelope carries
`audit_output_policy: "structural_only"` and events carry counts, reasons and exit
codes only. Because a session is operator-scoped rather than agent/run-scoped it
writes no `execution_jobs` row, following `ExecutionManager.execute_workspace_service`
rather than minting a fake agent identity; the canonical journal is the audit trail
and no migration is required.

## ADR-019 — The PTY WebSocket authenticates in its handler

**Decision:** The single WebSocket route is mounted on its own router without the
application's `Depends(require_operator)` list, and authenticates explicitly against
the same `OperatorAuth` object before accepting the handshake. Bearer credentials are
accepted as-is. A cookie-authenticated socket must additionally present an allowed
`Origin` *and* the session CSRF token, offered as the
`harness.csrf.<token>` WebSocket subprotocol. Refusal happens before `accept`, so the
client observes a failed HTTP upgrade rather than an open socket.

**Reason:** `require_operator` declares a `Request` parameter. FastAPI does not inject
a `Request` into a WebSocket scope, so mounting the route under that dependency raises
`TypeError` instead of authenticating — a failure that is fail-closed by accident
rather than by design. Browsers cannot set an `Authorization` header on a WebSocket
handshake, so the cookie path needs a proof of intent; the subprotocol list is the only
client-controlled handshake header a browser exposes.

**Consequence:** The exemption is bounded by tests: `tests/test_pty_api.py` asserts
that the WebSocket router carries WebSocket routes only, that this is the application's
only WebSocket route, and that missing, wrong, foreign-origin and forged-CSRF
credentials are all refused. The socket is stricter than the REST boundary, which
exempts `GET`/`HEAD` from CSRF; a socket has no read-only mode, so it never does.
WebSocket routes do not appear in the generated OpenAPI document, so the message
protocol is specified in the module docstring and these ADRs rather than in the schema.

## ADR-020 — Nested rootless Podman on a GPU pod is a named, weakened profile

**Status:** Proposed. Amends ADR-009 by adding a second profile; it does not supersede
it. `fedora-agent-v1` remains the baseline against which every other profile declares
its withdrawals. The measured evidence this ADR depends on is produced by
`deploy/runpod/probe-nested-podman.sh` and `scripts/attest-sandbox.sh`; until both have
run on the target template this ADR is not accepted.

**Context:** ADR-009 fixes the v1 sandbox baseline as rootless Podman with network deny
by default, chosen for Fedora fit. ADR-008 requires a separate execution-manager
authority, and both `CLAUDE.md` and `deploy/README.md` forbid giving the control plane an
unrestricted container socket. Meta's Muse Glimmer 30B needs a 24–32 GB VRAM envelope
that the audited 12 GB workstation cannot provide, so the operator wants the whole system
— control plane, Ollama and sandboxes — inside a single RunPod GPU pod on an RTX 5090.
That pod is itself a container on a host whose Docker security options are not
operator-settable: no `--security-opt`, no `--cap-add`, no `--device`.

**Decision:** Nested rootless Podman is permitted as a named runtime profile,
`runpod-nested-v1`, declared in `deploy/runtime-profiles/runpod-nested-v1.yaml`, which
derives from `fedora-agent-v1` and lists its `withdrawn_controls` explicitly. Four things
follow and are binding. First, a capability probe (`punty.system.sandbox_probe`) runs at
startup whenever `PUNTY_PODMAN_EXECUTOR_ENABLED` is true and **raises** if any required
control is unverified, following `build_runtime`'s rule that an explicitly requested
runtime never silently degrades to a weaker one; enforcement of cgroup v2 memory, PID and
CPU ceilings is verified by reading `/sys/fs/cgroup` from inside a real container, not by
asking Podman what it configured. Second, `PROFILE_VALIDATED` in
`punty.execution.backends.podman` is **not modified** — it continues to attest the Fedora
deployment it names, and deployment-scoped attestation is a separate additive `health()`
blocker fed by an `attestation.json` that only an in-pod suite run with zero failures may
write, recording every skipped test by node id. Third, `production_safe` is false in this
profile for as long as any control the profile has not explicitly withdrawn is
unattested. Fourth, the worker image is built on the validated Fedora host, pushed to a
registry, and referenced in the pod only by repo digest.

**Reason:** The controls ADR-009's baseline rests on are not uniformly available in a
nested, non-SELinux, non-operator-configurable runtime, and two of them fail *quietly*.
`:Z` is a no-op without SELinux, so `plan_container` emits an option that does nothing and
`test_selinux_relabels_the_workspace_and_confines_the_process` skips itself — the suite
goes green having dropped a control the `PodmanExecutor` docstring names as load-bearing
for the `keep-id` trade-off. Worse, when the outer runtime denies a writable cgroup
subtree, rootless Podman warns on stderr and runs the container with `--memory`, `--cpus`
and `--pids-limit` unapplied; the executor does not read that warning, so every
`ExecutionEnvelope`'s `ResourceLimits` would be advertised and not enforced. A deployment
that cannot tell the difference between "enforced" and "ignored" is precisely the failure
mode the source-level `PROFILE_VALIDATED` constant and `health()`'s named blockers exist
to prevent, and extending them is cheaper and more honest than either flipping a flag or
quietly running with weaker containment.

**Alternatives rejected:** Mounting the pod's container socket into the control plane so
it could launch sibling containers — forbidden by ADR-008, by `CLAUDE.md`'s "never
receives an unrestricted container socket" invariant, and by `tests/test_pty_sessions.py`,
which asserts no socket path ever appears in a container argv. Flipping `PROFILE_VALIDATED`
to true for the pod on the strength of a green in-pod run — the run is green only because
a control silently skipped, which is the failure `scripts/release-gate.sh` already refuses
to tolerate for the hook runner. Running the sandbox on a separate always-on Fedora host
and calling it over the network — architecturally correct and the right long-term answer,
but it reintroduces the second machine the operator is buying their way out of. Rootful
Podman inside the pod — needs `CAP_SYS_ADMIN`, which the platform does not grant, and
would contradict ADR-009's rootless wording even if it did.

**Consequence:** The event vocabulary, schemas and `schema_version` are unchanged; this
ADR adds no kind and alters no ID meaning. `deploy/runtime-profiles/` gains a second
normative file and the concept of a profile deriving from another with declared
withdrawals, so `fedora-agent-v1` is no longer the only shape a deployment may claim.
`health()` gains four blockers (`adversarial_suite_not_attested_for_this_host`,
`attestation_does_not_match_this_deployment`, `adversarial_suite_skipped_controls`,
`resource_limits_unenforced`) and a `profile_id` field; consumers that read only
`production_safe` keep working, and consumers that assumed exactly three possible blockers
must be updated. On this profile `production_safe` is expected to be **false**, and the pod
is documented as a validated-with-named-gaps development and measurement rig rather than a
production deployment. Concurrent sandboxes here are separated by mount namespace, dropped
capabilities and seccomp but **not** by an SELinux category pair, so two sandboxes running
simultaneously under `keep-id` have weaker mutual isolation than on the baseline; that is
the specific security cost being accepted. If the storage probe reports `vfs`, the profile
is unusable without an explicit `PUNTY_PODMAN_ALLOW_VFS` acknowledgement and a
substantially smaller worker image, which would be a third profile with a reduced tool
catalog and its own attestation.
