# Application contracts

Framework- and transport-neutral contracts for Punty projections, commands,
events, and services. UI packages may depend on this package; this package never
depends on browser, Electron, Node, HTTP, SSE, filesystem, process, or Git clients.

Backend-authoritative objects remain behind `ServiceCatalog`. Renderers consume
normalized `ProjectionRecord` values and issue typed commands instead of maintaining
a second mutable copy of backend state.

Every application data-plane adapter must invoke the shared black-box suite in
`test/service-contract-conformance.ts`. The suite fixes supported operation,
normalized metadata, one-shot approval, typed backend-problem, and explicit
capability-unavailable semantics across browser and Electron.

The canonical operator checkout is projected separately from linked worktrees.
Its status must never be copied onto agent worktrees, and an integration branch is
present only when an integration record identifies its exact linked worktree.
