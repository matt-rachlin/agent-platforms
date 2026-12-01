# ADR-0005: Runtime terminal strategy

- Status: Accepted for v1
- Date: 2026-08-10

## Context

The backend exposes canonical tool/execution events and persisted execution
results, but no PTY/WebSocket session protocol or efficient filtered live-log
stream. A desktop-local shell would bypass the control plane and sandbox.

## Decision

V1 is a bounded log/event viewport. It supports stream tabs, agent/job filters,
follow/pause, search, copy, and local clear. It obtains data from canonical
events and execution query services. Clearing never deletes backend evidence.

Interactive PTY input is disabled until the Python service exposes a governed,
authenticated, resumable terminal session contract with resize, input, output,
ownership, policy, and cancellation semantics. The `desktop_terminal` crate
keeps a future `TerminalSessionService` trait without implementing a local shell.

## Consequences

- No Rust-side command execution or sandbox policy is introduced.
- Large output is bounded/virtualized and remains separate from concise
  transcript cards.

