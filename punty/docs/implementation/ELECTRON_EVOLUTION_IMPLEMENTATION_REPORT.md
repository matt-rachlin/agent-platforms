# Electron Evolution Implementation Report

Report date: 2026-08-11

Live-audit checkpoint: `d4c45c31e93503816cae2cc85a4156c4e1ca702d`

Combined implementation branch: `ah/integration/electron-evolution`

Combined implementation commit: `b9646fa83d834480f1044a6a8b0ba94c6ce9170a`

Promoted live `integration` merge commit:
`017bf919c1247fe508815bc52dbfbf65a419df77`

## Outcome

Punty now treats Skills, Harness Hooks, Git repositories and linked
agent worktrees, hierarchical widgets, and the Electron shell as versioned platform
contracts. The implementation begins at schema, storage, authority, event, service,
and registry boundaries; the workbench is a consumer of those contracts rather than
their owner.

The mandatory live audit and raw evidence are recorded in
`ELECTRON_EVOLUTION_LIVE_AUDIT.md` and
`ELECTRON_EVOLUTION_LIVE_AUDIT_RAW.txt`. The branch/worktree ownership and integration
order are recorded in `ELECTRON_EVOLUTION_IMPLEMENTATION_PLAN.md`.

## Implemented platform contracts

### Skills

- Versioned definitions and immutable compiled versions for system, user, workspace,
  and run scope, with owner-aware identity and migration support.
- Trust-before-discovery and metadata-first binding checks prevent project content
  parsing through a trusted decoy workspace.
- Deterministic slash-command resolution, collision reporting, exact-version
  invocation, CRUD/status/test APIs, optimistic concurrency, idempotency, canonical
  events, and typed desktop lifecycle commands.
- Inline, delegated, and brokered workflow execution share the runtime authority
  boundary. Delegation creates a real child agent with a governed linked worktree.
- Effective authority is the intersection of invoker grants, immutable Skill ceiling,
  workspace ceiling, and exact approval ceiling. Approval resumes revalidate current
  workspace/run/agent authority before loading executable content.
- The versioned `/test` Skill and focused evaluation path use the Tool Broker's
  `test.run` authority; they are explicitly unavailable when that governed execution
  prerequisite is not configured.

### Harness Hooks

- Closed, typed lifecycle vocabulary spanning trust, commands, runs, agents, context,
  models, tools, processes, memory, artifacts, approvals, events, and Git.
- Versioned definitions, deterministic ordering/dependencies, failure policy,
  bounded patches, immutable source pins, optimistic revisions, idempotent commands,
  canonical evidence, and LangChain/runtime adapters.
- Project Hook definitions remain inert before trust and are metadata-gated before
  persisted manifests are parsed. Executable project Hooks run through the Tool Broker
  and isolated worker protocol, never through an in-process fallback.
- The sandbox runner is an isolated, stdlib-only fixed image entrypoint with bounded
  structural I/O, hardened Git source pinning, no-follow exact-byte verification, and
  process recursion suppression for the Hook runner itself.
- Command validators durably suspend on approval and resume only the exact same-key,
  same-fingerprint, pinned Hook chain after a one-shot decision. Drift, denial,
  expiry, concurrent replay, and current-authority loss fail closed.
- Before-points enforce; committed/error after-points are isolated observers and cannot
  falsify or replace an already committed result.

### Git-native workspaces

- New trusted workspaces initialize as local-only Git repositories. Existing non-empty
  roots remain inert until explicit trust/activation evidence.
- The primary/default worktree is operator/integrator-only. Each writable agent gets a
  distinct governed linked worktree and branch; reviewers receive read-only worktrees.
- Repository, remote, worktree, integration, operation, recovery, and promotion records
  are durable and versioned. Public mutations require positive optimistic versions and
  idempotency keys.
- Commits carry exact Harness task/run/agent/evidence trailers. Integration retains
  conflicts, verifies the exact combined commit, and promotes only a clean fast-forward
  of that verified commit.
- Remote configuration is explicit/private, endpoint-exact, brokered without exposing
  credentials to sandboxes, and protected from repository Git configuration redirects.
- Worktree lock/release/unlock/move/remove/repair/prune/branch-cleanup use marker-bound
  private admin identity, repository locks, repeated physical/durable authority checks,
  evidence retention, and safe crash replay. Unknown, dirty, unmerged, unpromoted, or
  aliased worktrees are retained.
- Stale commit/integration/verify/configure/hosted-remote races are rejected before Git,
  verifier, provider, or broker side effects.

### Hierarchical widget runtime and Electron

- A versioned six-node layout tree resolves widget IDs through registries. Widgets,
  configuration pages, transcript renderers, artifact renderers, typed commands, Skill
  palette entries, Hook contributions, icons, layouts, and themes are all registries.
- Widget contexts expose only declared projections, query services, commands, and UI
  capabilities. Direct HTTP/SSE/IPC/filesystem/process/Git imports are rejected by the
  package boundary gate.
- Descriptor `stateSchema` and `settingsSchema` are bounded local-only runtime contracts.
  State is validated on load, after migration, and before writes; settings are validated,
  cloned, and deeply frozen. Corrupt state is isolated to a recoverable widget diagnostic.
- Presentation state uses a bounded versioned renderer storage document and repairs or
  resets corrupt primary storage without blanking the shell.
- Browser and Electron adapters implement the same typed service conformance suite.
  Electron uses `app://punty`, context isolation, renderer sandboxing, strict CSP,
  no Node integration/webview, denied navigation/popups/permissions/downloads, fixed
  sender-bound IPC, and a main-owned bearer data plane with exact route/method policy.
- The Lumen Slate workbench is registry-composed and includes the seven required
  configuration pages, Skill palette, full-height sidebars, delegated-agent scaling,
  linked-worktree/private-remote posture, managed shells, transcript filters, lifecycle
  editors, approval consent evidence, and explicit unavailable/degraded states.

## Security and trust results

The final exact-commit adversarial disposition is recorded separately in
`EVOLUTION_SECURITY_REVIEW.md`. Major closed boundaries include:

- no project Skill/Hook parsing or execution before current trust;
- current ACTIVE + TRUSTED reauthorization at delayed execution/resume boundaries;
- no agent writable path into the protected primary worktree and no agent-facing
  read or write access to `.git` metadata;
- no raw Tool/Execution envelope, arguments, stdout/stderr, model prose, or secrets in
  canonical events and browser projections;
- bounded, non-retrieving JSON Schema evaluation for Hooks, Skills, Tools, and widgets;
- exact one-shot approval intent with actor/action/resource/authority/scope/duration and
  request fingerprint;
- exact endpoint/commit/ref authorization for private remote operations;
- narrow Electron origin, credential, IPC, route, response-size, and deadline boundaries.

## Verification evidence

The portable release gate was run from the repository root with
`SOURCE_DATE_EPOCH=1786413600` and visual baseline updates disabled. It completed as one
unchanged-tree gate for implementation commit
`b9646fa83d834480f1044a6a8b0ba94c6ce9170a`, including the optimized desktop package
validation.

| Gate | Final result |
|---|---|
| Ruff | PASS |
| strict mypy | PASS, 170 source files |
| schemas/examples/tools/events | PASS, 19 schemas / 12 examples / 189 tools / 174 event kinds |
| secret scan | PASS |
| checked-in OpenAPI | PASS, snapshot current |
| Alembic heads/migrations | PASS, one head at `0012`; SQLite upgrade coverage included |
| Python non-live matrix | PASS, 724 passed / 7 deselected / 3 dependency deprecation warnings |
| bounded backend smoke | PASS, 15 canonical events / run status `executed` |
| root npm check/test/build | PASS |
| browser/Electron shared conformance | PASS in both adapters; authenticated `app://` smoke PASS |
| fixed-epoch visual regression | PASS, 26 exact RGBA and structural comparisons, no updates |
| Cargo fmt/clippy/test/release build | PASS, all workspace targets and optimized desktop binary |
| desktop package validation | PASS, install/remove validation preserved operator/backend data |
| `git diff --check` | PASS |

Visual evidence and recursive inspection are recorded in
`ELECTRON_EVOLUTION_VISUAL_QA.md`. The checked-in OpenAPI is
`docs/implementation/openapi.json`. The visual evidence recursive SHA-256 is
`4984777df84225743967b9b022731c78326de6899750235b33ef492c4890cbdb`; the metrics
SHA-256 is `c2aeb6a9e57717bfc73915df08a49aac9ad1da13033e49ecceb10e456b53b523`.

## Configured-unavailable and unfinished local-only work

These states are deliberate and are surfaced through capability health rather than
simulated as success:

- The production hosted private-repository provider, host credential broker, and external
  exact-commit verifier have typed ports but no default deployment adapter. Local-only Git
  remains the default working posture.
- Brokered Skill workflow evaluation and `/test` require an enabled digest-pinned worker,
  the `test.run` Tool, and an invoking agent that is actually granted it.
- Hook lifecycle health truthfully reports lifecycle owners that have no authoritative
  product transition, including workspace open/close and Git push when the corresponding
  adapter/operation is unavailable. Synchronous Git journal appends currently make
  `event.after_append` degraded rather than claiming universal delivery.
- Presentation-state writes degrade to current-session memory if renderer storage rejects
  persistence; backend authority is never stored there.
- The portable release gate does not substitute for the optional external-service gate.
  PostgreSQL, a digest-pinned Podman worker image, and configured local inference are
  required to attest that gate and are reported unavailable when absent; no duplicate
  service is started.

Non-blocking hardening debt is recorded in the final security review rather than hidden
inside a completion claim.
