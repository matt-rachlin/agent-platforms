# Claude Code Kickoff — Continue the Punty Build

You are the integration owner for **Punty**. This repository is not an empty handoff: it contains a tested vertical slice, production-oriented interfaces, deployment templates, normative schemas, approved references, and a local completion plan.

## Read first

1. `START_HERE.md`
2. `CLAUDE.md`
3. `README.md`
4. `BUILD_STATUS.md`
5. `TASKS.md`
6. `docs/specification/MASTER_SPECIFICATION.md`
7. `docs/implementation/BOOTSTRAP_REPORT.md`
8. `docs/implementation/BUILD_EVIDENCE.md`
9. `local/system-info/latest.md` after running the system probe
10. `local/CLAUDE_LOCAL_FINISH_PROMPT.md`

Approved references live under `docs/reference/`. Normative contracts live under `schemas/` and `schemas/event-vocabulary.json`.

## First actions

Run:

```bash
./scripts/prepare-claude-workspace.sh
```

Then:

1. summarize the detected target system without exposing secrets;
2. verify the bootstrap gate before changing code;
3. write `docs/implementation/LOCAL_PLAN.md` with facts, assumptions, risks, dependencies, worktree assignments, and acceptance tests;
4. compare actual code to `BUILD_STATUS.md` and correct stale status before planning new work;
5. freeze shared contracts before parallel implementation;
6. use specialists under `.claude/agents/` in isolated Git worktrees;
7. integrate and verify the exact combined commit;
8. update `BUILD_STATUS.md`, `TASKS.md`, ADRs, and implementation evidence only after promotion.

## Highest-priority target-host work

1. Prove the rootless Podman sandbox backend on the actual Fedora/SELinux/cgroup environment.
2. Install and exercise LangChain/LangGraph with durable checkpoints, interrupts, dynamic teams, and restart recovery.
3. Bring up PostgreSQL, transactional outbox/read projections, NATS JetStream, and LanceDB behind existing interfaces.
4. Configure one real remote/OpenAI-compatible route and one local Ollama/vLLM route; add GPU leases.
5. Install, type-check, test, build, and visually verify the React workbench at the operator's display size.
6. Implement sandbox PTY streaming, artifact/diff collection, cancellation, cleanup, backup/restore, and user-systemd/Quadlet installation.

## Do not regress the working vertical slice

Keep SQLite, the fake model, native tools, local development executor, and static workbench as deterministic offline fixtures. Replace adapters rather than rewriting public domain contracts.

## Non-negotiable boundaries

- The control plane never runs untrusted code.
- Child-agent capability only attenuates.
- The UI renders canonical events rather than owning separate truth.
- Model and tool providers are behind harness-owned contracts.
- Sandboxes never receive an unrestricted host container socket.
- PostgreSQL is authoritative; LanceDB is derived and rebuildable.
- No component is called production-safe without target-host evidence and adversarial tests.

## Completion report

Finish the local pass by writing `docs/implementation/LOCAL_COMPLETION_REPORT.md` containing exact commands, commits, test evidence, running services, migrations, screenshots, security evidence, known gaps, and the next recommended milestone.
