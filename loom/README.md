# Loom — Slices 0-3: backbone + one watchable worker + steering + the CC seam

Event-sourced spine for the lab agent platform (codename **Loom**). An agent run
is an **append-only log of immutable event facts** that is the single source of
truth; all live state is a deterministic projection of that log. Build order per
the platform context package
(`~/docs/research/lab-platform/2026-07-10-platform-context-package.md`, §8):

- **Slice 0** — the event backbone: schema + Postgres store + Valkey fan-out + CLI.
- **Slice 1** — one event-sourced worker, watchable live in the TUI + replayable.
- **Slice 2** — commands + steering (the human seam): a CQRS command channel +
  handler (ADR-064), pause / resume / inject / interrupt, and a confirmation gate
  that blocks a tool until an explicit approve. Steering never writes the log —
  it publishes commands; the handler is the only writer of command-derived facts.
- **Slice 3** — the external-controller seam (ADR-064 §3): the control surface is
  exposed as an **MCP server** so Claude Code sockets in with a transport it
  speaks natively. A controller is *just another command publisher* on the same
  `loom:commands` channel — privileged only in policy, never in transport.

Nothing here commits to the orchestrator design (built last, gated on EXP-072).

## Architecture (context-package §2–3)

- **Truth** → Postgres `events` table, `(run_id, seq)` PK, append-only.
- **Live fan-out** → Valkey Stream `loom:events:<run_id>` (`XADD`/`XREAD BLOCK`),
  never authoritative — the event is committed to Postgres **before** it is
  published, so a dropped bus message can never lose a fact.
- **Projection** → `project(run_id) → RunState`, pure and deterministic.

## Layout

```
src/loom/
  events.py   Event model (frozen) + EventType + typed discriminated-union payloads
  store.py    Postgres EventStore: append_event / replay / project + RunState
  bus.py      Valkey Bus: event fan-out (XADD/XREAD) + command channel (publish_raw/read_raw)
  commands.py CQRS control plane: Command envelope, channel, CommandHandler, Steering
  worker.py   run_worker chat loop (steering yield points) + resume_run + tools
  registry.py name → AgentSpec facade
  tui.py      watch TUI: activity stream + state pane + steering keybindings + banner
  control_server.py  Slice-3 MCP control surface: observe tools + steer (ControlSurface + FastMCP)
  job.py      labjobs shim (real lab.platform.labjobs.Job if importable, else no-op)
  cli.py      typer CLI: demo / tail / init-db / run / watch / steer / serve-control / demo-worker
tests/        round-trip, projection, content-addressing, bus, worker, steering, TUI, control server
```

## Steering (Slice 2, ADR-064)

Two channels: the event log (observe) and a single-consumer command stream
`loom:commands:<run_id>` (control). A `Command {id, run_id, source(human|
controller), kind(pause|resume|inject|interrupt|approve|deny|query), priority,
payload, ts}` is published by any controller and drained by the worker, which
runs it through the `CommandHandler` — the **only** writer of command-derived
facts. The worker drains at two loop yield points (each turn boundary + each
tool-call boundary): pause parks the worker idle until resume; inject is flushed
into the conversation before the next model call, attributed to its source;
interrupt returns the partial state after a terminal `RunErrored`. A
confirmation-gated tool (`shell_exec` by default) emits `ConfirmationRequested`
and blocks until an explicit `approve`/`deny` — **an inject can never approve
it**, and the `dispatch_tool` authz check still runs after approval. The event
log *is* the checkpoint; `resume_run` rebuilds state from it and continues.

```bash
uv run loom run shell --stub                     # start a steerable run (blocks on the gate)
uv run loom steer <run_id> approve               # let the gated tool proceed
uv run loom steer <run_id> pause                 # / resume / interrupt
uv run loom steer <run_id> inject -m "focus on X"
uv run loom watch <run_id>                        # TUI: p/r/i/x/a/d keybindings publish commands
```

## Slice 3 — external control (Claude Code as an MCP client)

ADR-064 §3 settled the external-controller transport: **expose the control
surface as an MCP server** so Claude Code attaches with a protocol it already
speaks. The four-way seam is now realized — one event+command protocol, four
parties, none privileged in transport:

```
worker ──emits fact events──▶ loom:events:<run_id> ──┬──▶ human TUI  (subscribe/tail)
                                                     └──▶ Claude Code (run_events/run_state)

human TUI ──┐                                        ┌──▶ CommandHandler ──▶ fact events
            ├─ publish Command ▶ loom:commands:<run> ┤    (the ONLY writer)
Claude Code ┘  (steer, source=controller)            └──▶ worker drains at yield points
```

An external controller is **just another command publisher** (Slice-2
`publish_command`). `ControlSurface.steer(run_id, kind, message?)` builds a
`Command(source="controller", …)` and drops it on the *same* command channel the
TUI uses; from there the flow is byte-for-byte the human path — the worker drains
it, the `CommandHandler` validates it, and only then appends the fact event(s).

**Tools** (`src/loom/control_server.py`):

| Tool | Posture | What |
|---|---|---|
| `list_runs(limit)` | observe | recent runs + coarse status (newest first) |
| `run_state(run_id)` | observe | the projection: status, turns, last action/observation, `awaiting_confirmation` |
| `run_events(run_id, since_seq)` | observe | events after a seq — replay/backfill for an attaching controller |
| `pending_confirmation(run_id)` | observe | the prompt blocking the run, if any |
| `steer(run_id, kind, message?)` | **control** | publish a controller command; `kind ∈ {pause,resume,inject,interrupt,approve,deny}` |

**The load-bearing guarantee (ADR-064 §6) — gate, not bypass.** `steer` has no
privileged write path. A controller `inject` becomes a `MessageEmitted` (untrusted
context) and **cannot** resolve a pending confirmation; only an explicit
`approve` can, and the worker's `dispatch_tool` authz check still runs *after* the
approval. The confirmation and authz gates are downstream of injection and run
identically whether the command's `source` is `human` or `controller`. A
controller that can inject prompts does **not** thereby inherit tool/spend
authority. (Test: `tests/test_control_server.py::test_controller_inject_cannot_approve_only_approve_runs_tool`.)

**Run it:**

```bash
uv run loom serve-control                       # stdio MCP server (a local Claude Code launches this)
uv run loom serve-control --transport http --port 8765   # streamable-HTTP on 127.0.0.1:8765/mcp
```

**Register with Claude Code** — drop a `.mcp.json` (project-local or via
`claude mcp add`) so `claude` can attach and call the tools:

```json
{
  "mcpServers": {
    "loom-control": {
      "command": "uv",
      "args": ["run", "--directory", "/home/user/code/experimental/loom", "loom", "serve-control"]
    }
  }
}
```

Then from Claude Code: `list_runs` to see live runs, `run_events` to backfill one,
`steer(run_id, "pause")` / `"approve"` to control it — alongside the human TUI
watching the same run.

**Auth (this slice, minimal).** The server binds **loopback only** — stdio (a
local CC subprocess) or `127.0.0.1` for HTTP. The observe-token vs control-token
split and mTLS-over-Tailscale (certs at
`/data/lab/services/host.example.ts.net.{crt,key}`) are the **remote-controller
hardening deferred to Slice 6**. The steer path's safety does not rest on
transport trust — it rests on the command going through the same authz +
confirmation gates as a human command.

## Mode-B — headless pipeline containers (ADR-065)

A pipeline is a named, versioned agentic workflow (decompose → fan-out →
synthesize) that runs headless: JSON job on stdin → JSON result on stdout +
artifacts. It runs on the **same** event backbone, so a containerized batch job
is watchable in `loom dashboard` on the host while it executes — a batch job is a
Loom run with a different front door.

```bash
loom pipeline list                                   # registered pipelines
echo '{"question":"...","n_subdomains":2}' | loom pipeline run context-package-gen --stub
loom pipeline build                                  # build runtime + per-pipeline image
echo '{"question":"...","n_subdomains":2}' | loom pipeline run-container > result.json
```

The container packaging (base `loom-runtime` + per-pipeline images, secret
injection, the container→host event-store unification, governance, and the
networking constraints on this box) is documented in
[`containers/README.md`](containers/README.md).

## Config

- `LOOM_PG_DSN` — Postgres DSN (default `postgresql:///loom`).
- `LOOM_REDIS_URL` — Valkey URL (default `redis://127.0.0.1:6379/0`).
- `LAB_VALKEY_PASSWORD` / `LAB_VALKEY_PASSWORD_FILE` — spliced in only for a
  non-local host (host-scoped, matches the lab labjobs rule).

## Quickstart

```bash
uv sync
createdb loom            # or set LOOM_PG_DSN to an existing db
uv run loom init-db
uv run loom demo         # append 3 events → replay + projection
uv run loom tail <run_id>
just check               # ruff + ruff format --check + mypy --strict + pytest
```

## Event model

`Event { id(ULID), run_id, seq(gap-free per run), type, source, caused_by,
request_hash, timestamp, payload }` — frozen. `seq` is assigned by the store at
append time. LLM/tool request events are content-addressed: `request_hash` is
the SHA-256 of the canonical payload so a replay can serve a cached response.
Core types: `RunStarted/Finished/Paused/Resumed/Errored`, `MessageEmitted`, the
`ActionProposed→ActionExecuted→ObservationReceived` triad,
`LLMRequested/Responded`, `ToolRequested/Responded`,
`ConfirmationRequested/Resolved`.

## Deviations from the context package

- Added a nullable `request_hash text` column to the `events` table (the §3
  column list did not name it). The context package makes `request_hash` a
  first-class field of the Event; a dedicated column keeps the store round-trip
  faithful rather than smuggling it inside `payload`.
- **Slice 2**: the confirmation gate engages only on a *steered* run (one with a
  `Steering` channel). An unattended `run_worker` (no steering) has no controller
  to approve, so a gated tool runs as in Slice 1 — the ADR-013 authz check in
  `dispatch_tool` is unconditional and unaffected; only the human-approval gate
  is conditional on there being a human channel. This keeps the Slice-1 contract
  intact while making every real Slice-2 run (CLI/TUI wire steering) gated.
- **Slice 2**: no separate Postgres checkpoint table — the event log *is* the
  checkpoint (context-package §3). `resume_run` replays the log, rebuilds the
  conversation, and continues; the plan's "Postgres checkpoint keyed by run_id"
  is satisfied by the existing `events(run_id, seq)` table.
- **Slice 3**: OPEN-3 settled — the control surface is an **MCP server** (via
  `mcp`'s `FastMCP`), the plan's default; the mTLS-over-Tailscale fallback is
  noted but deferred to Slice-6 hardening, not built. `steer` excludes `query`
  (a valid `CommandKind` but a *read* verb) from the controller write allowlist —
  read intent is served by the dedicated observe tools, keeping `steer` strictly
  the write path. The observe tools read the **durable Postgres log**, not the
  live bus, so an attaching controller's backfill can never miss a committed fact
  (the bus stays live-view-only, ADR-057). Multi-controller arbitration (priority
  ordering, the advisory TTL'd lock; R18) is left to a later pass — the
  single-writer command stream already gives the total ordering it builds on, and
  the load-bearing R19 gate-not-bypass rule is fully realized and tested here.
