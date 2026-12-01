# Deployment templates

- `compose.demo.yaml` is a functional single-container demo using SQLite and no host execution.
- `compose.yaml` defines the local service topology with PostgreSQL, NATS, LanceDB, and the
  authenticated API. It deliberately reports sandbox execution unavailable:
  the API image has neither a host container socket nor a nested Podman runtime.
- `quadlet/` contains user-systemd templates for the API appliance.
- `runtime-profiles/fedora-agent-v1.yaml` is the normative baseline for sibling sandbox workers.

The API container must never receive an unrestricted Podman/Docker socket. The execution manager uses an explicitly configured rootless Podman command adapter or a separate worker service after target-host validation.

Before deploying, run `make release-gate`. For a full-capacity host, start the
repository PostgreSQL service, build the worker, set `PUNTY_PODMAN_TEST_IMAGE`
to its `name@sha256:...` repo digest, ensure the configured local Ollama model is
available, and run `make release-gate-full`. The production Compose topology
fails closed unless both `PUNTY_OPERATOR_TOKEN` and `POSTGRES_PASSWORD` are
explicitly supplied; neither has a deployment default. Use a URL-safe
PostgreSQL password because it is embedded in the service DSN. Promoted images
must be recorded by repo digest even though the local build topology assigns a
version tag.

Compose publishes the API only on host loopback but the container itself binds to all of its
interfaces. Set `PUNTY_OPERATOR_TOKEN` to at least 32 random characters in the uncommitted
Compose `.env` before starting either topology. The Quadlet reads the same setting from
`%h/.config/punty/environment`; create that file with mode 0600. Remote/public URLs
must use HTTPS. The health endpoint remains unauthenticated and contains no credentials.

Build the worker with `make worker-image`. The image includes only the stdlib notebook
runner module from the application package; the build performs an import smoke check so
`notebook.execute` cannot be advertised against an image that lacks its fixed entrypoint.

To use sandboxed code/test/parser tools, run the API directly on the validated Fedora host
with `PUNTY_PODMAN_EXECUTOR_ENABLED=true` and the digest-pinned worker image. Do not solve
this by mounting an unrestricted Podman/Docker socket into the API container. The API image
serves the zero-build browser workbench, including the unlock/session UI. The Electron
workbench is packaged separately from `deploy/electron/` and connects as a client.
