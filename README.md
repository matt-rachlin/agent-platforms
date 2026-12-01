# agent-platforms

Three attempts at the same problem: a system that runs several AI agents on your own machine, lets you watch and steer them, and keeps a record you can trust. Each is a complete codebase from a different point in 2026. They are kept side by side because the differences between them are the interesting part.

| Project | What it is | Language | Licence | Assembled from |
|---|---|---|---|---|
| [claw](claw/) | A local-first multi-agent system: router, tool registry, Ollama client, memory, with CLI, desktop, Telegram and API front ends | Python | MIT | `claw` at `96a9a109` |
| [loom](loom/) | An event-sourced spine for agent runs: an append-only log as the single source of truth, live projections, steering commands and a confirmation gate | Python | MIT | `loom`, a scrubbed export of its final state |
| [punty](punty/) | A multi-agent operating environment: control plane, runtime, governed tools, isolated workers and a desktop workbench | Python, Rust, TypeScript | Apache-2.0 | `punty`, a scrubbed export of its final state |

## How they differ

| | claw | loom | punty |
|---|---|---|---|
| Centre of the design | A router that resolves a request to an agent and runs it with tools | An append-only event log; every live view is a projection of it | Domain contracts that run on either a zero-service profile or a full service stack |
| State | PostgreSQL and Redis | PostgreSQL log with Valkey fan-out | SQLite, or PostgreSQL with NATS JetStream and LanceDB |
| Human control | Interfaces: CLI, desktop, Telegram, API | Steering commands (pause, resume, inject, interrupt) and a gate that blocks a tool until approved | Governed tools and isolated execution workers, with a desktop workbench |
| Agent framework | Its own runner | Its own worker | LangChain and LangGraph |

The table is drawn from each project's own README. What each attempt taught, and why the next one started, is the author's to write:

> TODO (Matt): a paragraph per project on what it got right, what it got wrong, and what carried forward.

`loom` depends on packages from [agent-lab](https://github.com/matt-rachlin/agent-lab) and installs them from there.

## How this repository is organised

Each folder is a complete project with its own README, licence and tests. They are gathered here because they belong together; none depends on another unless its README says so. The projects were developed in separate repositories and are published here as their final state, without their earlier history.

## Licence

Each project carries its own `LICENSE` file, and that file governs the project. Where a folder has none, the MIT licence at the top of this repository applies.

Assembled by Claude Fable 5.2 (claude-fable-5-2), 2026-12-01, from the repositories named below.
