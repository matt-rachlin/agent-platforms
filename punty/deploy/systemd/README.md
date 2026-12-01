# Native-host API service

`punty-api.service.in` is the systemd **user** unit template for the
full-capability host profile: the API runs directly on the validated Fedora host
so it can drive the digest-pinned rootless Podman worker, the local PostgreSQL
authority store, NATS JetStream, and local inference.

Use this profile instead of `deploy/quadlet/` when sandboxed code, test, or
container tools must be available. The container appliance deliberately has no
host container socket and therefore reports sandbox execution unavailable.

## Install

```bash
deploy/systemd/install.sh --dry-run   # inspect the rendered unit first
deploy/systemd/install.sh
```

The installer renders the unit with absolute paths for the repository root, the
interpreter, and the environment file. It copies the repository `.env` into
`$XDG_CONFIG_HOME/punty/api.env` with mode 0600, rejecting any value
that relies on shell expansion because systemd's `EnvironmentFile` does not
perform it.

The installer never runs `systemctl`. Activate the service yourself:

```bash
systemctl --user daemon-reload
systemctl --user enable --now punty-api.service
loginctl enable-linger "$USER"   # optional: survive logout and reboot
```

## Operator token

Do not put `PUNTY_OPERATOR_TOKEN` in the environment file unless a specific
deployment requires a fixed credential. With it absent, the API generates a
high-entropy token at `$PUNTY_DATA_DIR/operator-token` with mode 0600 on first
start. The Electron workbench and the native desktop read that file directly, so
no credential ever appears in a unit, launcher, or command line.

Display it for CLI automation with `make operator-token`.

## Verify

```bash
systemctl --user status punty-api.service
curl -fsS http://127.0.0.1:8000/api/v1/health | python3 -m json.tool
```

The health endpoint is unauthenticated, contains no credentials, and reports
per-adapter readiness (PostgreSQL, NATS, LanceDB, Podman worker, inference).
