# GPUI Fedora/Wayland technical spike

Status: **passed on the target workstation on 2026-08-10**.

This is a Phase 0 feasibility probe, not a production desktop crate. It is an
independent Cargo workspace so GPUI does not leak into the eventual application
or service crates. The only GPUI imports are in `src/gpui_adapter.rs`; `main.rs`
passes a framework-neutral `WindowSpec` into that boundary.

## Exact upstream pin

- Repository: <https://github.com/zed-industries/zed>
- Revision: `4bd1993783703e92affb781503916d1f152f599f`
- Commit date: `2026-08-10T13:04:37Z`
- GPUI package version at that revision: `0.2.2`
- License declared by the GPUI crate: `Apache-2.0`
- Pinned upstream toolchain: Rust `1.97.1`

Primary upstream sources:

- [GPUI manifest](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/crates/gpui/Cargo.toml)
- [GPUI platform manifest](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/crates/gpui_platform/Cargo.toml)
- [GPUI Linux manifest](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/crates/gpui_linux/Cargo.toml)
- [Upstream Rust toolchain](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/rust-toolchain.toml)
- [Official Linux dependency script](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/script/linux)
- [Official Linux build guide](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/docs/src/development/linux.md)

Both direct dependencies use the full revision, and `Cargo.lock` records that
same source commit. Default features are disabled and only
`gpui_platform/wayland` is enabled, so this probe does not silently fall back to
X11.

## Target environment and dependencies

- Fedora Linux 44, kernel `7.1.6-201.fc44.x86_64`
- Hyprland Wayland session (`WAYLAND_DISPLAY=wayland-1`)
- NVIDIA GeForce RTX 3080 Ti using the `nvidia` kernel driver
- Host and upstream Rust toolchains both `1.97.1`

The link probe used these relevant host packages:

| Package | Verified Fedora version |
| --- | --- |
| `gcc` | `16.1.1-2.fc44` |
| `clang` | `22.1.8-4.fc44` |
| `fontconfig-devel` | `2.17.0-4.fc44` |
| `freetype-devel` | `2.14.3-1.fc44` |
| `libxkbcommon-devel` | `1.13.1-2.fc44` |
| `wayland-devel` | `1.25.0-1.fc44` |
| `vulkan-loader` | `1.4.341.0-1.fc44` |

The first real link failed with `cannot find -lxkbcommon`. Installing only
`libxkbcommon-devel` fixed that observed failure. The other packages were
already on the workstation. This does not prove that the table is a minimal
clean-machine package set; the official `script/linux` remains the upstream
reference for a full Zed build, while a clean Fedora image should be used to
derive the smaller desktop-only packaging set.

`ldd` confirms direct runtime linkage to Fontconfig, FreeType, and
libxkbcommon, plus their normal system dependencies. WGPU discovers the Vulkan
loader/driver dynamically, so Vulkan does not appear as a direct `ldd` edge.

## Reproduction

```bash
cd spikes/gpui-fedora-wayland
cargo fmt --check
cargo check --locked
cargo build --locked
env DISPLAY= WAYLAND_DISPLAY="$WAYLAND_DISPLAY" \
  ./target/debug/punty-gpui-fedora-wayland-spike
```

For the recorded run, `DISPLAY` was explicitly empty to prove that the window
was not using X11/XWayland. Hyprland reported:

```json
{
  "mapped": true,
  "visible": true,
  "class": "dev.punty.DesktopSpike",
  "title": "Punty · GPUI Fedora/Wayland spike",
  "xwayland": false,
  "size": [724, 1388]
}
```

Hyprland tiled the requested 780×460 logical window into a 724×1388 region.
That is expected compositor authority, and confirms production layouts must be
responsive rather than assuming the requested startup bounds.

## Results

- `cargo fmt --check`: pass
- `cargo check --locked`: pass
- `cargo build --locked`: pass
- Native Wayland window creation: pass
- Native text, flex layout, border, color, and rounded-rectangle rendering: pass
- Stable Wayland application ID and title: pass
- Compositor evidence: mapped, visible, and `xwayland: false`
- Screenshot capture and manual visual inspection: pass

Evidence: [gpui-wayland-fedora44.png](evidence/gpui-wayland-fedora44.png)

The screenshot was captured from the exact compositor geometry with `grim`,
not synthesized from a web mockup.

## Risks found by the spike

1. GPUI remains an active, pre-1.0 surface. The pinned example API already
   differs from older examples: the title is applied with
   `Window::set_window_title`, not a `WindowOptions::window_title` field.
2. The locked probe contains 660 packages including the root package, and the
   unoptimized debug binary is about 498 MB. Release size, startup time, and
   incremental build performance require explicit budgets and profiling.
3. Cargo reports a future-incompatibility warning for
   `proc-macro-error2 2.0.1`. It builds on the pinned Rust toolchain, but an
   upgrade gate must track or eliminate that warning before moving toolchains.
4. `gpui_platform::current_headless_renderer()` returns no renderer on Linux in
   this revision. Linux pixel screenshots therefore require a real or nested
   compositor; state/widget tests should use GPUI's test platform separately.
5. A restricted command sandbox could not see the compositor and panicked with
   `NoCompositor`. Native GUI acceptance tests need explicit access to the
   Wayland socket and GPU devices.

See `ADR_INPUT.md` for the bounded decision proposal and upgrade gate.

