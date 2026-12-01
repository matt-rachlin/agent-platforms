# 00 — Current Posture Audit

## Scope

This audit is based on the packaged Agent Harness bootstrap snapshot at the time this handoff was created. The still-running Codex repository may contain additional work. Codex must repeat this audit against the live tree before implementation.

## Summary

| Domain | Specification posture | Baseline implementation posture | Gap |
|---|---|---|---|
| Skills | Mentioned as skills/procedure modules, reusable packages and slash commands | No Skill Registry, model, schema, API, events or UI | First-class subsystem required |
| Hooks | LangChain middleware/callback hooks and generic “policy hooks” are mentioned | No Harness Hook Registry, stable lifecycle vocabulary, runner, trust model, API or event types | First-class platform hook system required |
| Git worktrees | Strong conceptual posture: isolated worktrees, integration owner, exact promotion gate | Agent definitions request isolated worktrees; workspace manager is path-safe; native Git support is essentially `git.diff` | Repository initialization, branch/worktree lifecycle, Git broker and promotion implementation required |
| Widget modularity | Prior design documents call for replaceable panes | Current web UI is componentized but no versioned widget registry/layout tree/plugin boundary is visible in the baseline | Electron widget platform required |

## Evidence from the baseline snapshot

### Skills

Found only specification references such as:

- `docs/specification/03_AGENT_SYSTEM_SPECIFICATION.md` — `skills/procedure modules`;
- `docs/specification/07_CONTEXT_MEMORY_DATA.md` — skills and playbooks as procedural memory;
- `docs/specification/15_PRODUCT_BACKLOG.md` — reusable skill packages;
- `docs/specification/02_FRONTEND_SPECIFICATION.md` — slash commands.

No `skills` service/module, database table, schema, event kind, API route or production UI implementation was found.

### Hooks

Found:

- generic LangChain middleware language;
- framework callback hooks in architecture documents;
- one Claude specialist prompt mentioning policy hooks;
- FastAPI CORS middleware.

No platform hook definition, registry, runner, lifecycle point taxonomy, trust model, timeout/failure semantics, API or canonical event implementation was found.

### Git

Positive foundations:

- implementation agents specify `mode: isolated_worktree`;
- policy examples allow writes under `worktrees`;
- specs require one worktree per specialist, a dedicated integration branch and an exact promotion gate;
- execution envelopes include `worktree_ref`;
- the build playbook already understands worktrees and integration ownership.

Missing implementation:

- workspace creation does not appear to initialize/import a Git repository;
- no Git repository manager or branch/worktree lifecycle service was found;
- native tool coverage is limited primarily to `git.diff`;
- no private remote creation/binding workflow was found;
- no exact-commit integration/promotion service was found in the baseline application code.

## Required live audit output

Codex must update this document with:

- exact live paths;
- implemented versus missing contracts;
- current migrations and event kinds;
- compatibility constraints;
- migration plan;
- worktree assignments for the build.
