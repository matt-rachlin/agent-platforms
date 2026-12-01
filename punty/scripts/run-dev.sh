#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
if [[ -f .env ]]; then
  set -a
  source .env
  set +a
fi
PUNTY_CHILD_PIDS=()
cleanup() {
  local child_pid
  for child_pid in "${PUNTY_CHILD_PIDS[@]}"; do
    kill "${child_pid}" 2>/dev/null || true
  done
  wait "${PUNTY_CHILD_PIDS[@]}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM
if [[ -x .venv/bin/python ]]; then
  PUNTY_PYTHON=.venv/bin/python
else
  PUNTY_PYTHON=python3
fi
PYTHONPATH=src "${PUNTY_PYTHON}" -m uvicorn punty.api.app:create_app --factory --reload --timeout-graceful-shutdown 2 --host "${PUNTY_HOST:-127.0.0.1}" --port "${PUNTY_PORT:-8000}" &
PUNTY_CHILD_PIDS+=("$!")
# The Electron workbench is a separate desktop client; start it with
# `npm --workspace @punty/electron run dev` once this API is up.
wait -n "${PUNTY_CHILD_PIDS[@]}"
