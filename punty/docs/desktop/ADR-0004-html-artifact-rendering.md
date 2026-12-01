# ADR-0004: HTML artifact rendering boundary

- Status: Accepted for v1
- Date: 2026-08-10
- Evidence: `PHASE0_FEASIBILITY_SPIKES.md`

## Context

Wry on Wayland requires a GTK container and cannot be embedded as a child of a
GPUI pane. The Fedora host also lacks a selected WebKitGTK development stack.
Treating arbitrary HTML as trusted GPUI content would violate the backend's CSP,
origin, bridge, file, and network boundaries.

## Decision

Always render a native artifact card. V1 renders safe metadata, sanitized
source, declared widget state, or an inert static preview. Opening interactive
HTML is an explicit action through `ArtifactRenderer`, `ArtifactHost`, and an
immutable default-deny `ArtifactHostPolicy`. If no isolated engine is installed,
the action explains that it is unavailable and offers a deliberate download or
external-open operation.

Do not embed Wry/WebKit in a GPUI message bubble. A future engine must be a
separate top-level window or helper process, have an opaque origin, no ambient
credentials or paths, denied network by default, a schema-limited state bridge,
resource ceilings, and crash fallback. It requires its own Fedora/Wayland and
security spike before enablement.

## Consequences

- Rich transcripts remain functional when no web engine is present.
- HTML never receives the operator bearer token or a workspace filesystem path.
- Renderer implementations are replaceable without changing transcript widgets.

