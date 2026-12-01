# Fedora native desktop runbook

Validated host: Fedora 44, Wayland/Hyprland, Rust 1.97.1. The desktop is a
separate native client for the authoritative Python Punty service. It
does not embed Python, a database, a model provider, or an execution worker.

## 1. Install build and runtime prerequisites

The tested workstation has the following Fedora packages. This is a known-good
set, not yet a minimal clean-builder result:

```bash
sudo dnf install \
  gcc clang cmake pkgconf-pkg-config \
  fontconfig-devel freetype-devel libxkbcommon-devel wayland-devel \
  vulkan-loader-devel libX11-devel libxcb-devel
```

The measured stripped release ELF directly names `libxkbcommon`, `libgcc`,
`libm`, and `glibc`. GPUI's platform/GPU/font path also needs the host's Wayland
client libraries, Vulkan loader plus a working vendor driver, and font stack;
the validated host has `libwayland-client`, `libwayland-cursor`,
`libwayland-egl`, `vulkan-loader`, `mesa-vulkan-drivers`, `fontconfig`, and
`freetype`. Packaging still needs a clean minimal-runtime derivation rather than
guessing `Requires` from this development workstation. The
workspace pins Rust in `rust-toolchain.toml` and GPUI/Zed by full Git revision in
the root `Cargo.toml`; do not float either for a release build.

## 2. Build and validate the production graph

From the repository root:

```bash
cargo build --release --locked -p punty-desktop
deploy/desktop/validate.sh --binary target/release/punty-desktop
```

Use `--offline` only after all locked crates and the pinned Zed revision are in
Cargo's local cache. The production build deliberately omits the non-default
`fixtures` feature.

For a local launcher installation:

```bash
deploy/desktop/install.sh \
  --binary target/release/punty-desktop \
  --prefix "$HOME/.local"
```

The package installs application ID `dev.punty.Desktop`, matching the
native Wayland window. It does not alter operator state. To remove only package
files, inspect and then confirm the exact targets:

```bash
deploy/desktop/uninstall.sh --prefix "$HOME/.local" --dry-run
deploy/desktop/uninstall.sh --prefix "$HOME/.local" --yes
```

## 3. Start or locate the Python control plane

First check whether the default endpoint is already occupied and healthy. Do
not start a second server on the same port and do not kill an unidentified
listener:

```bash
ss -ltnp '( sport = :8000 )'
curl --fail --silent --show-error http://127.0.0.1:8000/api/v1/health
```

If nothing is serving there, start the repository service in a separate
terminal:

```bash
make dev-api
```

If port 8000 is intentionally used by another service, choose one port for both
processes:

```bash
PUNTY_PORT=8010 make dev-api
```

PostgreSQL/NATS/LanceDB container and rootless Quadlet deployments are described
in `deploy/README.md`. Whichever topology is used, keep non-TLS HTTP bound to
loopback. Remote endpoints require the backend's authenticated HTTPS deployment
contract.

## 4. Launch the desktop

The native client obtains the bearer value from an environment variable, never
from a command-line argument. For an authenticated local backend, retrieve it
without copying it into the launcher's `Exec` line:

```bash
export PUNTY_OPERATOR_TOKEN
PUNTY_OPERATOR_TOKEN="$(make operator-token)"
target/release/punty-desktop \
  --endpoint http://127.0.0.1:8000 \
  --token-env PUNTY_OPERATOR_TOKEN
```

Use `http://127.0.0.1:8010` when the backend was started on port 8010. A normal
launch persists the non-secret endpoint, layout/theme choice, selected
workspace/run, and safe window placement below the user's XDG config/state
directories. The token is not persisted.

The installed application-menu launcher inherits only the graphical session's
environment. Until the planned keyring/unlock UI lands, launch from an
authenticated terminal when the token is not already present in that session.
Never add a literal token to the `.desktop` file.

To inspect the UI without any backend or credential:

```bash
target/release/punty-desktop --mock
```

## 5. Native Wayland and deterministic visual checks

Confirm that the real desktop session is Wayland before the manual smoke test:

```bash
test "${XDG_SESSION_TYPE:-}" = wayland
target/release/punty-desktop --mock
```

On Hyprland, `hyprctl clients` should report class
`dev.punty.Desktop`, `mapped: true`, and `xwayland: false`.

The deterministic fixtures are QA-only. Build that separate graph and check the
nested-compositor tools:

```bash
cargo build --locked --features fixtures -p punty-desktop
scripts/desktop-screenshot.sh --check
```

Capture the three required physical viewports:

```bash
scripts/desktop-screenshot.sh --binary target/debug/punty-desktop \
  --scenario full-workbench --output /tmp/punty-1660x930.png \
  --width 1660 --height 930
scripts/desktop-screenshot.sh --binary target/debug/punty-desktop \
  --scenario full-workbench --output /tmp/punty-1920x1080.png \
  --width 1920 --height 1080
scripts/desktop-screenshot.sh --binary target/debug/punty-desktop \
  --scenario full-workbench --output /tmp/punty-2048x1152.png \
  --width 2048 --height 1152
```

Also capture `waiting-approval`, `failed-run`, `long-transcript`, `deep-tree`,
and `config-pages`. Cage proves deterministic native Wayland pixels but does
not advertise all fractional-scale, text-input, or accessibility protocols.
Test 125% and 150% scale, IME, keyboard navigation, and the actual GPU manually
on the operator compositor.

## 6. Troubleshooting

- **`Address already in use`**: another process owns the backend port. Use the
  `ss`/health checks above, reuse the healthy server, or select a different port
  for both backend and desktop.
- **Disconnected/offline frame**: verify `/api/v1/health`, confirm the exact
  `--endpoint`, and ensure the bearer environment variable named by
  `--token-env` exists in the desktop process.
- **Window does not map**: confirm `XDG_SESSION_TYPE=wayland`, a valid
  `WAYLAND_DISPLAY`, Vulkan driver health, and the runtime libraries listed in
  section 1.
- **Stored layout prevents startup**: pass `--layout default-workbench`; the app
  validates persisted layouts and falls back for an invalid default selection.
- **Screenshot remains unready**: use the fixture-enabled binary, a supported
  scenario name, and `scripts/desktop-screenshot.sh --check`. The driver will
  not capture before a presented frame with zero pending effects.

Before calling a build release-ready, run the repository-wide Rust tests and
Clippy gates recorded in the desktop handoff, inspect every required screenshot,
and review `docs/desktop/RELEASE_READINESS_AUDIT.md` for known product gaps.
