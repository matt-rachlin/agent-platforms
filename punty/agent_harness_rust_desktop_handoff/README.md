# Agent Harness Rust Desktop Application — Codex Continuation Handoff

This package tells the active Codex session how to add a **native Rust desktop application** to the existing Agent Harness repository.

The existing Python Agent Harness remains the authoritative control plane and runtime. The Rust application is a native operator client and desktop shell. It must integrate with the existing API and event contracts rather than reimplementing orchestration, policy, agent lifecycle, model routing, tool authorization, or sandbox execution.

## Read in this order

1. `CODEX_CONTINUATION_PROMPT.md`
2. `docs/01_RUST_DESKTOP_APPLICATION_SPEC.md`
3. `docs/02_MODULAR_WIDGET_ARCHITECTURE.md`
4. `docs/03_UI_WIDGET_CATALOG.md`
5. `docs/04_BACKEND_INTEGRATION.md`
6. `docs/05_DESIGN_SYSTEM.md`
7. `docs/06_IMPLEMENTATION_PLAN.md`
8. `docs/07_ACCEPTANCE_TESTS.md`
9. `docs/08_ADRS_AND_DECISIONS.md`

## Visual references

- `reference/original_figma_sketch_full.png` — original operator sketch in FigJam.
- `reference/original_figma_sketch_crop.png` — cropped design.
- `reference/html_mockup_v01.png` — refined visual target.
- `reference/html_mockup_v01.html` — inspectable non-functional reference.
- `reference/ui_region_map.png` — numbered UI region map.
- `reference/visual_reference_contact_sheet.png` — all visual references in one image.

## Core instruction

Build the desktop UI as a **modular workbench composed from replaceable widgets**. No pane may depend directly on another pane's concrete implementation. Widgets communicate through typed actions, shared read models, and service interfaces. Layout, theme, widget registration, message renderers, artifact renderers, and configuration pages must all be replaceable or extendable without rewriting the application shell.

## Intended platform

- Fedora Linux
- Wayland
- Native Rust desktop application
- GPUI foundation, pinned to an exact tested version or Git revision
- Local Agent Harness API by default
- Future support for remote Agent Harness endpoints

## Existing-build rule

Codex must first inspect the live repository because it may have advanced beyond the bootstrap snapshot. The endpoint and module names in these documents are a baseline, not permission to overwrite newer work.
