#!/usr/bin/env bash
# Run a per-pipeline container headless: host stdin -> container -> host stdout
# (ADR-065 §container). Self-contained twin of `loom pipeline run-container`.
#
#   echo '{"question":"...","n_subdomains":2}' | containers/run.sh > result.json
#   containers/run.sh --stub < job.json                 # offline, no network
#   PIPELINE=survey ENV_FILE=containers/loom.env containers/run.sh < job.json
#
# Config/secrets are injected via ENV_FILE (never baked). Artifacts land on the
# host at ~/outputs/loom via the /outputs bind mount. The run connects to the
# HOST's Postgres+Valkey (per ENV_FILE), so it shows up in `loom dashboard` on
# the host while it executes.
set -euo pipefail

PIPELINE="${PIPELINE:-context-package-gen}"
TAG="${TAG:-dev}"
IMAGE="${IMAGE:-loom-pipeline-${PIPELINE}:${TAG}}"
ENV_FILE="${ENV_FILE:-containers/loom.env}"
OUTPUTS="${OUTPUTS:-$HOME/outputs/loom}"
# `--userns=keep-id:uid=10001,gid=10001` maps the in-image non-root loom user
# (10001) to the host user, so artifacts written to /outputs are host-owned.
USERNS="${USERNS:-keep-id:uid=10001,gid=10001}"
# NETWORK: empty = default bridge (PG/Valkey over the tailnet). Set to `host`
# for the live litellm path on this box (litellm binds loopback). See README.
NETWORK="${NETWORK:-}"

mkdir -p "$OUTPUTS"

args=(run --rm -i)
[[ -n "$NETWORK" ]] && args+=(--network "$NETWORK")
[[ -n "$USERNS" ]] && args+=(--userns "$USERNS")
[[ -f "$ENV_FILE" ]] && args+=(--env-file "$ENV_FILE")
args+=(-v "${OUTPUTS}:/outputs:z" "$IMAGE" "$@")

exec podman "${args[@]}"
