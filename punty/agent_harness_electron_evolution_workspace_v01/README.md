# Agent Harness — Electron Evolution Workspace Handoff

This package extends the current Agent Harness build with four foundations required for a long-lived product:

1. **Skills** — versioned procedure modules exposed through `/` commands.
2. **Lifecycle hooks** — first-class, policy-controlled platform hooks rather than framework-only callbacks.
3. **Git-native workspaces** — every workspace is a local private Git repository with branches and linked worktrees for agent isolation.
4. **Hierarchical widgets** — every Electron workbench surface is a registered, replaceable widget behind stable contracts.

It also contains an updated interactive prototype with:

- a dedicated Skills tab;
- a dedicated Hooks tab;
- slash-skill command palette;
- explicit linked-worktree/private-remote state;
- sidebars that consume the full application height at 2048×1152, 1600×900 and 1380×800;
- seven configuration pages: Tools, KB, Skills, Agents, Hooks, Cron and Conf.

## Start here

1. Read `CODEX_CONTINUATION_PROMPT.md`.
2. Read `docs/00_CURRENT_POSTURE_AUDIT.md`.
3. Read the three subsystem specifications:
   - `docs/01_SKILLS_SUBSYSTEM_SPEC.md`
   - `docs/02_HOOKS_SUBSYSTEM_SPEC.md`
   - `docs/03_GIT_WORKSPACE_WORKTREE_SPEC.md`
4. Read `docs/04_MODULAR_WIDGET_ARCHITECTURE.md`.
5. Inspect `reference/prototype/agent_harness_evolution_workbench_v02.html` and its screenshots.
6. Run `scripts/audit-live-repo.sh` from the current repository and update `docs/implementation/ELECTRON_EVOLUTION_LIVE_AUDIT.md` before implementation.

## Important baseline caveat

The audit in this package was performed against the last packaged bootstrap snapshot, not the still-running Codex working tree. The live repository is authoritative. Codex must determine which gaps have already been closed and must not duplicate working services.

## Implementation principle

Skills, hooks, Git operations and widgets are platform contracts, not one-off UI features. Build each as a versioned registry/service with schemas, APIs, canonical events, tests, migrations and replaceable adapters.
