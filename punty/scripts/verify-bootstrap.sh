#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT/src"
python -m compileall -q src
python scripts/validate-contracts.py
python scripts/check-secrets.py
pytest -q
./scripts/smoke-test.sh
python scripts/export-openapi.py >/dev/null
python -m punty.cli doctor || true
printf '\nBootstrap verification complete.\n'
