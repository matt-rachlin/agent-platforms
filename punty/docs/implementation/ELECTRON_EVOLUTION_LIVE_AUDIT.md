# Electron Evolution Live Audit

Audit date: 2026-08-10 (America/New_York)

## Audit identity and safety checkpoint

- Repository: `/home/user/workspaces/workshop/projects/punty_bootstrap`
- Initial branch: `integration`
- Initial commit: `38f07d10ecb1c0e78bf1542f1376b347558aa858`
- Initial posture: 108 modified tracked files and 329 non-ignored untracked paths from
  the prior implementation session.
- Mandatory checkpoint: `d4c45c31e93503816cae2cc85a4156c4e1ca702d`
  (`checkpoint: preserve live state before electron evolution`).
- Backup ref: `backup/electron-evolution-preflight-20260810`.
- Existing linked worktrees at audit start: `l2-postgres`, `l3-runtime`, `l4-sandbox`,
  and `l5-models` under `.claude/worktrees/`.
- The checkpoint was created only after the supplied package validator, the live secret
  scanner, and `git diff --check` passed.

The live repository is authoritative. The supplied handoff is retained as design input and
was not mistaken for implemented code.

## Mandatory service/process audit

`ss -ltnp` found no listening application service. Process matching found no active
Punty API, Vite, Electron, or development HTTP server; only the Codex sandbox command
matched its own process scan. No service was reused, started, or duplicated during the audit.

There is no Electron application in the live tree. `apps/desktop` and `crates/desktop_*` are a
native Rust/GPUI client. `apps/web` is a React/Vite client. The Electron implementation must be
a thin, security-bounded host for shared TypeScript contracts and widgets; it must not replace
or silently relabel the GPUI application, and it must not become an independent backend,
filesystem, process, or Git authority.

## Baseline verification

| Gate | Audit result |
|---|---|
| Handoff package validator | Passed all supplied Skill, Hook, Git, and widget examples |
| Secret scan | Passed; no common credential material found |
| `git diff --check` | Passed before checkpoint |
| Live contract validator | Passed: 14 schemas, 5 examples, 188 runtime tools, 109 event kinds |
| Ruff (`src tests scripts`) | Passed |
| strict mypy | Passed for 125 source files |
| OpenAPI `--check` | Passed at the checkpoint |
| Web Vitest | Passed: 4 files, 22 tests |
| Web TypeScript and production build | Passed; Vite built 1,861 modules |
| Smoke test | Passed; one run produced 14 canonical events |
| Full non-live pytest | Passed outside network isolation: 374 passed, 7 live tests deselected, 3 deprecation warnings in 122.79s. Initial `TestClient` and loopback uvicorn runs hung/failed only inside the command sandbox's isolated network namespace. |
| Portable release gate | Stopped first because Ruff scans the supplied handoff validator, whose imports are not formatted |
| Rust format | Passed |
| Rust locked Clippy/test/build | Blocked before compilation because `Cargo.lock` is stale relative to workspace manifests |

These are baseline findings, not waived gates. The integration commit must repair or explicitly
resolve them and rerun the exact combined tree.

## Live contract inventory

- Event authority: closed lowercase dotted vocabulary in
  `schemas/event-vocabulary.json`, hash-chained journal, transactional outbox and replay.
- OpenAPI snapshot: `docs/implementation/openapi.json`; no Skill, Hook, worktree, integration,
  or Electron/widget metadata endpoints.
- Migration head: `0007_knowledge_bases.py`; no Skill, Hook, repository, worktree,
  integration, or workspace-trust tables.
- Store: `SqlStore` plus SQLite/PostgreSQL adapters and a unit-of-work pattern.
- Workspace authority: path-safe file manager with active/archived state only.
- Git: `src/punty/workspace/git.py` exposes hardened fixed-argv status/diff reads.
- Agent isolation: `AgentFactory` materializes bounded `isolated_copy` trees; it does not
  provision linked worktrees even though the agent schema advertises `isolated_worktree`.
- Frontend: `apps/web/src/App.tsx` owns a concrete shell and components import raw API helpers.
- Native desktop: useful registry/layout/read-model precedents exist, but the default workbench
  bypasses generic layout composition and no Electron bridge exists.

## Skills subsystem comparison

| Specification requirement | Live evidence/posture | Required implementation |
|---|---|---|
| Skill is a versioned procedure, not an agent/tool/grant | Only prose references exist | Add distinct domain models and authority service; never map Skills to agent identities or grants |
| Capability intersection/non-expansion | `GrantSet` attenuation and Tool Broker grant reconstruction are reusable | Compute invocation grants as invoker ∩ skill requirements ∩ workspace policy ∩ invocation approval; persist the decision |
| System/user/workspace/run scopes | No scope model or resolver | Closed scope enum, visible precedence/collisions, and exact namespaced resolution |
| Package format and immutable versions | No package compiler; agent upsert semantics are mutable | Safe bounded package loader, referenced-schema validation, canonical compiled manifest/hash, immutable versions and deprecation |
| Registry | Absent | Durable definition/version/command indexes with provenance, compatibility and status |
| Compiler | Absent | Reject executable material, unsafe paths/symlinks and unresolved policies; compile only after trust |
| Slash command resolver | Composer sends ordinary text | Parser/autocomplete, aliases, collisions, `/skill:{scope}/{command}`, exact version pinning |
| Invocation service | Absent | Durable lifecycle, idempotency, context binding, capability/approval checks, output validation, cancellation/timeouts |
| Inline/delegate/workflow modes | Absent | Explicit adapters behind one invocation contract; none may bypass normal runtime/tool policy |
| Evaluation service | Absent | Fixture/contract evaluation records and promotion compatibility gate |
| Invocation lifecycle | Absent | Typed state machine from requested through evaluated, with terminal failure/cancel/timeout states |
| API | No `/api/v1/skills` paths | Implement all required CRUD/version/enable/disable/deprecate/resolve/invoke/test capabilities plus read-only invocation views |
| Canonical events | No Skill group in the 109-kind vocabulary | Add all required definition, resolution, invocation and evaluation events using live lowercase dotted naming |
| Projection/replay | Projector ignores events without a run | Add catalog/invocation projections and workspace/global refresh/event semantics |
| UI | No Skills page or slash palette | Registered Skills configuration page, large editor seam, typed Skill service/projection and `/ Skill` palette |
| Trust/security | No workspace trust state | Project packages inert before trust; declarative content only; helpers are brokered tools; hashes/provenance recorded |
| Tests | None | Schema/package, collision, versioning, non-expansion, approval, modes, output, ordering/replay, history, malicious/pre-trust and UI tests |

## Harness Hooks subsystem comparison

| Specification requirement | Live evidence/posture | Required implementation |
|---|---|---|
| First-class Harness Hook | Existing callback usages are framework/local helpers only | Add a platform-owned definition, registry, dispatcher and invocation record |
| Closed hook kinds | Absent | Observer, validator, transformer, wrapper and action enum with enforced mutation limits |
| Stable lifecycle vocabulary | Absent | Closed enum for every specified workspace, command/run, agent/team, context/memory, model, tool/process, artifact/approval, Git and event point |
| Versioned definition | Absent | Immutable definition/version records covering scope, trust, ordering, conditions, execution, schemas, timeout/retry/failure, capabilities, provenance and compatibility |
| Deterministic ordering | Absent | Mandatory/workspace/user/plugin class order, dependency DAG, priority and stable-ID tie break; reject cycles at registration |
| Trusted/sandboxed execution | Podman/Tool Broker foundations exist | Only audited built-ins in-process; project/external handlers use governed sandbox/tool/workflow execution |
| Project trust gate | Workspace has no trust field | No discovery or execution before trust; add durable trust state and evidence |
| Failure semantics | Absent | Fail-closed, fail-open and approval behavior with secure defaults and durable continuation owner |
| Typed result/patch | Absent | Immutable structured input, typed result, bounded declarative conditions and schema/path-authorized patches |
| LangChain adapter | LangGraph has direct `review_hook`/`finish_hook` callbacks | Translate appropriate phases behind Harness dispatch; Harness policy/events/timeouts remain authoritative |
| API/events | No routes or vocabulary | Implement registry/version/enable/disable/test/simulate/remove plus all required invocation/decision/patch/cycle events |
| Lifecycle wiring | No central dispatcher | Integrate at workspace, command/run, factory/team, context/memory, model, broker/execution, artifact/approval, Git and post-append seams |
| Event recursion protection | Absent | Post-commit observer dispatch with depth/origin guard for `event.after_append` |
| UI | No Hooks page | Registered Hooks page with lifecycle, kind, source/trust, order, timeout/failure, mode, state, metrics and test/simulate actions |
| Tests | None | Ordering/restart, cycles, timeout/cancel, failure policies, approval resume, patches, recursion, trust/sandbox, LangChain equivalence, replay and UI tests |

Critical shared blockers are `approvals.run_id NOT NULL`, hard-coded approval resumption,
run-only event projections, missing definition/invocation correlation fields, and the lack of a
runtime command-envelope dispatcher. The contract/data foundation owns these changes once.

## Git-native workspace/worktree comparison

| Specification requirement | Live evidence/posture | Required implementation |
|---|---|---|
| Every workspace is Git-backed | Workspace creation creates a directory/row only | Trust-aware initialize/import flow with local `main` default and repository identity |
| Local/private default | Status shows repositories but creation has no Git posture | No remote by default; explicit remote binding; hosted creation private by default |
| Existing non-Git confirmation | Absent | Return initialization plan and require operator confirmation before baseline commit |
| Existing repo preservation | Read adapter refuses unsafe config but does not register authority | Import without rewriting history/remotes; persist root/common-dir/HEAD/trust/provenance |
| Linked-worktree detection | `inspect_git_repository` requires `.git` directory and rejects `.git` files | Resolve `--git-common-dir` safely and support existing linked worktrees without nested init |
| Main worktree protection | Convention only | Service-level actor/capability denial and no writable main mount for agents |
| Writable agent worktrees | Factory makes copied trees | One branch, linked worktree, record, lease and ID-scoped sandbox mount per writable agent task |
| Read-only reviewers | No explicit worktree/snapshot mode | Read-only snapshot/worktree mount and no commit/push capability |
| Commit policy/trailers | Native fixed Git reads/show exist; no authority commit | Structured stage/commit service with required Harness trailers and exact parent/result IDs |
| Integration/promotion | Absent | Integration record, declared order, conflict preservation, exact integrated commit, gate evidence and operator/integrator-only promotion |
| Git Workspace Service | Only status/diff | Fixed argument-array repository/worktree/branch/commit/log/integration/promotion/fetch/push operations; no arbitrary shell strings |
| Repository/worktree/integration data | No tables/entities | Durable normalized records, leases/locks/cleanup and recovery reconciliation |
| API/events | Two GET endpoints only; no Git vocabulary | Implement required initialization, remotes, worktrees, commit, lock/release, integration verify/promote, fetch/push APIs and canonical events |
| UI | Existing clients show status/diff only | Compact worktree/private-remote strip plus replaceable full Git widget with operator/main/integration/agent states |
| Credential/privacy security | Read adapter disables hooks/config helpers | Keep credentials host-side, approval-gate network/push, map mounts by ID, trust-gate Git executable hooks, never delete unmerged work |
| Tests | Status/diff tests exist but API request boundary currently hangs | Add all init/import/link/privacy/concurrency/main denial/trailer/conflict/exact-promotion/recovery/credential/path tests |

## Hierarchical Electron widget runtime comparison

| Specification requirement | Live evidence/posture | Required implementation |
|---|---|---|
| Electron main/preload/React layering | No Electron packages or bridge | Thin Electron host, context isolation, renderer sandbox, narrow typed preload and shared React shell |
| Widgets cannot use raw transport/IPC/filesystem/Git | Many React components import `lib/api.ts` directly | App/service/projection packages; only browser/Electron adapters own fetch/SSE/IPC |
| Versioned layout tree | Rust layout supports split/tabs/stack/widget; React is hard-coded | Shared serializable split/stack/tabs/widget/overlay-slot/conditional tree with migrations |
| Missing-widget recovery | Native default can fail or bypass generic rendering | Diagnostic placeholder and safe fallback preset, never blank shell |
| Complete Widget contract/context | Native descriptor lacks several fields; React has none | Version/category/projections/commands/schemas/migrations/slots/capabilities plus scoped context |
| Required registries | Native has partial widget/config/icon/renderer registries | Authoritative widget, config page, transcript, artifact, command, Skill command, Hook contribution, icon, layout preset and theme registries |
| State ownership | Native normalized state is a precedent; React duplicates query state | Backend authority + normalized projection store + navigation + widget-local versioned state |
| Typed service boundaries | Native `PuntyApi` exists; React imports API helper | Shared interfaces and browser/Electron adapters passing the same contract suite |
| Seven configuration pages | React/navigation and native notebook differ; Skills/Hooks absent | Exactly Tools, KB, Skills, Agents, Hooks, Cron, Conf as registered pages with unavailable states |
| Transcript/artifact extensibility | Native renderer registries exist but composition can bypass them | Authoritative injected registries with safe unknown fallback and isolated untrusted HTML |
| Plugin posture | No Electron plugins | Compile-time internal contributions only in phase 1; no Node/Electron authority |
| Evolution controls | Partial native tests/screenshots | Token/dependency lint, widget lab, snapshots, migrations, flags, compatibility, accessibility/performance budgets |
| Required package boundaries | No shared TypeScript packages | `packages/app-contracts`, `projection-store`, `widget-runtime`, `platform-browser`, `platform-electron`, primitives/tokens/widgets, and `apps/electron` |
| Replaceability proof | Native has partial task/renderer/layout precedents only | Alternate task widget, transcript renderer, configuration page and layout preset by registration/manifest changes only |

## Visual baseline findings

All supplied screenshots and the contact sheet were inspected, including 2048×1152 default,
Skills, Hooks and slash-palette states plus 1600×900 and 1380×800. The target is the
Lumen Slate three-column workbench with full-height independently scrolling sidebars, eight
visible delegated agents at the primary size, managed shell tracking, transcript filters,
typed `/ Skill` palette, seven configuration tabs, and explicit local/private remote,
operator/main, agent worktree and integration branch state.

The existing GPUI visual evidence is not evidence for Electron and is stale in places. The
new runtime must run the full matrix in `08_RECURSIVE_VISUAL_QA.md`, including 1920×1080,
125/150% scale, 200% text, reduced motion/transparency, forced colors, 8/20/100 agents,
empty/long/reconnecting/approval/conflict/unavailable states, and repeated inspect/fix cycles.

## Security decisions fixed by this audit

1. Workspace trust precedes project Skill/Hook discovery, dependency install, MCP loading,
   writable agent worktrees, secrets, scripts, and Git network operations.
2. Skills attenuate authority only. Hook actions use ordinary brokered commands/tools.
3. Project/external executable hooks never run in the API or Electron process.
4. Electron exposes no generic IPC invocation, shell, filesystem, process, Git or credential API.
5. Git uses structured argument arrays, disables untrusted executable hooks, protects main,
   preserves conflicts/unmerged work, and promotes only an evidence-gated exact commit.
6. Canonical events carry IDs, versions, actor, policy/trust and evidence references, never
   secret values or unnecessary full prompt/package bodies.

## Audit conclusion

The live tree contains strong event/store/policy/tool/path-safety foundations and a mature
native desktop precedent, but none of the four requested subsystems is complete. Implementation
must begin with shared schemas, event/data/command contracts and migration `0008`, then compose
specialist services and UI through the integration owner. The exact ownership and worktree map
is recorded in `ELECTRON_EVOLUTION_IMPLEMENTATION_PLAN.md`.
