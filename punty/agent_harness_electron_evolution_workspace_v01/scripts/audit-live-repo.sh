#!/usr/bin/env bash
set -euo pipefail
ROOT="${1:-.}"
cd "$ROOT"
OUT="docs/implementation/ELECTRON_EVOLUTION_LIVE_AUDIT_RAW.txt"
mkdir -p "$(dirname "$OUT")"
{
  echo "# Agent Harness Electron Evolution Live Audit"
  echo
  echo "## Git"
  git status --short --branch || true
  git rev-parse HEAD 2>/dev/null || true
  echo
  echo "## Skills references"
  rg -n -i '\bskill(s)?\b|slash command|skill\.invoke' . --glob '!node_modules' --glob '!.git' || true
  echo
  echo "## Hooks references"
  rg -n -i '\bhook(s)?\b|before_model|after_model|before_agent|after_agent|wrap_tool|wrap_model' . --glob '!node_modules' --glob '!.git' || true
  echo
  echo "## Git/worktree references"
  rg -n -i 'worktree|git init|git\.diff|private repo|integration branch|promotion gate' . --glob '!node_modules' --glob '!.git' || true
  echo
  echo "## Frontend architecture references"
  rg -n -i 'widgetregistry|widget registry|layout manifest|config page registry|transcript renderer|electron' apps packages src docs 2>/dev/null || true
  echo
  echo "## Schemas and migrations"
  find . -maxdepth 5 \( -path '*/schemas/*' -o -path '*/migrations/*' \) -type f | sort || true
  echo
  echo "## API"
  find . -maxdepth 5 -iname '*openapi*' -o -iname '*api*.json' | sort || true
} > "$OUT"
echo "Wrote $OUT"
