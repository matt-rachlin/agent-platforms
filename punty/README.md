# Punty

> New operator: begin with [`START_HERE.md`](START_HERE.md).

A local-first multi-agent operating environment built around Python, FastAPI, LangChain, LangGraph, an Electron desktop workbench, multiple model providers, governed tools, and isolated execution workers.

This repository is both a working application and an offline-capable development workspace.
The same domain contracts run against a zero-service SQLite profile or the integrated
PostgreSQL, NATS JetStream, LanceDB, LangGraph, and rootless Podman stack.

## What is already implemented

- FastAPI application and versioned `/api/v1` endpoints.
- SQLite-backed offline development plus PostgreSQL authority storage, migrations,
  transactional outbox/projectors, and durable LangGraph checkpoints.
- Server-Sent Events with reconnect support.
- Conversational `discuss`, `plan`, `review`, and `execute` turns with server-enforced
  side-effect boundaries, exact-model selection between turns, durable history, and direct
  addressing of any live agent in the run.
- Durable one-time, interval, and IANA-timezone daily schedules. Each occurrence creates a
  separately budgeted run pinned to the chosen agent definition and optional exact model;
  schedules can be paused, resumed, run immediately, or archived without deleting history.
- Declarative agent registry and Agent Factory with structured create/edit/clone/retire,
  active-agent selection, model profiles, and least-privilege capability attenuation.
- Model Gateway with Ollama local/cloud, OpenRouter, generic OpenAI-compatible endpoints,
  OpenAI, Anthropic, Google Gemini, and Amazon Bedrock adapters. The Models screen owns
  discovery, route registration, health, capabilities, and exact run selection.
- Per-message reasoning controls use only provider-native settings advertised by the exact
  model route. Automatic uses the provider default; unsupported levels are rejected rather
  than simulated with prompt text, and signed provider continuation state stays on one route.
- Governed model tool loop that exposes only registered tools allowed by the active agent's
  grants and interaction mode, then executes through policy preflight and the Tool Broker.
- Native tools, normalized execution records, a development-only local executor, and a
  hardened rootless Podman backend with approval interrupts where policy requires them; live
  readiness is reported for the current host and configured worker image.
- Safe rooted file editing, content-addressed artifacts, automatic fenced-content capture,
  sandboxed HTML previews, and host-rendered interactive widgets whose submitted state is
  recorded and returned to the active agent.
- Managed workspace administration with reversible archive/restore, binary upload/download,
  safe ZIP export, and explicit separation between each agent's isolated files and shared
  workspace files. Agents publish bounded regular files through the governed promotion tool.
- Context manifests plus reviewed durable memory: only accepted, authorized memories enter
  model context; the authority database remains canonical and LanceDB is an optional
  retrieval index.
- An Electron desktop workbench built on shared TypeScript contracts, widget runtime, and
  projection store. It is a thin, security-bounded client: it starts no backend and exposes
  no filesystem, Git, shell, process, or credential API to its renderer. The zero-build
  browser workbench remains for bare installations.
- Backend and frontend regression suites, schema/example validation, secret scanning, Ruff,
  strict mypy, TypeScript checks, production builds, and browser-level desktop/mobile checks.
- Podman/Compose and Quadlet templates.
- Local hardware/runtime discovery and `punty doctor` scripts.
- Claude Code specialist agents, commands, milestone briefs, and exact next-work instructions.

## Quick start: zero external services

Requires Python 3.12+ and the Python packages listed in `pyproject.toml`.

```bash
cp .env.example .env
make operator-token
make dev-api
```

Open `http://127.0.0.1:8000` for the zero-build browser workbench. The primary operator UI is
the Electron workbench: install it with `make workbench-install` and launch
`punty-workbench`, or run it from source with `make dev-workbench`.

Paste the token printed by `make operator-token` into the unlock screen. The browser exchanges
it for an HttpOnly, SameSite session; state-changing requests also require a per-session CSRF
token. CLI clients may send the same operator token as `Authorization: Bearer ...`. The default
generated token is stored at `PUNTY_DATA_DIR/operator-token` with mode 0600 and is never
returned by an API. A non-loopback bind requires an explicit `PUNTY_OPERATOR_TOKEN` and an
HTTPS `PUNTY_PUBLIC_BASE_URL`.

The example offline profile uses SQLite and the deterministic fake provider. It does **not**
require PostgreSQL, NATS, LanceDB, Podman, or provider credentials. The catalog contains 189
tools: 94 harness-owned native tools and 95 connection-backed integration tools. The 10
agent-facing native tools that execute code, inspect containers, or parse hostile media stay
disabled until the hardened Podman worker is enabled; the internal Hook runner is broker-only,
agent-to-primary `workspace.promote` is unavailable, and seven explicit developer process tools
additionally require `PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION=true` and are never default-granted.
None fall back to the API host. Disable the fake provider and register a real route in Models
for live inference.

## Operator workflows

- **Models:** provider credentials remain server environment variables. Use Models to browse
  provider catalogs, register routes, inspect discovered capabilities, test health, and select
  an exact model between turns. A reasoning selector appears only for an exact route that
  advertises a native control. Health distinguishes public catalog reachability from
  authenticated invocation readiness; for example, OpenRouter discovery can work without a
  key while inference remains unavailable.
- **Workspaces and files:** active workspaces accept text edits and raw binary uploads up to
  100 MiB. Archived workspaces are read-only but remain downloadable as individual files or a
  ZIP and can be restored. Agents never publish directly into the authoritative primary Git
  worktree: `workspace.promote` is unavailable to agents, and changes flow through a linked
  worktree commit, exact integration commit, verification, and operator/integration-owner
  promotion. `.git` is reserved from all agent-facing workspace paths. Workspace roots default
  to `PUNTY_WORKSPACE_ROOT`; existing project parents must be explicitly added to
  `PUNTY_WORKSPACE_ALLOWED_ROOTS`. Resolved roots outside that boundary—including old database
  rows and symlink escapes—are rejected before listing, download, ZIP, or agent use.
- **Tasks and delegation:** UI and agent-created tasks share the durable task board and
  canonical lifecycle events. Plan/review turns can inspect the board through the read-only
  `task.list` tool; execute turns can create/update tasks. During a root execute turn, strict
  `agent.spawn` calls create real least-authority leaf instances through the Agent Factory.
  Same-round children run within the parent's parallel limit, and their completed results
  return as tool messages before supervisor synthesis. Model prose is never treated as proof
  that a child was created. This slice restricts children to no network and at most workspace
  writes; an unexpected approval boundary fails explicitly and must be retried from a new
  operator turn.
- **Schedules:** create one-time, bounded interval, or timezone-aware daily automations in the
  Scheduler view. Archived or currently untrusted workspaces and retired agent definitions
  cannot claim, materialize, or dispatch schedules.
- **Tools and integrations:** Tools manages the native catalog, persistent installable packs,
  encrypted write-only connection secrets, provider route presets, MCP servers, exact agent
  grants, dry-run validation, approvals, and invocation history. Connection IDs, read/write/
  delete authority, provider-operation scopes, network hosts/ports, agent grants, and provider
  credentials are enforced as independent ceilings. Catalog presence does not claim readiness:
  a connector remains unavailable until its reviewed route, credential, health, and grants are
  all configured.
  The built-in packs span workspace/archive, Git/code/test, research/browser/evidence,
  artifacts/widgets, memory/context, orchestration/schedules, data/spreadsheets/charts,
  business and personal productivity, media, and governed operations. External writes are
  approval-gated. Once execution has started, an expired/crashed write is marked indeterminate
  and is never automatically repeated; the platform does not claim strict exactly-once effects.

The interactive API documentation is available at `http://127.0.0.1:8000/docs`. The checked-in
snapshot is [`docs/implementation/openapi.json`](docs/implementation/openapi.json) and can be
regenerated with `make openapi`.

## Full local stack

On the target Fedora machine:

```bash
./scripts/collect-system-info.sh
./scripts/bootstrap-local.sh
```

Then deploy. `docs/implementation/DEPLOYMENT_RUNBOOK.md` is the procedure and explains which
of the two control-plane profiles to pick:

```bash
make db-up nats-up migrate worker-image   # backing services and the pinned worker
make release-gate-full                    # requires PostgreSQL, the worker digest, and local inference
make service-install                      # native host profile: full capability, drives the Podman worker
make workbench-install                    # package and install the Electron workbench client
```

The Compose topology in `deploy/compose.yaml` remains available for hosts that have a Compose
provider installed. The audited Fedora host uses Podman/Quadlet and has none, so
`podman compose` fails there; use the native host or Quadlet profile instead.

The system probe identifies the installed container runtime, SELinux state, NVIDIA stack,
available ports, GPU resources, and user-systemd capabilities. Add provider credentials only
through the server environment; the UI never returns stored secret values.

Custom tool connections store credential values only as AES-256-GCM ciphertext. In production,
set `PUNTY_TOOL_SECRET_KEY` to URL-safe base64 for 32 random bytes and back it up securely; if
unset, a mode-0600 key is generated in the data directory. Stdio MCP servers are disabled unless
their exact absolute executable is listed in `PUNTY_MCP_STDIO_EXECUTABLES`. That allowlist is a
host-code trust decision, while HTTP connectors remain constrained to explicit host and port
allowlists with redirects, private-address egress, and DNS rebinding denied by default.

## Repository guide

- `src/punty/` — backend domain and services.
- `apps/electron/` — Electron workbench host (thin client boundary).
- `packages/` — shared contracts, design tokens, widget runtime, projection store, widgets.
- `apps/static-demo/` — zero-build functional workbench served by FastAPI.
- `schemas/` — normative JSON contracts and closed event vocabulary.
- `examples/` — agent, team, tool, model, and policy examples.
- `deploy/` — container, Compose, and Quadlet templates; `systemd/` native-host API unit;
  `desktop/` and `electron/` client packaging.
- `docs/` — architecture, implementation status, threat model, and imported handoff specification.
- `.claude/` — specialist agents and orchestration commands.
- `local/` — local-machine discovery and completion instructions.

## Build status

See `BUILD_STATUS.md` for the implemented boundary. PostgreSQL, NATS JetStream, LanceDB,
Ollama/Ollama Cloud inference, and the hardened Podman worker have production adapters, but
their live health still depends on the operator's services, credentials, images, and host.

## Architectural rule

LangChain constructs interoperable agent loops. LangGraph executes stateful workflows. The harness owns definitions, identity, policy, dynamic team creation, capability grants, workspaces, execution authority, canonical events, and provenance.
