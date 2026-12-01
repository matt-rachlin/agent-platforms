# ADR-0006: Serialized widget layout and docking

- Status: Accepted for v1
- Date: 2026-08-10

## Context

The visual contract is a dense three-column workbench, but that arrangement
must remain a preset rather than hard-coded application structure.

## Decision

Represent layout as a versioned recursive tree of split, stack, tab, and widget
instance nodes. Persist it as RON under the XDG state directory together with
window geometry, selected preset, collapsed state, and split ratios. Descriptors
enforce minimum/preferred size. Unknown widget IDs remain as recoverable
placeholders rather than invalidating the layout.

V1 supports resize, collapse, tab selection, alternate presets, and reset.
Drag/drop rearrangement may follow after accessibility and persistence semantics
are proven. The shell resolves every widget through `WidgetRegistry`; it does
not match concrete widget types.

## Consequences

- The default three columns, compact layout, and a second focus layout use the
  same shell.
- Layout migrations are explicit by schema version.
- Widget state is keyed by stable instance ID and stored separately from
  secrets and authoritative backend state.

