# Local Acceptance Checklist

## Baseline

- [ ] `make test-backend` passes.
- [ ] React dependencies install and `npm run build` passes.
- [ ] Static and React workbenches render at 2560×1440 (the probe-confirmed display size) without clipping or unused external bands.
- [ ] Canonical event-chain verification passes after a full run.

## PostgreSQL / events / NATS

- [ ] Migrations apply to an empty database and an upgraded database.
- [ ] State transition and outbox event are atomic.
- [ ] SSE reconnect deduplicates and resumes sequence correctly.
- [ ] JetStream redelivery does not duplicate state transitions.
- [ ] Dead-letter behavior is inspectable.

## Agent runtime

- [ ] Root graph checkpoints to PostgreSQL.
- [ ] Dynamic child agent is validated and capability-attenuated.
- [ ] Approval interrupt survives process restart and resumes correctly.
- [ ] Failed parallel branch resumes without rerunning successful branches unnecessarily.
- [ ] Agent and team topology appears correctly in UI.

## Execution security

- [ ] Rootless Podman only.
- [ ] Non-root container UID/GID.
- [ ] Read-only root filesystem.
- [ ] No privileged mode or unrestricted host socket.
- [ ] Required Linux capabilities dropped.
- [ ] SELinux enforcing and mount labels correct.
- [ ] CPU/RAM/PID/disk/time limits proven.
- [ ] Egress denied by default and allowlist/approval proven.
- [ ] Secrets are short-lived, redacted, revoked, and removed at teardown.
- [ ] Path traversal and symlink escape tests pass.
- [ ] Cancellation kills process tree and cleans sandbox.
- [ ] Workspace diff and artifacts captured before cleanup.

## Models / GPU

- [ ] Live cloud/OpenAI-compatible route works with redacted telemetry.
- [ ] Local route works and reports health/capabilities.
- [ ] Fallback records every attempt.
- [ ] Cost/token attribution reaches the correct run/agent/model request.
- [ ] GPU lease prevents overcommit.

## Operations

- [ ] Quadlet/user-systemd starts on login and restarts failed services.
- [ ] Health/readiness checks are meaningful.
- [ ] Backup and restore are tested.
- [ ] Clean shutdown preserves checkpoints and drains workers.
- [ ] `punty doctor` explains every missing dependency.
