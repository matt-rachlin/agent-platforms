# ADR-0003: Action, effect, and read-model state architecture

- Status: Accepted for v1
- Date: 2026-08-10

## Context

The workbench needs deterministic mock mode, reconnect-safe canonical event
projection, replaceable widgets, and a framework boundary that survives GPUI
changes. Widgets must not call transport or one another directly.

## Decision

Use a small custom unidirectional store in `desktop_state`:

1. widgets dispatch typed `DesktopAction` intent;
2. reducers synchronously update presentation/read-model slices;
3. effect handlers call typed service traits;
4. command responses and canonical events dispatch reconciliation actions;
5. subscribers receive versioned immutable snapshots.

The store contains connection, selection, workspace, run/conversation, task,
agent/team, transcript, approval, model, tool, schedule, file, terminal,
notification, and layout slices. Canonical events retain their full raw JSON,
deduplicate by run/sequence/event ID, enforce monotonic cursors, and preserve
unknown kinds. Domain/service crates are GPUI-free.

## Consequences

- Reducers and fixtures are testable without a compositor.
- Widgets can be replaced without moving authoritative state.
- Backend payloads are transport DTOs translated into desktop read models.
- Optimistic command state is visibly pending and is reconciled rather than
  promoted to authority locally.

