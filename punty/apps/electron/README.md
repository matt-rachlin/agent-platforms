# Electron host

Thin host boundary for the shared Punty renderer runtime. It never starts a
backend service and exposes no filesystem, Git, shell, process, credential, generic
IPC, or arbitrary URL API. Backend services use the same generated service clients
and projection store as the browser host.

Live mode loads from `app://punty` and expects `PUNTY_API_BASE_URL` to be
loopback HTTP (default `http://127.0.0.1:8000`) or HTTPS. Electron main validates the
host-owned operator token before narrowly injecting bearer authentication into the
trusted window's canonical API and event-stream requests; the renderer never receives
the credential. When `PUNTY_OPERATOR_TOKEN` is not set, `PUNTY_DATA_DIR` must name
the same backend data directory that owns the current-user-only mode-0400/0600
`operator-token` file; do not rely on the Electron npm workspace's current directory
matching the backend process.

The renderer bootstrap intentionally contains no final product layout or domain
widgets. Integration supplies the authoritative registries and `WidgetContext`
dependencies from shared packages.
