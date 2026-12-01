# Electron workbench packaging

These assets package and install the Electron workbench host as a client. They
do not install, launch, or supervise the Python Punty service, and they
never serialize an operator token into a launcher, desktop entry, or command
line.

The staged tree contains the Electron runtime plus the already bundled
main/preload/renderer artifacts. It contains no npm workspace sources, no
`node_modules`, and no source maps. Electron's default application shell is
removed so the packaged tree can only start the harness workbench.

## Build, stage, install

```bash
npm --workspace @punty/electron run build
deploy/electron/bundle.sh --stage /tmp/punty-workbench-stage
deploy/electron/install.sh \
  --stage /tmp/punty-workbench-stage \
  --prefix "$HOME/.local" \
  --data-dir "$HOME/.local/share/punty/data"
```

Install system-wide by omitting `--prefix` and running the installer with
elevated privileges. For a distribution package, stage into a package root:

```bash
mkdir -p /tmp/punty-workbench-root
deploy/electron/install.sh \
  --stage /tmp/punty-workbench-stage \
  --prefix /usr \
  --destdir /tmp/punty-workbench-root
```

## Runtime configuration

The installed launcher resolves configuration in this order:

1. the process environment;
2. `$XDG_CONFIG_HOME/punty/workbench.env` (default
   `~/.config/punty/workbench.env`), sourced only when it is a regular
   file and not a symlink;
3. the defaults recorded at install time by `--api-base-url` and `--data-dir`.

`PUNTY_API_BASE_URL` must be loopback HTTP or HTTPS; the installer refuses a
plaintext non-loopback URL. `PUNTY_DATA_DIR` must be the backend data
directory that owns the current-user-only mode-0400/0600 `operator-token` file.
Setting `PUNTY_OPERATOR_TOKEN` in the environment takes precedence over the
token file. The renderer never receives the credential: Electron main validates
it and injects bearer authentication into the trusted window's canonical API and
event-stream requests only.

The setuid Chromium sandbox helper is removed from the staged tree because an
unprivileged operator cannot install it setuid. Chromium uses the unprivileged
user-namespace sandbox on this platform; the renderer stays sandboxed.

## Validation and removal

```bash
deploy/electron/validate.sh
deploy/electron/uninstall.sh --prefix "$HOME/.local" --dry-run
deploy/electron/uninstall.sh --prefix "$HOME/.local" --yes
```

`validate.sh` checks desktop-entry, AppStream, and icon metadata, then performs
a real bundle, staged install, and staged uninstall below a temporary directory.
It asserts that the launcher carries no credential, that the Electron default
application is absent, and that removal preserves unrelated operator state.

`uninstall.sh` removes only the installed launcher, application library
directory, desktop entry, scalable icon, AppStream metadata, license, and this
document. It deliberately preserves XDG preferences and all backend, workspace,
and artifact data.
