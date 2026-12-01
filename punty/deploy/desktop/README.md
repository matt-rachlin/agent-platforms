# Native desktop packaging

These assets install the independently built `punty-desktop` client.
They do not install, launch, or supervise the Python Punty service, and
they never serialize an operator token into a launcher or command line.

Build the production graph without fixture-only dependencies:

```bash
cargo build --release --locked -p punty-desktop
deploy/desktop/validate.sh --binary target/release/punty-desktop
```

Install system-wide under `/usr/local`:

```bash
sudo deploy/desktop/install.sh --binary target/release/punty-desktop
```

Install for one user:

```bash
deploy/desktop/install.sh \
  --binary target/release/punty-desktop \
  --prefix "$HOME/.local"
```

For a distribution package, stage into a package root without touching the
host. The generated tree follows the standard `/usr` layout:

```bash
mkdir -p /tmp/punty-package-root
deploy/desktop/install.sh \
  --binary target/release/punty-desktop \
  --prefix /usr \
  --destdir /tmp/punty-package-root
```

`uninstall.sh` removes only the installed binary, desktop entry, scalable icon,
AppStream metadata, license, and Fedora runbook. It deliberately preserves XDG
preferences/layouts and all backend/workspace data. Inspect its targets before
removal:

```bash
deploy/desktop/uninstall.sh --prefix /usr/local --dry-run
sudo deploy/desktop/uninstall.sh --prefix /usr/local --yes
```

Create a reproducible, safely nested binary release bundle:

```bash
deploy/desktop/bundle.sh \
  --binary target/release/punty-desktop \
  --output /tmp/punty-desktop-0.1.0-x86_64.tar.xz
```

The archive expands below a single versioned directory; it never contains
absolute paths or `..` entries. Its included installer still requires an
explicit `--binary` and installation prefix.

An RPM spec is intentionally deferred until Cargo sources are vendored and a
reviewed third-party license inventory can be included in a source RPM. The
staged install contract is suitable for that future `%install` phase without
shipping an unreproducible network-dependent RPM build.
