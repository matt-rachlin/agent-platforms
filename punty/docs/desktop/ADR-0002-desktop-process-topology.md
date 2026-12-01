# ADR-0002: Desktop and backend process topology

- Status: Accepted for v1
- Date: 2026-08-10

## Context

The Python Punty already owns persistence, event derivation, runtime
lifecycle, policy, approvals, model routing, tools, schedules, memory, and
workspace safety. A native client must not become a second control plane.

## Decision

Ship the desktop and Punty as separate processes. The desktop connects
to an operator-configured HTTP endpoint, discovers authentication and
capabilities, and uses the canonical REST/SSE interfaces. It may present a
launcher command in a later release, but process supervision is not part of the
desktop domain model and the backend remains independently runnable.

Native v1 uses bearer authentication through a `CredentialProvider` service.
Credentials are never serialized with window, layout, fixture, or selection
state. Remote/non-loopback use requires the backend's authenticated HTTPS
deployment contract.

## Consequences

- Restarting either process does not redefine authoritative state.
- Disconnected, stale, reconnecting, and incompatible-capability states are
  normal presentation states.
- No Python interpreter, database, provider SDK, sandbox, or scheduler is linked
  into the desktop.
- A future launcher is an adapter around an external command/service unit, not
  an alternate runtime implementation.

