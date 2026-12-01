# Loom pipeline containers — the headless deploy story (ADR-065 §container)

Mode-B packaging: a base **`loom-runtime`** image + per-pipeline
**`loom-pipeline-<name>`** images that run a pipeline headless — JSON job on
stdin, JSON result on stdout, artifacts on a mounted volume. The container
connects to the **host's** Postgres + Valkey, so a headless job is watchable in
`loom dashboard` on the host exactly like an interactive run — the ADR-065
**unification** across the container boundary.

```
echo '{"question":"...","n_subdomains":2}' \
  | podman run -i --env-file containers/loom.env -v ~/outputs/loom:/outputs:z \
      loom-pipeline-context-package-gen:dev \
  > result.json
#   stdout -> result.json     artifacts -> ~/outputs/loom/<run_id>/
#   run_id -> host's loom event store (loom dashboard shows it live)
```

## Images

| Image | What | Built from |
|---|---|---|
| `loom-runtime:dev` | base: Python 3.12 + uv + `uv sync --frozen --no-dev` of the loom project behind the `loom` CLI; non-root user `loom` (uid 10001) | `Containerfile.loom-runtime` |
| `loom-pipeline-<name>:dev` | FROM runtime; pins one pipeline (`LOOM_PIPELINE`); entrypoint `loom pipeline run "$LOOM_PIPELINE"` (stdin→stdout) | `Containerfile.pipeline` |

Both base images are **digest-pinned** (`python:3.12-slim`, `ghcr.io/astral-sh/uv:0.10.6`)
so a rebuild is reproducible. Size: ~316 MB (runtime), ~331 MB reported per image
(the per-pipeline image is two thin env/entrypoint layers on top of the shared
runtime — near-zero marginal size).

## Build

Two equivalent paths — pick either:

```bash
# (a) the CLI verb (wraps podman build):
loom pipeline build                                  # runtime + context-package-gen
loom pipeline build --pipeline survey --tag v1       # a different pipeline / tag
loom pipeline build --runtime-only                   # just the base image

# (b) the self-contained script (no venv needed — good on a deploy host):
containers/build.sh                                  # runtime + context-package-gen
PIPELINE=survey TAG=v1 containers/build.sh

# (c) raw podman, from the repo root:
podman build -f containers/Containerfile.loom-runtime -t loom-runtime:dev .
podman build -f containers/Containerfile.pipeline \
    --build-arg LOOM_PIPELINE=context-package-gen \
    -t loom-pipeline-context-package-gen:dev .
```

> **The CLI verbs (`loom pipeline build` / `loom pipeline run-container`) are the
> primary path** — they keep container packaging inside the same CLI as the
> interactive verbs. `build.sh` / `run.sh` are the venv-free ergonomic twins for
> a deploy host that only has podman. Both wrap the same `podman` invocations.

## Run a job

Config/secrets are **injected at run, never baked**. Copy the env template and
fill it in (it is gitignored):

```bash
cp containers/loom.env.example containers/loom.env
# edit LOOM_PG_DSN / LOOM_REDIS_URL / LOOM_LITELLM_URL / LITELLM_MASTER_KEY
```

```bash
# (a) CLI verb:
echo '{"question":"...","n_subdomains":2}' | loom pipeline run-container > result.json
echo '{"question":"...","n_subdomains":2}' | loom pipeline run-container --stub

# (b) script:
echo '{"question":"...","n_subdomains":2}' | containers/run.sh > result.json

# (c) raw podman:
echo '{"question":"...","n_subdomains":2}' | podman run -i \
    --userns=keep-id:uid=10001,gid=10001 \
    --env-file containers/loom.env \
    -v ~/outputs/loom:/outputs:z \
    loom-pipeline-context-package-gen:dev \
  > result.json
```

**Exit codes** (ADR-065 §2, propagated through podman): `0` ok · `2` bad input ·
`1` failed/errored · `3` budget-exceeded.

### Where things land

- **stdout** — the result JSON: `{output, artifacts, status, cost, run_id, trust}`.
  All diagnostics go to **stderr**, so stdout is clean machine-parseable JSON.
- **Artifacts** — `~/outputs/loom/<run_id>/` on the host (the `/outputs` bind
  mount + `LOOM_ARTIFACT_ROOT=/outputs` baked in the image): `context-package.md`,
  a `subdomain-*.md` per fan-out worker, `manifest.json`, and content-addressed
  `blobs/`. `--userns=keep-id:uid=10001,gid=10001` maps the in-image non-root
  `loom` user onto the host user so these files are **host-owned** (writable back).
- **The run in the host dashboard** — the job emits its event log to the host's
  Postgres+Valkey, so **`loom dashboard`** on the host shows the run and its
  fan-out tree (`decompose`, per-subdomain `gather`, `synthesize`) live while the
  container executes, and `EventStore.list_runs()` lists the `run_id` afterward.

## Config / secrets (never baked)

| Env | Purpose | Value on this box |
|---|---|---|
| `LOOM_PG_DSN` | host event store (the unification) | `postgresql://m@100.64.0.10:5432/loom` |
| `LOOM_REDIS_URL` | host Valkey live fan-out | `redis://100.64.0.10:6379/0` |
| `LAB_VALKEY_PASSWORD[_FILE]` | Valkey AUTH (host-scoped splice) | unset (host Valkey is open) |
| `LOOM_LITELLM_URL` | litellm proxy for the live LLM path | see networking note below |
| `LITELLM_MASTER_KEY` | litellm key | `cs use LITELLM_MASTER_KEY -- …` / env-file |

`100.64.0.10` is the host's tailnet IP — the lab's documented container→host
pattern. Prefer `cs use LITELLM_MASTER_KEY -- …` over writing the key into
`loom.env` where you can.

### Networking on m-box (a real constraint — read this)

- **Postgres (5432) + Valkey (6379)** bind the tailnet IP, so a **bridge-network**
  container reaches them at `100.64.0.10` directly. The event-store unification
  and `--stub` runs work over the default bridge with full network isolation.
- **litellm (4000) binds loopback only** on this box, so it is **not** reachable
  from a bridge-network container. For the **live LLM path** you must either:
  1. run with **`--network=host`** and `LOOM_LITELLM_URL=http://127.0.0.1:4000`
     (what the verified live run used — `containers/run.sh` takes `NETWORK=host`),
     or
  2. bind litellm to the tailnet and use `http://100.64.0.10:4000` (keeps the
     container on the isolated bridge network — preferred once litellm is rebound).
- Use **`--stub`** to run the whole workflow offline (no litellm, no token spend)
  while still exercising the real event-sourced path end-to-end.

### Host prerequisite (one-time): pg_hba for db `loom`

The container connects to the host's `loom` db over the tailnet. Postgres needs a
`pg_hba.conf` entry for that source (mirrors the existing `litellm`/`lab`/`mlflow`
container→host trust lines):

```
host    loom    m    10.88.0.0/16       trust
host    loom    m    100.64.0.10/32   trust
```

Then `SELECT pg_reload_conf();`. (Rootless podman NATs container outbound through
the host tailnet IP, so Postgres sees the source as `100.64.0.10`.)

## Governance (ADR-039 / ADR-050 / ADR-013)

- **Containerization invariant at the workflow level (ADR-039).** A pipeline
  container *is* the ADR-039 invariant applied to a whole composition of callable
  agents — the deployable unit is the pinned workflow, and **secrets are injected,
  not baked** (config lives in env/mounts; the image is reproducible + shareable).
- **The container boundary is defense-in-depth, not the only gate.** A container
  job's tool calls still gate through the **same authz + confirmation path** — the
  worker *inside* the container enforces ADR-013 authz and the confirmation gate
  (a controller `inject` can never approve a gated tool; `dispatch_tool`'s authz
  check runs regardless of command source). The container isolates blast radius;
  it does not replace the in-worker gate.
- **Trust ceiling (ADR-050 §2a).** A cloud-orchestrated run's result caps at
  `validity_passed`; a pure-local/stub run carries `local`. A *verified* result
  needs the delocalize or distillation path. The `trust` field in the result JSON
  reports which applied.
- **Deployable-pipeline method invariant.** A pipeline claiming "deployable" needs
  a pre-registered eval (design gap #7), exactly as a deployable agent does — a
  demo run is not a ship gate.

## OPEN — hardening deferred (later)

- **SELinux `:z` relabel** — the `-v …:z` flag relabels the bind mount for SELinux
  (enforcing on this box). A shared/again-mounted volume may want `:Z` (private)
  or a dedicated label; revisit under a multi-tenant deploy.
- **gVisor (`runsc`) runtime** — run pipeline containers under the lab's gVisor
  runtime (as `container_runner` does for lab experiments) for kernel-level
  isolation: `podman run --runtime=runsc …`. Not wired here.
- **Digest pinning of the pipeline image itself** — base images are digest-pinned;
  publishing `loom-pipeline-<name>` to a registry by digest (+ an SBOM) is the next
  reproducibility step.
- **litellm on the tailnet** — rebind litellm off loopback so the live path runs on
  the isolated bridge network without `--network=host`.
- **Remote deploy / scheduling** — `loom pipeline serve` (served mode) + cron/
  webhook triggers + gpuw offload are design gaps #9/#11, not built here.
