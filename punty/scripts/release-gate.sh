#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/.." && pwd -P)
mode=portable

usage() {
  cat <<'EOF'
Usage: scripts/release-gate.sh [--full]

Run the complete portable release gate. --full additionally requires a live
PostgreSQL test database, a digest-pinned rootless Podman worker image, and the
configured local Ollama model. Set PUNTY_PODMAN_TEST_IMAGE to the worker's
repo digest (name@sha256:...).
EOF
}

while (($# > 0)); do
  case "$1" in
    --full)
      mode=full
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'unknown argument: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

cd "$repo_root"
python_bin=${PYTHON:-$repo_root/.venv/bin/python}
[[ -x $python_bin ]] || python_bin=$(command -v python3)

for command in cargo git npm; do
  command -v "$command" >/dev/null 2>&1 || {
    printf 'required release command is unavailable: %s\n' "$command" >&2
    exit 1
  }
done
[[ -d node_modules ]] || {
  printf '%s\n' 'workspace dependencies are absent; run make bootstrap first' >&2
  exit 1
}

export PYTHONPATH=$repo_root/src
if [[ $mode == full ]]; then
  export PUNTY_REQUIRE_POSTGRES_TESTS=true
  : "${PUNTY_PODMAN_TEST_IMAGE:?set PUNTY_PODMAN_TEST_IMAGE to name@sha256:...}"
  [[ $PUNTY_PODMAN_TEST_IMAGE == *@sha256:* ]] || {
    printf '%s\n' 'PUNTY_PODMAN_TEST_IMAGE must be a repo digest, not a mutable tag' >&2
    exit 1
  }
  command -v podman >/dev/null 2>&1 || {
    printf '%s\n' 'rootless Podman is required by --full' >&2
    exit 1
  }
  podman image exists "$PUNTY_PODMAN_TEST_IMAGE" || {
    printf 'worker image is unavailable: %s\n' "$PUNTY_PODMAN_TEST_IMAGE" >&2
    exit 1
  }
  # The sandboxed hook tests skip themselves when the pinned image lacks the runner,
  # so a stale digest turns a whole subsystem's coverage into silent green. A gate
  # that can skip its own evidence without saying so is worse than no gate.
  podman run --rm --entrypoint /usr/bin/test "$PUNTY_PODMAN_TEST_IMAGE" \
    -f /opt/punty-runner/hook_runner.py 2>/dev/null || {
    printf 'worker image lacks /opt/punty-runner/hook_runner.py: %s\n' \
      "$PUNTY_PODMAN_TEST_IMAGE" >&2
    printf '%s\n' 'rebuild with "make worker-image" and re-pin to the new digest' >&2
    exit 1
  }
  "$python_bin" - <<'PY'
import json
import os
import urllib.request

from tests.conftest import admin_dsn, postgres_reachable

reachable, reason = postgres_reachable(admin_dsn())
if not reachable:
    raise SystemExit(f"required PostgreSQL test service is unavailable: {reason}")
base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
model = os.getenv("PUNTY_LIVE_OLLAMA_MODEL", "qwen3:8b")
with urllib.request.urlopen(f"{base}/api/tags", timeout=3) as response:
    models = {str(item.get("model")) for item in json.load(response).get("models", [])}
if model not in models:
    raise SystemExit(f"required local Ollama model is unavailable: {model}")
PY
fi

"$python_bin" -m ruff check .
# `ruff format --check` (as opposed to `ruff format`, which rewrites files) was
# previously run by no gate anywhere in this repository -- src/ and tests/ built
# up a large, invisible formatting debt as a result.
"$python_bin" -m ruff format --check .
"$python_bin" -m mypy src/punty
# Structural regression barrier for the store/event-loop boundary: fails if a
# synchronous `<x>.store.<method>(...)` call appears directly inside `async def`
# and is not already in the accepted baseline. ruff and mypy both stay silent on
# this class of defect -- see scripts/check_offload_boundary.py's docstring.
"$python_bin" scripts/check_offload_boundary.py
"$python_bin" scripts/validate-contracts.py
"$python_bin" scripts/check-secrets.py
"$python_bin" scripts/export-openapi.py --check
"$python_bin" -m pytest -q -m 'not live'
if [[ $mode == full ]]; then
  "$python_bin" -m pytest -q -m live
fi
"$script_dir/smoke-test.sh"

npm test
npm run check
npm run build
SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-1786413600} npm run test:visual

cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --all-targets --locked
# The GPUI dependency graph is large enough that retaining both debug/test and
# release artifacts can exhaust bounded CI/worktree volumes. Those profiles have
# completed their gates above, so reclaim only their reproducible build outputs
# before constructing the release artifact that is validated below.
cargo clean --profile dev --quiet
cargo clean --profile test --quiet
cargo build --release --locked --offline -p punty-desktop
"$repo_root/deploy/desktop/validate.sh" \
  --binary "$repo_root/target/release/punty-desktop"
"$repo_root/deploy/electron/validate.sh"

git diff --check
printf 'release gate passed (%s)\n' "$mode"
