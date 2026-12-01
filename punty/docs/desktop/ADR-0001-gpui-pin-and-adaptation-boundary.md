# ADR-0001: GPUI pin and adaptation boundary

- Status: Accepted for the native desktop vertical slice
- Date: 2026-08-10
- Evidence: [`spikes/gpui-fedora-wayland`](../../spikes/gpui-fedora-wayland/README.md)

## Context

GPUI is an actively developed, pre-1.0 framework. The desktop needs its native
Fedora/Wayland rendering and event loop without allowing framework types to
spread through domain state, backend integration, layout persistence, or widget
contracts. A decision therefore requires evidence on the target machine and an
upgrade boundary, not a floating dependency.

## Decision

Use the GPUI packages in the Zed repository at exact revision
`4bd1993783703e92affb781503916d1f152f599f` (GPUI crate `0.2.2`) with Rust
`1.97.1`. Declare the full Git revision in the workspace dependency table,
disable default features, select the required platform features explicitly, and
commit `Cargo.lock`. The Fedora vertical slice enables Wayland. Any later X11
fallback is a separately tested packaging feature, not an implicit default.

Confine every GPUI import and concrete element to an internal framework adapter
crate, provisionally `desktop_gpui`. That crate owns application/window startup,
translation from theme tokens to GPUI styles, element rendering, input/event
translation, and GPUI-specific test hooks. The binary and composition root may
call the adapter but may not become a second framework layer.

The following remain framework-neutral and cannot expose GPUI types:

- typed REST/SSE services and canonical backend DTOs;
- action, effect, reducer, and read-model state;
- widget/page/renderer descriptors and registries;
- serialized layouts, persisted selections, and theme token definitions;
- Punty lifecycle, policy, routing, tool, memory, and approval logic.

The Python Punty remains the authoritative control plane. This framework
choice adds no duplicate lifecycle or policy implementation in Rust.

## Fedora contract

The exact pin compiled, linked, and opened a native Wayland window on Fedora 44
with Hyprland and an NVIDIA GPU. Hyprland reported the client mapped and visible,
with application ID `dev.punty.DesktopSpike` and `xwayland: false`.

The live-host build verified Rust `1.97.1` and the relevant Fedora packages
`gcc`, `clang`, `fontconfig-devel`, `freetype-devel`, `libxkbcommon-devel`,
`wayland-devel`, and `vulkan-loader`. The only missing link dependency found by
the spike was `libxkbcommon-devel`; installing it resolved `-lxkbcommon`.
Packaging must still derive the minimal BuildRequires/Requires split in a clean
Fedora builder rather than treating the workstation as a pristine dependency
test.

## Consequences

- Native Fedora/Wayland feasibility is demonstrated, including text/layout/GPU
  rendering, title, and stable application identity.
- Requested initial dimensions are advisory under a tiling compositor; layouts
  must remain responsive.
- A GPUI API mismatch was found even in the minimal probe, validating the need
  for the adapter boundary.
- The locked probe has 660 packages including the root and an approximately
  498 MB unoptimized debug executable. Release size, startup, and frame budgets
  are explicit follow-up gates.
- Rust reports a future-incompatibility warning for transitive
  `proc-macro-error2 2.0.1`; the pinned toolchain works, but a toolchain upgrade
  cannot ignore the report.
- This GPUI revision exposes no Linux headless renderer through
  `gpui_platform::current_headless_renderer()`. Linux pixel regression tests
  require an authorized real or nested compositor, while reducer/widget logic
  uses the framework test platform.

## Upgrade procedure

1. Propose one full new Zed commit hash; branches, wildcards, and unreviewed
   lockfile drift are prohibited.
2. Review GPUI, platform, Linux, and WGPU changes between the old and new pins.
3. Keep migration edits inside the GPUI adapter unless a separately reviewed
   framework-neutral contract genuinely changes.
4. Regenerate and review the lockfile, license inventory, advisories, and Rust
   future-incompatibility report.
5. Re-run adapter tests, mock-state tests, locked compile/link, native Wayland
   launch, compositor identity inspection, and deterministic screenshots.
6. Compare release size, startup, and frame metrics against accepted budgets and
   attach the exact evidence before merging.

## Primary upstream references

- [GPUI manifest at the pin](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/crates/gpui/Cargo.toml)
- [Linux platform manifest at the pin](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/crates/gpui_linux/Cargo.toml)
- [Rust toolchain at the pin](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/rust-toolchain.toml)
- [Official Linux build guide](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/docs/src/development/linux.md)
- [Official Linux dependency script](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/script/linux)

