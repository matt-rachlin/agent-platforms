# Browser platform adapter

The only browser package allowed to own `fetch` and `EventSource`. A generated API
client factory receives the private HTTP client and returns transport-neutral
`ServiceCatalog` interfaces. Widgets receive those services and canonical event
subscriptions through `WidgetContext`; the architectural boundary rule rejects
direct imports of this package from widget code.

This adapter runs the shared app-contract conformance suite. Git discovery keeps
canonical operator status separate from linked worktrees and does not substitute
the repository default branch when the active integration worktree is unknown.

Credentials are sent in headers for HTTP and never appended to event URLs. Native
SSE therefore uses same-origin credentials; deployments needing bearer-header SSE
must inject a reviewed `EventSourceFactory` implementation.

## Explicit capability gaps

The shared `HookService` claims list, get, create, immutable version creation,
enable/disable, deprecate, invocation history, test, and simulate. Hook ordering
remains compiler-owned, so `reorder` fails with
`ServiceCapabilityUnavailableError` and performs no HTTP request.

Interactive managed shells are exposed: `InteractiveSessionService` carries the
REST half (session inventory, operator close, sandbox health) and
`createInteractiveSessionTransport` carries the one WebSocket route,
`GET /api/v1/workspaces/{workspace_id}/pty`. The transport holds no credential —
the desktop host authorizes the upgrade in its main process — and it is not part
of `ServiceCatalog`, because a live bidirectional socket is a host capability
rather than a JSON service a widget may be handed.

Run-scoped process projections, quota-window telemetry, and schedule projections
are still not exposed by the current `ServiceCatalog`. The Electron workbench
renders those capabilities as unavailable instead of substituting fixture data in
live mode.
