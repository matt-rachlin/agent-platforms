#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${ROOT}/dist/punty-bootstrap.zip"
mkdir -p "${ROOT}/dist"
rm -f "${OUT}"
cd "${ROOT}"
zip -qr "${OUT}" . \
  -x '.git/*' '.venv/*' 'node_modules/*' '.local/*' 'dist/*' '.system-info/*' '*.pyc' '__pycache__/*'
echo "${OUT}"
