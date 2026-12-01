# Claude Code Instructions — Punty

You are working in the implementation workspace for Punty. The repository contains a tested demo vertical slice plus production-oriented interfaces and local deployment templates.

## Source of truth order

1. `schemas/` and `schemas/event-vocabulary.json`
2. `docs/specification/MASTER_SPECIFICATION.md`
3. accepted decisions in `docs/DECISIONS.md` and `docs/specification/13_ADRS.md`
4. implementation contracts in `src/punty/`
5. approved UI reference `docs/reference/frontend_mockup_v04.html`
6. this file and the current milestone brief

Do not silently change a schema, event kind, ID meaning, trust boundary, or accepted ADR. Propose an ADR and migration first.

## Architectural invariants

- The control plane owns authority, IDs, policy, lifecycle, registries, scheduling, canonical events, and projections.
- LangChain and LangGraph are runtime frameworks behind harness-owned contracts.
- Agent definitions are declarative and versioned. Runtime agents are distinct instances with lineage.
- Child capability is an intersection/attenuation. No agent can create authority it does not possess.
- The API UI transcript is a projection of canonical events.
- Tool calls cross registry validation, policy preflight, approval, an execution envelope, and a worker boundary.
- The control-plane service never runs untrusted code and never receives an unrestricted container socket.
- PostgreSQL is authoritative in the target adapter. LanceDB is derived and rebuildable. Artifacts are immutable and hashed.
- Every state mutation, model call, tool call, approval, execution, message, file/artifact promotion, and failure emits correlated events.
- Demo shortcuts stay available for offline tests. Replace adapters; do not delete working demo seams.

## Required workflow

1. Read `BUILD_STATUS.md`, `TASKS.md`, and the relevant specification.
2. Run `make test-backend` before modifications.
3. Write or update a milestone brief in `docs/implementation/`.
4. Freeze shared contracts before parallel work.
5. Assign independent work to specialist agents under `.claude/agents/` in isolated Git worktrees.
6. Each branch must include tests and evidence.
7. Integration owns conflict resolution and runs the exact combined commit through `make check`.
8. Record local facts in `local/system-info/`; never commit secrets.
9. Update `BUILD_STATUS.md` and `docs/implementation/IMPLEMENTATION_LOG.md` after promotion.

## Immediate local entry point

Run:

```bash
./scripts/collect-system-info.sh
```

Then use `.claude/commands/local-finish.md` or paste `local/CLAUDE_LOCAL_FINISH_PROMPT.md`.

## Quality bar

Do not claim a component is production-safe because its interface exists. Distinguish:

- implemented and tested here;
- implemented but not target-host validated;
- specified only;
- blocked on operator/system decision.
