#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-standard}"
cd "$ROOT"

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }

EXTRAS=(dev agents)
SKIP_NPM=false
case "$MODE" in
  standard|--dependencies-only) ;;
  --minimal) EXTRAS=(dev) ;;
  --python-only) SKIP_NPM=true ;;
  --full) EXTRAS=(dev agents production) ;;
  *)
    echo "usage: $0 [standard|--minimal|--python-only|--full|--dependencies-only]" >&2
    exit 2
    ;;
esac

sync_with_uv() {
  local args=(sync)
  for extra in "${EXTRAS[@]}"; do args+=(--extra "$extra"); done
  uv "${args[@]}"
}

install_with_pip() {
  [[ -d .venv ]] || python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  local spec=".[${EXTRAS[*]}]"
  spec="${spec// /,}"
  .venv/bin/python -m pip install -e "$spec"
}

if command -v uv >/dev/null; then
  [[ -d .venv ]] || uv venv .venv
  if ! sync_with_uv; then
    if [[ " ${EXTRAS[*]} " == *" production "* ]]; then
      echo "full dependency resolution failed; refusing to pretend production extras are installed" >&2
      exit 1
    fi
    echo "agent extras could not be resolved; installing the tested development baseline only" >&2
    EXTRAS=(dev)
    sync_with_uv
  fi
else
  echo "uv not found; using standard venv + pip"
  if ! install_with_pip; then
    if [[ " ${EXTRAS[*]} " == *" production "* ]]; then
      exit 1
    fi
    echo "agent extras could not be installed; installing the tested development baseline only" >&2
    EXTRAS=(dev)
    install_with_pip
  fi
fi

if command -v npm >/dev/null && [[ "$SKIP_NPM" == false ]]; then
  if ! npm install; then
    echo "npm install failed (network or registry unavailable). The functional static workbench remains available." >&2
  fi
fi

mkdir -p .local/data .local/workspaces .local/artifacts local/system-info
[[ -f .env ]] || cp .env.example .env
./scripts/collect-system-info.sh || true

PY="python3"
[[ -x .venv/bin/python ]] && PY=".venv/bin/python"
export PYTHONPATH="$ROOT/src"
"$PY" scripts/validate-contracts.py
"$PY" -m pytest -q

cat <<MSG

Bootstrap complete.

Start the tested demo:
  source .venv/bin/activate
  make dev-api

Then open:
  http://127.0.0.1:8000

Start Claude Code with:
  Read prompts/CLAUDE_CODE_KICKOFF.md and carry it out.
MSG
