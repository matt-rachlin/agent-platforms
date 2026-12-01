# Electron Evolution Skills/Hooks Security Review — Draft

> Historical checkpoint only. This pre-integration draft is superseded by
> `EVOLUTION_SECURITY_REVIEW.md`, which records the final exact-tree GO disposition.

Review base: `f90af5f2470e55652c680ede4134fb9e0734718d`

Review date: 2026-08-11

Scope: combined Skills, first-class Harness Hooks, shared approval/event/SQL/API seams

Historical checkpoint disposition: **blocked at that time; superseded by the final GO review**

This is an adversarial authority review, not final sign-off. Git composition and the
hierarchical Electron/UI runtime were still in flight when this review was performed.
The product source was not changed by this review; only new tests and this draft were
added.

## Executive result

The subsystem cores contain meaningful security controls: project Skills and Hooks are
gated before initial parsing, Skill packages are bounded and declarative, Skill grants
are intersected across all four ceilings, immutable version IDs survive approval waits,
Hook failures redact exception messages, Hook ordering is deterministic, and all declared
event kinds are in the closed vocabulary.

The combined application is nevertheless not ready to claim these as live platform
contracts. Skills are not composed or mounted at all. The live Hook service has no
sandbox runner, most lifecycle points are not wired, and the Hook API/service currently
permits scope confusion, unauthorized patches, approval replay, and successful-result
secret leakage. Strict `xfail` tests preserve each confirmed gap without making the
working controls appear broken.

Focused status at this draft:

- pre-review subsystem baseline: `26 passed`;
- new authority tests: `14 passed`, `14 xfailed` (confirmed gaps);
- contract validator: passing;
- checked-in OpenAPI: stale by design at this base and fails `--check`.

Additional gate evidence: strict mypy passes all 152 source files; the focused Ruff
scope passes. Full `ruff check src tests` is blocked by two unrelated pre-existing import
order findings in `tests/test_model_fallback.py` and `tests/test_model_redaction.py`.
The migration test module reports `1 passed, 6 skipped` because no PostgreSQL service is
reachable at the configured test DSN; no service was started or duplicated for this
review.

## Confirmed controls

### Skills

- `SkillCompiler.require_trust` runs before directory inspection or payload parsing for
  workspace/run packages (`src/punty/skills/compiler.py:54-75`, `:108-116`).
- Package compilation uses `yaml.safe_load`, rejects YAML anchors/aliases, symlinks,
  non-regular files, executable bits/suffixes, traversal/absolute paths, remote schema
  references, secret-shaped keys, excessive files/bytes/depth/nodes, and TOCTOU symlink
  replacement (`src/punty/skills/compiler.py:54-298`).
- Exact Semantic Version resolution is supported, versions are content-hash immutable,
  and approval continuation reloads the invocation's `skill_version_id`, not the current
  catalog head (`src/punty/skills/repository.py:193-235`,
  `src/punty/skills/invocation.py:219-238`).
- `SkillPlatform._validate_context` rejects workspace/run and run/agent mismatch before
  invocation creation (`src/punty/skills/platform.py:52-73`).
- Skill authority is the intersection of invoker, Skill ceiling, workspace ceiling, and
  approval ceiling across tools, MCP servers, API scopes, connection IDs, paths, network,
  side effects, and delegation (`src/punty/skills/capabilities.py:8-67`).
- Invocation arguments reject secret-shaped fields before durable storage. Handler
  exception text and schema-failure detail are replaced by bounded generic errors before
  event persistence (`src/punty/skills/invocation.py:94-97`, `:406-455`).
- Skill repository state transitions use compare-and-set source states, so a completed
  approval continuation is not replayed (`src/punty/skills/repository.py:361-409`).

### Hooks

- Lifecycle names are a closed enum; `event.after_append` is observer-only; workspace
  Hooks must declare sandbox execution; only system Hooks may be builtin
  (`src/punty/hooks/models.py:10-137`).
- Hook ordering is deterministic across input permutations and rejects unknown,
  cross-class, duplicate, and cyclic dependencies (`src/punty/hooks/compiler.py:28-139`).
- Initial project Hook registration checks trust before compiling the supplied manifest,
  and dispatch omits workspace Hooks while trust is absent
  (`src/punty/hooks/service.py:56-64`, `:166-188`, `:450-459`).
- `IsolatedHookExecutor` exposes a JSON-only runner protocol and does not launch a shell
  or import project code (`src/punty/hooks/executors.py:51-82`).
- Input/output JSON Schema, required-capability membership, timeout, retry, failure policy,
  and JSON Patch operation/path roots are enforced in the execution service
  (`src/punty/hooks/service.py:347-448`, `:473-486`).
- Handler exception values are not copied into invocation errors, events, approval details,
  or operator-facing failure reasons (`src/punty/hooks/service.py:383-448`).
- Hook approvals load the immutable `hook_version_id` saved on the invocation
  (`src/punty/hooks/repository.py:154-168`,
  `src/punty/hooks/service.py:251-296`).

### Shared contracts

- Every Skills/Hook event constant exercised or declared by the cores is present in the
  closed `schemas/event-vocabulary.json` vocabulary.
- SQLite installs all four Skills tables and all three Hook tables. Version and invocation
  foreign keys use `RESTRICT` for immutable definition/version history; workspace, run,
  agent, and approval foreign keys exist where represented
  (`src/punty/store/schema.sql:151-266`).
- PostgreSQL revision `0008` creates the matching tables and approval continuation columns
  (`src/punty/store/migrations/versions/0008_electron_evolution_contracts.py:15-143`).

## Release-blocking findings

### EVOL-RB-01 — Skills are not a live application contract

`SkillPlatform` and the typed Skills router exist in isolation, but `AppState` has no
Skills field, `build_state()` does not construct one, and `create_app()` does not mount
the router (`src/punty/app_state.py:29-57`,
`src/punty/api/app.py:20-62`, `:552-578`, `:649-657`). Consequently the live
OpenAPI contains no `/api/v1/skills` routes. The shared approval decision endpoint only
dispatches `tool` and `hook` continuations, never `skill`
(`src/punty/api/routers/core.py:1117-1125`).

Required fix: compose a single `SkillPlatform` from the shared store/journal/trust and
server-derived grant providers, add it to `AppState`, mount the router behind operator
auth, and dispatch approved/denied/expired `skill` continuations through it.

Tests: `test_live_openapi_and_state_mount_the_skills_platform_contract`,
`test_shared_approval_endpoint_dispatches_skill_continuations`.

### EVOL-RB-02 — The live Hook service cannot execute project Hooks safely

The isolated runner abstraction is sound when injected, but `build_state()` passes only
`builtin_executor`; both `service_executor` and `sandbox_executor` remain `None`
(`src/punty/api/app.py:207-226`,
`src/punty/hooks/service.py:33-53`). A trusted project Hook can be registered in
the live app, then fails because no governed executor exists. Supplying an in-process or
shell fallback would violate the contract.

Required fix: bind workspace/external Hooks to a real Tool Broker/Podman-or-equivalent
structured runner with server-derived filesystem/network/secrets/resource policy. Do not
bind `LocalDevExecutor` as an isolation boundary.

Test: `test_live_hook_service_mounts_a_sandbox_executor`.

### EVOL-RB-03 — Hook context and stored-project scope can be rebound

`HookService.dispatch` validates only that `context.workspace_id` names a workspace; it
does not verify that `context.run_id` belongs to that workspace or that
`agent_instance_id` belongs to the run (`src/punty/hooks/service.py:166-205`).
The relational schema checks each foreign key independently, so a mixed A/B authority
tuple is persisted and emitted.

Separately, `POST /hooks/{hook_id}/test` loads a stored Hook by ID, discards its stored
`workspace_id`, and calls `simulate`, which constructs a new record bound to the
caller-supplied context workspace (`src/punty/api/routers/hooks.py:104-112`,
`src/punty/hooks/service.py:226-249`). A Hook stored for trusted workspace A can
therefore execute against trusted workspace B.

Required fix: centralize a Hook context-authority validator equivalent to
`SkillPlatform._validate_context`; enforce the stored definition's workspace and user
owner at every get/test/version/status/invocation boundary.

Tests: `test_hook_dispatch_rejects_cross_workspace_run_and_agent_context`,
`test_stored_workspace_hook_test_cannot_rebind_to_another_workspace`.

### EVOL-RB-04 — Hook patch authorization and bounds are incomplete

`_validate_patch` checks kind, operation, pointer shape, and optional root prefixes, but
never checks `mutation_policy.allowed`. With `allowed=false` and `paths=[]`, a transformer
or wrapper may patch any absolute path. There is also no operation-count, path-length,
value-size, or aggregate serialized-size limit (`src/punty/hooks/service.py:473-486`;
`src/punty/hooks/models.py:100-103`, `:159-167`).

Required fix: reject every non-empty patch unless `allowed` is true; require non-empty,
normalized JSON Pointer roots; impose explicit count/per-operation/aggregate bounds before
storage or event emission; reject malformed pointer escapes. Apply the patch in one
authoritative layer and emit `hook.patch_applied` only after actual application. The
current service only returns a patch yet emits an event claiming it was applied
(`src/punty/hooks/service.py:337-344`).

Tests: `test_hook_patch_requires_explicit_mutation_permission`,
`test_hook_patch_operation_count_is_bounded`, plus the passing out-of-root test.

### EVOL-RB-05 — Successful Hook results can leak secrets into canonical evidence

Failure exceptions are sanitized, but successful `HookResult` values are copied in full
to `hook_invocations.result_json`, `hook.invocation_completed`,
`hook.decision_recorded`, and `hook.patch_applied`
(`src/punty/hooks/service.py:316-344`). Secret-bearing annotations, messages,
reasons, evidence strings, or patch values therefore become durable evidence. This
violates the explicit no-secret event contract.

Required fix: reject secret-shaped fields and redact/suppress secret values at the runner
boundary before persistence, with structured secret references rather than values. Apply
the same bounded redaction contract to input/error adapter payloads.

Test: `test_hook_success_payloads_cannot_emit_secret_values`; failure redaction has a
passing companion test.

### EVOL-RB-06 — Approval authority is not exact and Hook continuations replay

Both Skill and Hook continuation resolvers compare run IDs only when
`approval.run_id is not None` (`src/punty/skills/platform.py:230-238`,
`src/punty/hooks/service.py:255-263`). A workspace-only approval whose run is
`NULL` can authorize an invocation pinned to a specific run. Nullable identity must use
exact equality.

Hook resolution also performs an unconditional invocation update. It does not require
the invocation to remain `awaiting_approval`, so resolving the same approved record twice
rewrites a terminal row and emits another canonical decision
(`src/punty/hooks/repository.py:222-250`,
`src/punty/hooks/service.py:264-295`). Skills correctly use a state CAS.

Denied and manually expired approvals fail closed in focused tests, but there is no
durable expiry timestamp or expiry transition worker; `ApprovalState.EXPIRED` is only an
enum value at this base.

Required fix: require exact workspace and nullable-run equality; validate continuation
kind, ID, bound approval ID, pinned version, and expected invocation state in one
transaction; make a decided continuation single-use/idempotent; add the actual approval
expiry lifecycle if expiry is a product contract.

Tests: `test_skill_approval_requires_exact_nullable_run_match`,
`test_hook_approval_requires_exact_nullable_run_match`,
`test_hook_approval_continuation_is_single_use`, and the passing pending/denied/expired/
mismatched-ID suites.

### EVOL-RB-07 — Most advertised Hook lifecycle points have no live producer

The enum exposes the full platform vocabulary, but production dispatch calls occur only
for `workspace.before_trust`, `workspace.after_trust`, and `run.before_start`
(`src/punty/control/service.py:60-66`, `:140-149`, `:184-191`, `:242-252`).
`LangChainHookAdapter` maps agent/model/tool phases but is never bound to a runtime or
gateway. `event.after_append` has a recursion guard but `EventJournal` never dispatches
it. Command acceptance, run finish/error/cancel, context, memory, process, artifact,
approval, Git, and the remaining model/tool points likewise have no producer at this
base.

Required fix: install one adapter at each authoritative lifecycle owner, with explicit
before/after/failure semantics and no duplicate dispatch. Wire `event.after_append`
out-of-band with recursion metadata. Add end-to-end tests proving that each advertised
point fires exactly once and affects the owning operation as declared.

### EVOL-RB-08 — Hook mutations bypass the command-envelope/idempotency contract

Hook routes accept untyped `dict[str, Any]` bodies, return `Any`, derive neither a typed
command envelope nor correlation/causation context, and expose no `Idempotency-Key`
(`src/punty/api/routers/hooks.py:24-126`). Definition mutation and event append
also occur in separate transactions (`src/punty/hooks/service.py:56-164`), as do
invocation state changes and invocation events (`:298-345`). A crash can leave authority
state without canonical evidence, or replay an unsafe mutation.

Required fix: use typed request/response models, server-derived actor/scope, required
idempotency keys, optimistic revisions, and shared `unit_of_work()` transactions/outbox
publication. Reject key reuse with a different request fingerprint. Skills already offer
a useful transport shape, although its response-cache write should also be reviewed for
crash atomicity.

Test: `test_live_hook_mutations_expose_idempotency_and_typed_request_contracts`.

## Follow-up hardening and contract debt

These findings are real, but are separated from the direct authority blockers above.

1. **SQL default shape.** `skill_invocations.effective_capabilities_json` defaults to
   `[]` in SQLite and PostgreSQL even though every model/provider expects a `GrantSet`
   object (`src/punty/store/schema.sql:194`, migration `0008:88`). Change both to
   `{}` and add adapter-parity assertions.
2. **Historical associations.** Skill/Hook invocation `run_id` and Skill
   `agent_instance_id` use `ON DELETE SET NULL`; deleting parents erases direct historical
   attribution. Confirm retention policy or preserve immutable IDs separately. Hook
   invocation rows do not store `agent_instance_id`, `turn_id`, or `task_id` at all even
   though invocation context/events may carry them.
3. **Definition deletion interaction.** Workspace definitions use `ON DELETE CASCADE`
   while version rows use `ON DELETE RESTRICT`. Confirm workspace deletion is intended to
   be blocked by history rather than leaving an operationally surprising cascade/restrict
   conflict.
4. **Uniqueness consistency.** `skill_definitions` has both
   `UNIQUE(scope, workspace_id, name)` and a functional owner-aware unique index. Define
   one canonical identity rule and use it identically on SQLite/PostgreSQL.
5. **User Hook ownership.** Hook definitions have a `user` scope but no owner/principal
   column. In a multi-operator deployment, user Hooks are global. Add durable owner and
   server-derived owner filtering, or remove the user scope until it can be enforced.
6. **Trust revocation/read paths.** Registration and dispatch are gated, but Hook list/get,
   version/status, and stored-test paths parse persisted workspace manifests after trust
   is revoked. Apply the trust gate before loading project content, not only before initial
   registration. Audit the analogous Skill catalog loading path.
7. **Server-derived Hook capabilities.** `HookInvocationContext.effective_capabilities`
   is caller-provided data and the runner receives declared requirements, not a durable
   effective grant object. Bind effective policy server-side and pass only the
   intersection to the governed runner.
8. **Global Hook evidence attribution.** Definition events for system/user Hooks attach
   to the first workspace, and emit no event when no workspace exists
   (`src/punty/hooks/service.py:488-516`). Use a valid global event scope instead
   of arbitrary attribution or silent omission.
9. **Hook immutable-version ergonomics.** Duplicate semantic versions surface adapter
   integrity errors rather than an idempotent same-hash result or domain `Conflict`.
   Latest-version selection is creation-time/ID based rather than SemVer precedence.
10. **Approval expiry.** Add `expires_at`, an atomic pending-to-expired transition, and
    deterministic continuation behavior; do not rely on manual SQL state mutation.
11. **Projection readiness.** Confirm Skills catalog/invocation and Hook registry/recent
    invocation projectors before the UI treats the APIs as authoritative.
12. **OpenAPI snapshot.** `docs/implementation/openapi.json` contains neither Hook nor
    Skill routes. Regenerate only after Skills are mounted and Hook request contracts are
    typed, then make `scripts/export-openapi.py --check` a required gate.

## API and SQL contract observations

### Live API

- Hooks routes are mounted behind operator authentication.
- Skills routes are typed and require idempotency when mounted standalone, but are absent
  from the application.
- Hook list/get/test APIs do not carry a required workspace authority key on every read;
  a guessed Hook ID can cross the intended workspace boundary.
- The shared approval decision response is returned before any Skill continuation could
  run because there is no live Skill dispatcher.

### Shared SQL

- The proposed definition/version/invocation/evaluation columns are present for Skills;
  Hook definition/version/invocation tables are present.
- Definition and version IDs are immutable primary/foreign-key references, and semantic
  version uniqueness exists per definition.
- Approval continuation kind/ID exist and `run_id` is nullable, matching workspace-level
  approvals.
- SQLite/PostgreSQL are structurally aligned for the reviewed entities except for normal
  JSON/JSONB and boolean representation; the invalid `[]` effective-grants default is
  unfortunately aligned on both.
- Database FKs cannot enforce the composite invariant
  `(workspace_id, run_id, agent_instance_id)`; service-layer validation remains mandatory.

## Lifecycle wiring matrix

| Area | Declared | Live producer at review base |
|---|---:|---|
| Workspace/trust | 5 | `before_trust`, `after_trust` |
| Command/run | 6 | `run.before_start` only |
| Agent/team | 6 | none; adapter methods exist for four agent/model-adjacent points but are unbound |
| Context/memory | 5 | none |
| Model | 4 | adapter exists, unbound |
| Tool | 4 | adapter exists, unbound |
| Process | 3 | none |
| Artifact/approval/Git | 10 | none at this base |
| Event | 1 | recursion guard exists; journal producer absent |

This matrix is the primary reason this document cannot sign off “first-class Harness
Hooks” yet: a registry and simulator are present, but most platform operations do not
cross the Hook contract.

## Added adversarial tests

- `tests/test_evolution_skills_authority.py`
  - workspace/run/agent scope validation;
  - pre-trust inertness and malicious YAML/path/symlink/executable/secret-shaped input;
  - exact version and historical approval pinning;
  - pending/denied/expired/mismatched approval behavior;
  - four-way capability non-expansion;
  - failure secret redaction;
  - live composition, approval dispatch, nullable-run, and SQL-default regressions.
- `tests/test_evolution_hooks_authority.py`
  - pre-trust parsing gate and structured sandbox boundary;
  - live sandbox composition;
  - cross-workspace/run/agent and stored-test rebinding;
  - patch permission/path/count bounds;
  - deterministic order, cycle rejection, recursion guard, and replay resistance;
  - pending/denied/expired/mismatched approvals and historical version pinning;
  - failure and success secret leakage.
- `tests/test_evolution_contract_authority.py`
  - closed event vocabulary coverage;
  - SQLite authority/history foreign keys;
  - Hook command-envelope/idempotency shape;
  - checked-in versus live OpenAPI coverage.

## Reproduction commands

Use the repository virtualenv explicitly:

```bash
PYTHONPATH=/tmp/punty-electron-evolution/qa/src \
  /home/user/workspaces/workshop/projects/punty_bootstrap/.venv/bin/python \
  -m pytest -q \
  tests/test_skills.py tests/test_hooks.py \
  tests/test_evolution_skills_authority.py \
  tests/test_evolution_hooks_authority.py \
  tests/test_evolution_contract_authority.py

/home/user/workspaces/workshop/projects/punty_bootstrap/.venv/bin/ruff check \
  tests/test_evolution_skills_authority.py \
  tests/test_evolution_hooks_authority.py \
  tests/test_evolution_contract_authority.py

PYTHONPATH=/tmp/punty-electron-evolution/qa/src \
  /home/user/workspaces/workshop/projects/punty_bootstrap/.venv/bin/mypy \
  src/punty

PYTHONPATH=/tmp/punty-electron-evolution/qa/src \
  /home/user/workspaces/workshop/projects/punty_bootstrap/.venv/bin/python \
  scripts/validate-contracts.py

PYTHONPATH=/tmp/punty-electron-evolution/qa/src \
  /home/user/workspaces/workshop/projects/punty_bootstrap/.venv/bin/python \
  scripts/export-openapi.py --check
```

The last command is expected to fail at this review base until the application mounts
Skills, the Hook API contract is finalized, and the snapshot is deliberately regenerated.

## Exit criteria for a subsequent final review

1. Resolve every `EVOL-RB-*` item and convert the associated strict `xfail` into a normal
   passing regression test.
2. Compose and mount Skills plus its shared approval continuation in the live app.
3. Bind a governed structured Hook runner and wire every advertised lifecycle owner.
4. Make Hook context, patch, result, event, and approval boundaries fail closed under the
   adversarial cases above.
5. Correct and migrate SQL defaults/ownership fields without losing immutable history.
6. Regenerate OpenAPI and run the full SQLite/PostgreSQL, Ruff, strict mypy, contracts,
   secret scan, replay, Git composition, and Electron/UI gates.

Until those conditions are met, this document remains a draft finding record rather than
a security approval.
