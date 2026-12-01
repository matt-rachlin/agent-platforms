#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p local/system-info docs/implementation
[[ -d .git ]] || git init
[[ -f .env ]] || cp .env.example .env
./scripts/collect-system-info.sh || true
export PYTHONPATH="$ROOT/src"
python scripts/validate-contracts.py
pytest -q
./scripts/smoke-test.sh
cat <<'EOF'

Workspace prepared.

Start Claude Code in this directory and give it:
  local/CLAUDE_LOCAL_FINISH_PROMPT.md

Claude should first read:
  CLAUDE.md
  BUILD_STATUS.md
  TASKS.md
  local/system-info/latest.md
EOF
