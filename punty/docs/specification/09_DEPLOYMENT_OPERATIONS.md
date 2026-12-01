# 09 — Deployment and Operations

## 1. V1 installation target

Fedora workstation, rootless user deployment.

Recommended packaging:

- Podman Compose for development;
- systemd Quadlet units for installed local service;
- one product command to initialize, start, stop, update, backup, and diagnose.

## 2. Deployment topology

```text
Browser / CLI
      │
      ▼
Reverse Proxy / Core API Container
      ├── frontend assets
      ├── API/realtime
      ├── control plane
      ├── scheduler/projections
      ├── model/tool gateways
      └── context/memory services
              │
      ┌───────┼─────────┐
      ▼       ▼         ▼
 Runtime    Postgres   NATS
 Workers
      │
      ▼
Execution Manager
      │
      ├── rootless sandbox containers
      ├── local CPU/GPU worker
      └── remote worker adapters

Core also mounts:
- LanceDB volume
- artifact store
- workspace root
```

The executor should use a Unix-domain API with strict authentication and a narrow schema. Do not give the core or sandbox containers an unrestricted container socket.

## 3. Service units

- `punty-core`
- `punty-runtime-worker@N`
- `punty-executor`
- `punty-postgres`
- `punty-nats`
- optional local inference unit(s)

## 4. Volumes

- `/var/lib/punty/postgres`
- `/var/lib/punty/lancedb`
- `/var/lib/punty/artifacts`
- `/var/lib/punty/workspaces`
- `/var/lib/punty/backups`
- `/etc/punty` or user config equivalent

Use rootless user paths in default install.

## 5. Configuration

Configuration precedence:

1. immutable defaults;
2. installed config;
3. workspace config;
4. explicit run override;
5. operator command where permitted.

Configuration is validated and versioned. Effective config is captured in run manifest.

## 6. Secrets

Initial backend requirements:

- values encrypted at rest;
- master key outside application database;
- file permissions restricted;
- references, not values, in definitions;
- temporary leases;
- rotation metadata;
- redaction in logs/events;
- diagnostic command verifies configuration without printing values.

Allow adapters for OS keyring, Vault, or other KMS later.

## 7. Health and readiness

Each service exposes:

- liveness;
- readiness;
- version/build;
- dependency health;
- migration state;
- queue lag;
- worker capacity;
- model/provider state;
- disk capacity warnings.

Core readiness fails if PostgreSQL is unavailable. It may report degraded readiness for LanceDB/provider outages.

## 8. Observability

Use OpenTelemetry traces and structured logs.

Minimum metrics:

- command rate/error;
- active runs/agents/tasks;
- event append/projection lag;
- NATS queue depth;
- runtime worker leases;
- model latency/errors/tokens/cost;
- tool/execution latency/errors;
- sandbox startup time;
- CPU/RAM/GPU use;
- artifact bytes;
- context size/retrieval latency;
- approval wait time.

## 9. Logging

Structured JSON logs with:

- timestamp;
- level;
- service;
- event/message;
- trace/span;
- workspace/run/task/agent;
- correlation/causation;
- error code.

No prompts, file contents, or secrets by default. Content logging is opt-in and policy controlled.

## 10. Backup

- daily PostgreSQL backup;
- artifact/object incremental backup;
- workspace snapshot;
- config/definitions export;
- backup verification;
- documented restore;
- operator command to create a portable workspace export.

## 11. Updates and migrations

- versioned container images;
- database migration preflight;
- backup before migration;
- health check after migration;
- rollback strategy documented per release;
- definitions/events remain backward readable.

## 12. Diagnostics

Provide `punty doctor` to check:

- versions;
- service health;
- filesystem permissions;
- Podman/rootless support;
- PostgreSQL/NATS;
- workspace mount;
- executor socket;
- local GPU/model servers;
- provider credentials without exposing them;
- available disk/RAM;
- migration consistency.

## 13. Development mode

`just dev` should start:

- PostgreSQL;
- NATS;
- core API with reload;
- runtime worker;
- frontend dev server;
- fake provider;
- fake executor or safe local sandbox.

External paid providers are disabled by default in tests.
