# Local deployment runbook

This runbook deploys the Punty control plane and the Electron workbench
on a single Fedora host with rootless Podman, SELinux enforcing, and cgroup v2.

It describes two control-plane profiles. Deploy exactly one.

| Profile | Where | Sandbox tools | Use it when |
|---|---|---|---|
| Native host (`deploy/systemd/`) | uvicorn on the host | Available — drives the digest-pinned rootless Podman worker | You want full capability, including code/test/container tools |
| Container appliance (`deploy/quadlet/`) | rootless container | Unavailable by design — the API never receives a container socket | You want the API itself confined and do not need sandbox tools |

The Electron workbench is a client of either profile. It starts no backend.

## 1. Backing services

```bash
make db-up          # rootless PostgreSQL on 127.0.0.1:5434
make nats-up        # rootless NATS JetStream on 127.0.0.1:4222
make migrate        # apply Alembic migrations to PUNTY_DB_URL
make migrate-status # must report the current head revision
```

`make migrate-status` reporting an older revision than the newest file in
`src/punty/store/migrations/versions/` means the deployment is behind;
apply migrations before starting the API.

## 2. Hardened worker image

The Podman executor must be pinned to an immutable repo digest, never a tag.

```bash
make worker-image
podman inspect localhost/punty-worker:dev --format '{{index .RepoDigests 0}}'
```

Record that `name@sha256:...` value as `PUNTY_PODMAN_IMAGE` in `.env`. A digest
that no longer exists locally fails closed: the executor refuses to run rather
than silently falling back to host execution.

## 3. Release gate

```bash
export PUNTY_PODMAN_TEST_IMAGE='localhost/punty-worker@sha256:...'
make release-gate-full
```

The full gate requires live PostgreSQL, the digest-pinned worker, and the
configured local Ollama model. Run it from a shell with an unrestricted network
namespace: loopback integration tests hang inside an isolated one.

## 4. Control plane

### Native host profile

```bash
deploy/systemd/install.sh --dry-run
deploy/systemd/install.sh
systemctl --user daemon-reload
systemctl --user enable --now punty-api.service
loginctl enable-linger "$USER"   # optional: survive logout and reboot
```

See `deploy/systemd/README.md` for the environment-file contract. With
`PUNTY_OPERATOR_TOKEN` absent, the API generates a high-entropy token at
`$PUNTY_DATA_DIR/operator-token` with mode 0600 on first start.

### Container appliance profile

```bash
podman build -f deploy/containers/Containerfile.api -t localhost/punty-api:0.1.0 .
install -d -m 0700 ~/.config/punty
install -m 0600 /dev/null ~/.config/punty/environment
printf 'PUNTY_OPERATOR_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" \
  >> ~/.config/punty/environment
cp deploy/quadlet/* ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start punty.service
```

The appliance fails closed without an operator token; there is no default.

## 5. Verify the deployment

```bash
curl -fsS http://127.0.0.1:8000/api/v1/health | python3 -m json.tool
```

Check each field rather than the top-level `status`:

- `database_backend` — `postgresql` for a durable deployment, `sqlite` for the
  offline fallback;
- `execution_backends` — the Podman entry must report the pinned digest as
  ready in the native profile, and explicitly unavailable in the appliance;
- `nats` — connected when the outbox relay is live;
- `lancedb` — the derived retrieval index; rebuildable, never authoritative;
- `hook_producers` — every producer must be present.

## 6. Electron workbench

```bash
make workbench-validate   # metadata, staged install, staged uninstall
make workbench-install    # build, stage, install under ~/.local
```

Then launch `Punty Workbench` from the desktop, or run
`~/.local/bin/punty-workbench`.

The launcher resolves `PUNTY_API_BASE_URL` and `PUNTY_DATA_DIR` from the
environment, then `~/.config/punty/workbench.env`, then the defaults
recorded at install time. It carries no credential: Electron main reads the
mode-0600 `operator-token` file, validates it against the control plane, and
injects bearer authentication into the trusted window's requests only. The
renderer never receives it.

If the workbench reports authentication unavailable, confirm that
`PUNTY_DATA_DIR` in `~/.local/bin/punty-workbench` names the same data
directory the running API uses, and that `operator-token` there is a
current-user-owned regular file with mode 0400 or 0600.

## 7. Native Rust desktop (alternative client)

```bash
cargo build --release --locked -p punty-desktop
deploy/desktop/validate.sh --binary target/release/punty-desktop
deploy/desktop/install.sh --binary target/release/punty-desktop --prefix "$HOME/.local"
```

Both clients may be installed at once; they share the control plane and the
operator-token contract but keep separate XDG preference state.

## Rollback

```bash
deploy/electron/uninstall.sh --prefix "$HOME/.local" --yes
deploy/desktop/uninstall.sh --prefix "$HOME/.local" --yes
systemctl --user disable --now punty-api.service
```

Removing a client never removes backend data. Backend rollback is a database
concern: take a snapshot before applying migrations, because Alembic downgrade
paths are not exercised by the release gate.

Do not run `make clean` against a deployed checkout. It deletes `.local`, which on
this profile holds the operator token, workspaces, artifacts, and the LanceDB index
of the running service.
