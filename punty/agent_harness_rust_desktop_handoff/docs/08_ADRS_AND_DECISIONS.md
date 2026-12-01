# 08 — Required ADRs and Open Decisions

Codex must create ADRs in the live repository for the final choices.

## ADR: GPUI pin and adaptation boundary

Decision:
- exact version/revision;
- Rust toolchain;
- Linux dependencies;
- internal wrapper boundary;
- upgrade process.

## ADR: Desktop/backend process topology

Choose and document:

- connect to separately running Agent Harness;
- desktop launches/manages local service;
- combined packaging with child process;
- connection discovery and health.

Recommended:
Keep processes separate. The desktop may offer a launcher/supervisor, but the Python service remains independently runnable.

## ADR: State architecture

Document:
- store/reducer library or custom implementation;
- action/effect model;
- subscription behavior;
- test strategy.

## ADR: HTML artifact renderer

Document:
- selected rendering engine;
- inline vs dedicated view;
- Wayland behavior;
- sandboxing;
- CSP and network policy;
- host bridge;
- fallback.

## ADR: Terminal strategy

Document:
- log stream only for initial release;
- PTY protocol if added;
- terminal rendering crate;
- backend WebSocket/session contract.

## ADR: Layout and docking

Document:
- initial shell behavior;
- serialized layout schema;
- resizing/collapse;
- future drag/drop;
- migration.

## ADR: Direct local filesystem/Git access

Recommended:
Backend-authoritative. If local reads are used, place them behind a replaceable data source and define reconciliation.

## ADR: Icon system

Document:
- custom SVG/path set or library;
- licensing;
- registry;
- sizes and stroke;
- fallback.

## Open questions requiring repository/system inspection

1. Has the Codex build added PostgreSQL/NATS/LanceDB?
2. Are conversations distinct from runs?
3. Is a terminal/PTTY stream already available?
4. Are provider quota metrics available?
5. How are tool enablement and workspace policy currently represented?
6. Is the current web frontend still supported alongside the desktop?
7. Should the desktop launch the backend automatically?
8. Does the current build expose auth, and how should local identity work?
9. Which GPUI component library, if any, passes the Fedora build spike?
10. Can an inline webview coexist reliably with GPUI on the target Wayland compositor?
