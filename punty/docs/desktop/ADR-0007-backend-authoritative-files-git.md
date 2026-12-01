# ADR-0007: Backend-authoritative filesystem and Git access

- Status: Accepted for v1
- Date: 2026-08-10

## Decision

Workspace files, safety boundaries, and Git state are backend-authoritative.
Widgets use typed file/Git services only. The native portal directory picker
returns a path proposal; a directory becomes a workspace only after the backend
accepts it. The desktop does not open a repository or infer a competing Git
status locally.

The existing file APIs support the first browser vertical slice. The narrow,
operator-authenticated Git status and bounded diff projections now exist under
the workspace API. Git controls consume those responses and retain an explicit
capability-unavailable state for a missing host Git executable; a non-repository
is a normal typed response rather than a local desktop inference.

## Consequences

- Server path, symlink, archive, and write policy remain consistent across web,
  desktop, and agents.
- A missing API produces an honest disabled surface instead of hidden local
  authority.
