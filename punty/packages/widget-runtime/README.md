# Hierarchical widget runtime

This package is the authoritative composition boundary for the workbench. It owns
versioned layouts, layout migrations, widget-local state migration, scoped
`WidgetContext`, recoverable missing-widget diagnostics, and every shell extension
registry. It does not import React or a host platform; render output is generic so a
React renderer, test renderer, or future isolated extension host can adapt it.

Layout schema 2 supports `split`, `stack`, `tabs`, `widget`, `overlay-slot`, and
`conditional`. Schema-1 manifests from the handoff are migrated deterministically.
Each widget node's settings are bounded, cloned, deeply frozen, validated against
the resolved descriptor's `settingsSchema`, and exposed as `WidgetContext.settings`.

Widget `stateSchema` and `settingsSchema` use a deliberately bounded JSON Schema
subset. References must be local JSON Pointers; cycles, unresolved or remote
references, dynamic references, regular expressions, oversized schema graphs, and
oversized instances fail closed. Local state is validated on load, after migration,
and before every persisted write. Host packages provide the durable
`WidgetLocalStateStore`; the browser/Electron workbench adapter uses a versioned,
bounded `localStorage` document with an injectable synchronous fallback.

Run `npm run test:boundaries --workspace @punty/widget-runtime` after root
workspace wiring. The dependency rule rejects transport, Electron, Node filesystem,
process, and Git access from widget implementation directories.
