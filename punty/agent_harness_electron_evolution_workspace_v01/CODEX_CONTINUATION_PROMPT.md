# Codex Continuation Prompt — Skills, Hooks, Git Workspaces, and Modular Electron Widgets

Continue in the current Agent Harness repository and active Codex session.

A handoff package named `agent_harness_electron_evolution_workspace_v01` has been supplied. Treat the current live repository as authoritative and the packaged audit as a baseline snapshot only.

## Read first

Read these files completely:

1. `README.md`
2. `docs/00_CURRENT_POSTURE_AUDIT.md`
3. `docs/01_SKILLS_SUBSYSTEM_SPEC.md`
4. `docs/02_HOOKS_SUBSYSTEM_SPEC.md`
5. `docs/03_GIT_WORKSPACE_WORKTREE_SPEC.md`
6. `docs/04_MODULAR_WIDGET_ARCHITECTURE.md`
7. `docs/05_API_EVENT_DATA_CONTRACTS.md`
8. `docs/06_IMPLEMENTATION_PLAN.md`
9. `docs/07_ACCEPTANCE_TESTS.md`
10. `docs/08_RECURSIVE_VISUAL_QA.md`
11. `docs/09_SECURITY_AND_TRUST.md`
12. `reference/prototype/agent_harness_evolution_workbench_v02.html`

Inspect the screenshots under `reference/prototype/`.

## Before coding

1. Record the exact branch, commit and dirty state.
2. Create a checkpoint commit or protected backup branch before changing architecture.
3. Run all current tests and verification commands.
4. Run `scripts/audit-live-repo.sh` from the live repository.
5. Produce `docs/implementation/ELECTRON_EVOLUTION_LIVE_AUDIT.md` that compares the live code to every requirement in the four subsystem specifications.
6. Inspect the live OpenAPI, event vocabulary, schemas, DB migrations, frontend package structure and Electron status.
7. Update the implementation plan with exact file ownership and worktree assignments.

Do not start by making a large UI component. Contracts and registries come first.

## Required architecture decisions

### Skills

Build Skills as a first-class versioned subsystem. A skill is a reusable procedure invoked through a `/command`; it is not an agent and it never grants capabilities. Implement the registry, compiler, command resolver, invocation service, schemas, API, canonical events, tests and Skills UI.

### Hooks

Build a first-class Harness hook system. Do not confuse it with only LangChain middleware. The platform hook registry owns stable lifecycle points across workspace trust, commands, runs, agents, context, models, tools, processes, memory, artifacts, approvals and Git integration. Add a LangChain middleware adapter behind the Harness contracts.

Project-local hooks must not be loaded or executed before workspace trust. Untrusted executable hooks run through the Tool Broker and sandbox, not in the control-plane process.

### Git workspaces

Every workspace must be a local Git repository. Local-only is the default private posture. Remote creation is explicit and private by default. Reserve the main worktree for the operator/integrator. Give each writable agent a linked worktree and branch. Agents never merge directly to main. Integration and promotion operate on an exact combined commit with evidence.

### Electron widgets

Build the frontend as a hierarchical widget system. The shell renders a versioned layout tree and resolves widget IDs through registries. Widgets consume typed projections and dispatch typed commands; they do not call HTTP/SSE/IPC directly. Configuration pages, transcript renderers, artifact renderers and command/skill palettes are also registries.

Every major pane in the prototype must be replaceable without rewriting the workbench shell.

## Visual implementation

Use the updated prototype as the visual and interaction baseline. Preserve the current Lumen Slate direction unless the operator explicitly changes it.

The implementation must:

- use the complete vertical space in both sidebars;
- show eight delegated agents at the primary target size and scroll beyond that;
- provide Tools, KB, Skills, Agents, Hooks, Cron and Conf tabs;
- provide the `/ Skill` command palette;
- show linked worktrees, branch, integration branch and private-remote posture;
- preserve Primary Agent versus Delegated Agent vocabulary;
- preserve managed-shell tracking and transcript message filters.

## Multi-agent build

Create isolated branches and worktrees for at least:

- Skills subsystem;
- Hooks subsystem;
- Git workspace/worktree subsystem;
- Electron widget framework;
- UI integration;
- security review;
- QA and visual regression.

Use one integration owner. Run the exact combined commit through the full gate. Do not claim completion based on branches passing separately.

## Completion standard

The work is complete only when:

- all new schemas validate;
- Skills commands resolve, invoke, emit events and appear in the UI;
- Hook ordering, trust, failure policy and sandbox behavior are tested;
- new workspaces initialize as Git repositories;
- writable agent instances receive linked worktrees and branches;
- integration/promotion is exact-commit and main is protected from agent writes;
- the Electron shell is composed from registered widgets and a versioned layout manifest;
- the prototype’s seven configuration tabs and sidebars are implemented with real data or explicit unavailable states;
- visual QA passes every target viewport after repeated render/inspect/fix cycles;
- security review signs off;
- the final report records exact commits, commands, evidence and unfinished local-only work.

Begin with the live-repository audit.
