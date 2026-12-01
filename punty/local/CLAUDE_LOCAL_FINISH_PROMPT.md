# Claude Code Local Completion Prompt

You are completing Punty on the operator's actual Fedora/Wayland workstation.

## Read first

1. `CLAUDE.md`
2. `README.md`
3. `BUILD_STATUS.md`
4. `docs/specification/MASTER_SPECIFICATION.md`
5. `docs/LOCAL_COMPLETION_SCOPE.md`
6. `local/system-info/latest.md`
7. `local/LOCAL_ACCEPTANCE_CHECKLIST.md`

## Mission

Take the existing functional vertical slice to the strongest locally validated implementation possible. Preserve the domain contracts, closed event vocabulary, ID system, authority/execution separation, approved frontend design, and adapter boundaries.

## Required workflow

1. Summarize the detected system without exposing secrets.
2. Create `docs/implementation/LOCAL_PLAN.md` with facts, assumptions, risks, dependency graph, and worktree assignments.
3. Verify current compatible Python and npm versions from primary package sources; generate lockfiles.
4. Run the existing backend tests and static demo before modifying code.
5. Use the specialist agents under `.claude/agents/` in isolated worktrees.
6. Freeze shared contracts before parallel implementation.
7. Integrate through the exact combined commit and run the full gate before promotion.
8. Record every local-only decision in an ADR.

## Highest-priority local work

- Build and prove the rootless Podman execution backend, including SELinux, mounts, non-root UID, cgroups, PID limits, egress default deny, timeout/cancellation, artifact capture, and cleanup.
- Bring up PostgreSQL, NATS JetStream, and LanceDB with persistent volumes; replace demo adapters without changing service interfaces.
- Install and verify current LangChain/LangGraph; implement the root graph, checkpoint persistence, interrupts, dynamic agents, and restart recovery.
- Configure at least one real OpenAI-compatible/cloud route and one local Ollama/vLLM route. Keep credentials outside files, browser state, prompts, and logs.
- Detect GPU resources and implement a local inference resource lease that prevents overcommit.
- Install/build the React app, compare it to `docs/reference/frontend_mockup_v04.html`, and run visual tests at the actual display resolution.
- Implement the PTY WebSocket against a sandbox process.
- Validate Quadlet/user-systemd startup, health checks, migrations, backup/restore, and clean shutdown.

## Do not

- grant the control plane direct unrestricted Podman/Docker authority;
- replace the event journal with UI state;
- add Redis without a measured need;
- silently broaden child-agent capabilities;
- make LanceDB authoritative;
- claim sandbox safety without adversarial tests;
- delete the demo adapters; keep them for tests and offline development.

Finish by producing `docs/implementation/LOCAL_COMPLETION_REPORT.md` with what is running, exact commands, test evidence, known gaps, and the next recommended milestone.
