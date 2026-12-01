# Electron security contract

- `contextIsolation: true`, `sandbox: true`, and `nodeIntegration: false` are fixed.
- `webviewTag` and insecure mixed content are disabled.
- New windows, top-level navigation, webviews, downloads, and all permission requests
  are denied by default.
- The renderer is served from the privileged `app://punty` origin and receives
  a strict CSP with no inline script/style and one exact validated control-plane origin.
- The operator bearer token remains in Electron main. It is read only from
  `PUNTY_OPERATOR_TOKEN` or a current-user-owned regular mode-0400/0600
  `PUNTY_DATA_DIR/operator-token`, validated against the backend, and attached only
  to explicit method-and-route pairs from the single trusted application window.
- Preload exposes four exact namespaces: app metadata, window controls, bounded
  notifications, and lifecycle subscription.
- There is no renderer-visible generic `invoke`/`send`, shell, process, filesystem,
  Git, credential, service-launch, or arbitrary URL method.
- IPC handlers authenticate the sender against the single application window and
  validate notification payload size and control characters.
- HTML artifacts are not supported by this bridge. They must use a separately
  partitioned, sandboxed, zero-capability frame with no preload.
