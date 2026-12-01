#!/usr/bin/env bash
# Build the loom runtime image + a per-pipeline image (ADR-065 §container).
# Self-contained (no venv needed) — the ergonomic twin of `loom pipeline build`.
#
#   containers/build.sh                       # runtime + context-package-gen
#   containers/build.sh survey                # runtime + a different pipeline
#   PIPELINE=deep-research TAG=v1 containers/build.sh
#
# Run from the repo root (the build context must hold pyproject.toml/uv.lock/src).
set -euo pipefail

PIPELINE="${1:-${PIPELINE:-context-package-gen}}"
TAG="${TAG:-dev}"
RUNTIME_IMAGE="${RUNTIME_IMAGE:-loom-runtime:dev}"
PIPELINE_IMAGE="loom-pipeline-${PIPELINE}:${TAG}"

# Resolve the repo root from this script's location so it works from anywhere.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo ">> building runtime image ${RUNTIME_IMAGE}" >&2
podman build -f containers/Containerfile.loom-runtime -t "${RUNTIME_IMAGE}" .

echo ">> building pipeline image ${PIPELINE_IMAGE}" >&2
podman build -f containers/Containerfile.pipeline \
    --build-arg "LOOM_RUNTIME_IMAGE=${RUNTIME_IMAGE}" \
    --build-arg "LOOM_PIPELINE=${PIPELINE}" \
    -t "${PIPELINE_IMAGE}" .

echo ">> built ${RUNTIME_IMAGE} and ${PIPELINE_IMAGE}" >&2
podman images --format '{{.Repository}}:{{.Tag}}  {{.Size}}' \
    | grep -E "loom-runtime|loom-pipeline-${PIPELINE}" || true
