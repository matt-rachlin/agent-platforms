# Electron Evolution Exact-Commit Implementation Plan

Base checkpoint: `d4c45c31e93503816cae2cc85a4156c4e1ca702d`

Integration owner: the primary Codex session on `integration`. Only the integration owner edits
shared composition and promotion files, resolves conflicts, runs the full gate on the combined
commit, and records the exact promoted commit. Specialist agents never merge to `integration`
or `main`.

## Branch and linked-worktree assignments

Worktrees live outside the repository under `/tmp/punty-electron-evolution/` to prevent
recursive indexing and accidental commits. Branches use the handoff's explicit stable names.

| Assignment | Branch | Linked worktree | Owned output |
|---|---|---|---|
| Skills | `ah/evolution/skills` | `/tmp/punty-electron-evolution/skills` | `src/punty/skills/**`, Skills router/tests/examples after shared contracts land |
| Hooks | `ah/evolution/hooks` | `/tmp/punty-electron-evolution/hooks` | `src/punty/hooks/**`, Hooks router/tests/examples and LangChain adapter |
| Git workspaces | `ah/evolution/git-workspaces` | `/tmp/punty-electron-evolution/git-workspaces` | Git authority service, focused API/tests; no shared schema numbers |
| Widget runtime | `ah/evolution/widget-runtime` | `/tmp/punty-electron-evolution/widget-runtime` | shared TypeScript contracts, projection/runtime/adapter packages and Electron host boundary |
| UI integration | `ah/evolution/ui-integration` | `/tmp/punty-electron-evolution/ui-integration` | Lumen Slate workbench widgets, seven pages, Skill palette, Git strip |
| Security review | `ah/evolution/security` | `/tmp/punty-electron-evolution/security` | adversarial tests/review report only; fixes returned to owning branch or integration owner |
| QA/visual | `ah/evolution/qa` | `/tmp/punty-electron-evolution/qa` | contract/visual/a11y fixtures, drivers, evidence and defect report |
| Combined gate | `ah/integration/electron-evolution` | `/tmp/punty-electron-evolution/integration` | exact combined commit and gate evidence; operated only by integration owner |

## Exclusive shared-file ownership

The integration owner exclusively owns these collision-prone files:

- `src/punty/domain.py`, `ids.py`, `app_state.py`, `config.py`;
- `src/punty/api/app.py`, dependencies and shared command/principal plumbing;
- `src/punty/store/base.py`, `schema.sql`, SQLite/PostgreSQL adapters, projector;
- migration `0008_electron_evolution_contracts.py` and all migration numbering;
- `schemas/event-vocabulary.json`, command/event envelopes and shared schema indexes;
- `scripts/validate-contracts.py`, `scripts/export-openapi.py`, checked-in OpenAPI;
- root npm workspace/lock configuration and cross-package TypeScript configuration;
- final implementation/security/QA reports.

Specialists add new modules and focused tests. If a specialist needs a shared seam, it defines
the required interface in its report or a new isolated module; the integration owner wires it.

## Milestones and exact gates

### M0 — Audit and checkpoint

Complete when the live audit, raw evidence, baseline gate record, ownership map and all eight
worktree refs exist. No product implementation begins before this gate.

### M1 — Shared contracts/data

- Adapt and install Skill, Hook, Git policy and widget schemas.
- Add closed event kinds and correlation/version identifiers.
- Add workspace trust and durable Skill/Hook/repository/worktree/integration records.
- Generalize approval continuations and global/workspace projections.
- Add typed command envelope/principal handling and contract validation.

Gate: schemas/examples, migration upgrade/restart, event ordering/hash/replay, SQLite/PostgreSQL
adapter contract tests, OpenAPI generation, Ruff/mypy.

### M2 — Skills, Hooks and Git authority in parallel

Specialists branch from the M1 commit and implement only their owned services/routes/tests.
Each emits canonical events through the shared contract and uses durable state. Project-local
content remains inert before trust.

Gate: focused subsystem suites plus capability, trust, approval and replay tests.

### M3 — Shared widget runtime and Electron host

- Create app contracts, normalized projections, command/registry/layout runtime and migrations.
- Create browser and narrow Electron adapters against one contract suite.
- Add secure Electron main/preload with context isolation, sandbox, CSP and no generic IPC.
- Prove missing-widget recovery and registry-only replacement.

Gate: TypeScript contract tests, dependency-boundary lint, browser/Electron adapter parity,
layout migration and replacement tests.

### M4 — UI integration

Compose the workbench from registered widgets and a versioned manifest. Implement the seven
registered pages, typed Skills/Hooks/Git projections, slash palette, full-height sidebars,
eight delegated agents, managed shells, transcript filters and explicit unavailable states.

Gate: functional keyboard/mouse tests and first visual matrix pass.

### M5 — Security and QA

Security reviews malicious packages, pre-trust behavior, sandbox/patch/recursion, symlink/path,
credential, main protection, exact promotion, Electron IPC/CSP and artifact isolation. QA runs
all viewport/state/accessibility/display matrices recursively until no P0/P1/P2 defect remains.

### M6 — Exact combined integration

The integration owner records each source commit and declared merge order on
`ah/integration/electron-evolution`, resolves conflicts, runs all gates on the resulting exact
commit, obtains security/QA evidence, and only then promotes that exact commit. Branch-local
success is not completion.

## Required final commands

```text
PYTHONPATH=src .venv/bin/python scripts/validate-contracts.py
PYTHONPATH=src .venv/bin/python scripts/export-openapi.py --check
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy src/punty
.venv/bin/python -m pytest -q -m 'not live'
./scripts/smoke-test.sh
npm --prefix apps/web test -- --run
npm --prefix apps/web run check
npm --prefix apps/web run build
npm --prefix apps/electron test -- --run
npm --prefix apps/electron run check
npm --prefix apps/electron run build
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --all-targets --locked
./scripts/release-gate.sh
git diff --check
```

The full external-service gate is also required when PostgreSQL, a digest-pinned Podman worker
and configured local inference are available; unavailable external prerequisites are reported,
not simulated.
