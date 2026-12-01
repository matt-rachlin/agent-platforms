# ADR input — GPUI pin and adaptation boundary

This document supplies verified evidence for the repository's GPUI ADR. It is a
candidate decision, not permission to couple domain or service crates to GPUI.

## Candidate decision

Adopt GPUI from Zed revision
`4bd1993783703e92affb781503916d1f152f599f`, with Rust `1.97.1`, for the first
native desktop vertical slice. Pin the full Git revision in the root workspace
dependency table and commit the resolved lockfile.

Enable Wayland explicitly for the Fedora target. Decide separately whether a
packaged build also enables X11 fallback; the verified probe is Wayland-only.

All GPUI imports must be confined to a framework adapter crate (proposed
`desktop_gpui`). That crate may translate theme tokens, widget render nodes,
input events, window lifecycle, and test-platform hooks. Domain state, API/SSE,
reducers, layout serialization, registry descriptors, and effect traits must
remain GPUI-free.

## Evidence supporting adoption

- The exact pin resolves, type-checks, links, and opens a hardware-rendered
  native window on the target Fedora 44/Hyprland workstation.
- The compositor identifies the client as native Wayland (`xwayland: false`).
- Stable window title and application ID work through current APIs.
- Flex layout, type, product-adjacent colors, borders, and rounded geometry
  render correctly; the screenshot has been manually inspected.
- The upstream and host Rust toolchains are the same exact release (`1.97.1`).
- GPUI declares `Apache-2.0` in the pinned crate manifest.

## Evidence requiring isolation

- A framework API difference was encountered during this tiny probe, before any
  broad widget work: title setup moved out of `WindowOptions`.
- Upstream describes GPUI as actively developed/pre-1.0, so further breaking
  changes should be assumed.
- Linux image assertions cannot use GPUI's current headless-renderer helper;
  compositor-backed screenshots need their own harness.
- The dependency graph and debug artifact are large enough to require release
  budgets rather than intuition.

## Upgrade process

1. Propose one exact new Zed commit; never use a branch or wildcard.
2. Review the GPUI, GPUI platform, Linux, and WGPU diffs between pins.
3. Change only the adapter crate and workspace pin unless an independent domain
   contract genuinely changed.
4. Regenerate and review `Cargo.lock`, licenses, and dependency advisories.
5. Run format, compile, adapter unit tests, mock-state tests, native Wayland
   launch, application-ID inspection, and deterministic screenshot scenarios.
6. Compare release binary size/startup/frame metrics with the accepted budgets.
7. Record migration notes and the exact evidence before accepting the pin.

## Fedora packaging follow-up

Run the locked production workspace in a clean Fedora 44 builder to identify the
minimal BuildRequires/Requires split. At minimum, retain the proven
`libxkbcommon-devel` link requirement and test the Vulkan runtime on NVIDIA,
Mesa, and software fallback paths. Do not copy all Zed editor dependencies into
the desktop package without measuring which ones the smaller crate graph uses.

## Acceptance implication

This spike clears GPUI/Fedora/Wayland framework feasibility. It does not clear
the HTML webview, async API/SSE, docking, accessibility, packaging, or full
visual-regression spikes; those decisions require their own evidence.

