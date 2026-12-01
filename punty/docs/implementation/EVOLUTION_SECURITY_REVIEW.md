# Electron Evolution security review

Date: 2026-08-11

Disposition: **GO — no known P0 or P1 findings**

Release binding: implementation commit
`b9646fa83d834480f1044a6a8b0ba94c6ce9170a`. The complete portable release gate passed
on that exact source tree. Any production-source change after this review invalidates the
disposition until its delta is re-audited.

## Decision

The live integration candidate satisfies the release-critical security and authority
contracts for first-class Skills, Harness Hooks, Git-native private workspaces with linked
agent worktrees, and the hierarchical Electron widget runtime. The complete portable
combined release gate passed on the unchanged candidate. No configured service was
duplicated for verification.

There are no open P0 or P1 findings. The configured-unavailable contracts and P2 hardening
items below are explicit limitations; none is represented as implemented or healthy when
its authoritative owner or deployment adapter is absent.

## Audited scope

The review used the live repository as authority and checked the continuation prompt,
subsystem specifications, acceptance tests, security addendum, implementation contracts,
current source, migrations, generated OpenAPI, event vocabulary, schemas, and focused and
combined test evidence. The exact source audit covered:

- Skill definition compilation, registry identity and versioning, owner-aware resolution,
  invocation and workflow execution, testing, approval resumption and restart recovery,
  capability non-expansion, and trust-before-content behavior.
- Hook definition compilation, ordering and dependencies, metadata-first trust gates,
  first-class command envelopes, approval/outbox resumption, cancellation and timeouts,
  sandbox execution, recursion control, and the actual producer authority matrix.
- Tool schema and manifest validation, grants and execution envelopes, immediate and
  delayed execution, exact run/agent/worktree lineage, durable terminal continuation, and
  API/event redaction.
- Workspace execution authority and all Git repository, worktree, remote, integration,
  verification, promotion, cleanup, repair, and recovery paths, including optimistic CAS,
  lock races, exact-commit evidence, and private-by-default posture.
- Fresh and upgraded SQLite/PostgreSQL schemas through migration `0012`, including
  owner-aware Skill identity, preserved foreign keys and database objects, idempotent
  upgrade, and guarded downgrade.
- Python artifact/widget validation and the TypeScript layout, widget registry, state,
  settings, migration, browser adapter, Electron adapter, and workbench failure boundaries.
- Electron credential loading, authenticated data-plane policy, transport bounds,
  BrowserWindow/preload/IPC boundaries, CSP, navigation and permission policy, artifact
  isolation, and canonical model mutation routes.
- Approval informed consent, durable dispatch, workspace trust, sandbox containment,
  event/API secrecy, exact command and widget authority, schema resource safety, and
  recovery behavior across all of the preceding subsystems.

## Confirmed controls

### Trust and execution authority

- Project Hook and Skill manifest, schema, version, invocation, and test content is not
  read or parsed before the owning workspace is both active and trusted. Metadata-only
  lookups are used to establish that authority first.
- Tool and Skill authorization, approval resumption, immediate pre-backend execution, and
  durable continuation revalidate the live run and agent plus the exact linked repository
  and worktree identity, state, version, lease, path, and writable authority. Terminal or
  revoked lineage fails structurally without content dispatch.
- A Skill cannot expand its invoking agent's grants. Executable helpers remain governed
  Tools; project and external Hooks execute through the isolated broker/worker boundary,
  not inside the control-plane process.
- Authority is rechecked through the final controlled dispatch boundary. The documented
  inability to revoke a side effect already running outside that boundary is recorded as
  P2 operational debt below.

### Schemas, inputs, and resource safety

- Hook, Skill, widget, and Tool schema handling shares bounded, local-only graph
  validation. It enforces encoded-byte, depth, node, and expansion limits; rejects cycles
  and exponential fanout; and rejects external, dynamic, and recursive references,
  schema identifiers, regex patterns, and `patternProperties`.
- Persisted or previously compiled schemas and runtime values are revalidated at use.
  Local `$defs` remain supported through an empty registry, so valid local composition
  does not grant retrieval authority.
- Widget state and settings are bounded and validated on load, after migration, and on
  replacement or patch. Validated settings are frozen before widget execution.

### Approvals, durable commands, and redaction

- Approval evidence is bounded and structural. It pins the request fingerprint, manifest
  identity, exact Hook invocation, and ordered validation-chain identity and records the
  title, summary, actor, authority identifiers, single-execution scope, and request hash
  needed for informed consent without copying raw command content.
- Pending, suspended, resuming, accepted, and terminal command states use durable CAS.
  Approval resolution rechecks current trust and lineage, resumes one exact continuation,
  and terminalizes denial, expiry, drift, or revocation without dispatch. Durable outbox
  recovery cannot repeat a continuation that crossed an indeterminate side-effect
  boundary.
- Immediate and resumed Tool outcomes expose structural execution identity and hashes,
  while exact arguments, secret-reference names, host paths and mounts, and effective
  grant internals remain absent from API and canonical event projections.
- Hook post-append observers receive bounded identity and sequence metadata, not canonical
  payload or arbitrary metadata. Event and approval projections were checked for secret
  values and host execution details.

### Git-native workspace safety

- All mutating Git lifecycle requests require a non-null expected version or revision.
  Under the repository lock, services reload and recheck workspace trust, repository and
  worktree identity and version, actor ownership, marker and administrative directory,
  raw and canonical paths, physical lock state, ref and `HEAD`, lifecycle state, and
  cleanliness at the relevant side-effect boundaries.
- The main worktree is reserved for the operator/integrator. Writable agents receive
  distinct linked worktrees and branches; reviewer mounts are read-only. Symlink and path
  escapes, ref reuse, stale locks, dirty state, and unmerged or unpromoted cleanup are
  rejected or preserved for reconciliation.
- Remotes are absent by default. Hosted creation is explicit, confirmed, and
  private-by-default. Credentials remain in the host broker boundary and are not put into
  agent sandboxes or command/event evidence.
- Integration, verification, and promotion bind the exact marker, branch/ref, `HEAD`,
  combined commit, clean checkout, verification evidence, and durable `PROMOTED`
  eligibility. Release/abort/configuration races are rechecked before Git, provider,
  broker, or verifier side effects.

### Widget and Electron boundaries

- The shell renders a versioned layout tree and resolves registered widget IDs. Widgets
  consume typed projections and commands and are prevented by package-boundary checks
  from importing raw HTTP, SSE, filesystem, Git, IPC, or Electron authority.
- Corrupt persisted presentation state recovers through a valid fallback or an empty v1
  document. State migration is revalidated and persisted. A widget mount or render failure
  is contained by a per-widget diagnostic boundary rather than blanking the shell.
- Bearer credentials are loaded and retained in the Electron main process. Token-file
  loading requires a regular, no-follow, current-owner file with mode `0400` or `0600` and
  rechecks inode identity after opening.
- Main injects authorization only for the exact trusted `WebContents`, configured origin,
  method, and canonical route allowlist, and strips any renderer-provided Authorization
  header. Raw paths containing encoded forms, backslashes, controls, dot segments, or
  noncanonical model components fail closed.
- Authentication requests have a three-second deadline and 64 KiB response limit. Browser
  REST requests have a bounded configurable deadline and streamed response limit, and
  caller cancellation composes into fixed, redacted transport errors.
- The renderer is sandboxed and context-isolated with Node integration and webviews
  disabled. The preload bridge is narrow and sender-bound; there is no generic IPC,
  process, shell, filesystem, credential, or Git channel. CSP, navigation, new windows,
  downloads, permissions, and untrusted artifact presentation are restricted centrally.

## Verification evidence

The evidence considered for this disposition includes:

- the complete portable combined release gate, passed against the unchanged candidate;
- 724 effective host tests plus Python lint, strict typing, contract, secret, generated
  OpenAPI, migration-head, and diff checks;
- 97 combined Git lifecycle and authority tests, including deterministic release/abort,
  integration, verification, configuration, hosted-remote, commit, and lock races;
- 108 Tool/Skill authority tests and adversarial shared-schema tests covering persisted
  schema revalidation, graph cycles, fanout, trust loss, terminal lineage, continuation,
  sandbox, and redaction behavior;
- fresh, upgrade, restart, and downgrade migration tests for SQLite and PostgreSQL;
- root frontend `check`, `test`, and `build`, focused browser transport, Electron auth,
  widget runtime, and workbench suites, and adapter/package-boundary contract checks;
- 26 of 26 fixed-epoch, non-updating exact visual comparisons and a final scan showing no
  leftover candidate Node, Electron, or Chrome process.

## Configured-unavailable contracts

These states fail closed or are surfaced through typed capability/producer health. They
are not release P1 findings because the candidate does not claim the missing deployment
authority:

- The production hosted private-repository provider, host credential broker, and external
  exact-commit verifier have typed ports but no default deployment adapters. Local-only
  Git is the default posture (`ELECTRON_EVOLUTION_IMPLEMENTATION_REPORT.md`,
  "Configured-unavailable and unfinished local-only work").
- Brokered Skill workflow evaluation and `/test` require an enabled digest-pinned worker,
  the `test.run` Tool, and an invoking agent actually granted that Tool (same section).
- Hook lifecycle points without an authoritative product owner remain unavailable,
  including `agent.after_finish` and workspace open/close. The governed artifact promotion
  facade still requires caller migration. Hook approval continuation is intentionally
  supported only for `command.before_validate`; other lifecycle points reject it rather
  than pretending the original owner can resume
  (`PUNTY_HOOK_PRODUCER_MATRIX.md`, lines 16-24 and 81-87).
- The optional external-service gate requires configured PostgreSQL, a digest-pinned
  Podman worker image, and local inference. The portable gate reports these unavailable
  when absent and does not start replacement services
  (`ELECTRON_EVOLUTION_IMPLEMENTATION_REPORT.md`, same section).

## Remaining P2 and operational debt

1. **SSE byte and cursor hardening.** `BrowserEventHub.onmessage` parses `message.data`
   before imposing an event byte cap and advances its last cursor without monotonic
   validation (`packages/platform-browser/src/browser-platform.ts`, lines 270-288).
   `InMemoryProjectionStore.apply` deduplicates event IDs but accepts a distinct older
   cursor and moves its cursor backward (`packages/projection-store/src/store.ts`, lines
   137-143). The source is the authenticated canonical backend and REST bootstrap is now
   bounded, so this is P2. Add an event byte limit and strictly increasing/same-cursor
   conflict handling; workspace-global sequences may legitimately contain gaps.

2. **Presentation durability health and scope.** A renderer storage write failure is
   swallowed when the synchronized in-memory fallback succeeds
   (`packages/widgets/workbench/src/model.ts`, lines 149-176 and 201-213). Current-session
   presentation state remains available, but restart durability is not surfaced. The
   default namespace is also presentation-global rather than workspace/user scoped.
   Backend authority is never stored there.

3. **Universal post-commit Hook observation.** Git transactions use synchronous journal
   appends that are not republished to the in-process event hub after commit, so
   `event.after_append` truthfully reports degraded rather than universal coverage
   (`PUNTY_HOOK_PRODUCER_MATRIX.md`, lines 27-43). General coverage requires a durable
   post-commit outbox-to-Hook relay; dispatch must not occur inside the Git transaction.

4. **Indeterminate crash reconciliation.** A Tool backend may complete a side effect
   before its worker crashes, Tool continuation dispatch may crash after starting, an
   approved Skill adapter may cross its execution boundary, or a Hook action may cross
   `started` without terminal evidence. Recovery records these cases as failed or
   indeterminate and never repeats them automatically
   (`src/punty/tools/broker.py`, lines 915-943 and 945-1006;
   `src/punty/skills/invocation.py`, lines 363-399;
   `src/punty/hooks/service.py`, lines 170-188 and 1081-1095). This is the safe
   at-most-once default; operator reconciliation and provider-enforced idempotency are
   future operational work.

5. **Immediate in-flight revocation.** Live authority is checked through the controlled
   backend/adapter boundary, but the control plane cannot instantly revoke an external
   process or provider side effect already running. Cancellation remains cooperative
   after dispatch. This limitation must remain explicit for high-impact adapters.

6. **Remote desktop credential scope.** Remote desktop operation still uses the full
   operator bearer because the backend has no narrow, revocable desktop service token
   (`docs/desktop/CURRENT_REPOSITORY_INTEGRATION.md`, lines 63-65 and 357). The default
   loopback posture and exact main-process route policy contain the current slice; scoped
   credentials are required hardening before broader remote deployment.

7. **Large-catalog authentication probe.** Electron validates a credential with
   `/workspaces?limit=1`, but the current route returns the full workspace catalog. The
   64 KiB authentication response cap can therefore reject a legitimate unusually large
   catalog (`apps/electron/src/main/data-plane-security.ts`, lines 180-191;
   `src/punty/api/routers/core.py`, lines 185-187). A small authenticated health or
   capabilities probe, or real list pagination, should replace it.

## Sign-off

Security disposition: **GO**. There are no known P0 or P1 findings in implementation
commit `b9646fa83d834480f1044a6a8b0ba94c6ce9170a`. Configured-unavailable capabilities and
the P2 items above must remain visible and must not be described as fully implemented.
