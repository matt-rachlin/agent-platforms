#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${ROOT}/local/system-info"
mkdir -p "${OUT_DIR}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
JSON_OUT="${OUT_DIR}/system-info-${STAMP}.json"
MD_OUT="${OUT_DIR}/system-info-${STAMP}.md"
LATEST_JSON="${OUT_DIR}/latest.json"
LATEST_MD="${OUT_DIR}/latest.md"

cd "${ROOT}"
export PYTHONPATH="${ROOT}/src"
# The CLI imports the API's dependency graph, which lives in the project venv. Falling back
# to a bare python3 here fails with ModuleNotFoundError on any host that has not installed
# those dependencies globally, which is every host. Mirrors scripts/release-gate.sh.
python_bin="${PYTHON:-${ROOT}/.venv/bin/python}"
[[ -x ${python_bin} ]] || python_bin="$(command -v python3)"

"${python_bin}" -m punty.cli doctor --json > "${JSON_OUT}"
cp "${JSON_OUT}" "${LATEST_JSON}"

"${python_bin}" - "${JSON_OUT}" "${MD_OUT}" <<'PYCODE'
import json, sys
from pathlib import Path
source, target = map(Path, sys.argv[1:])
data = json.loads(source.read_text())
lines = [
    "# Punty Local System Report",
    "",
    "> Review before sharing. It omits environment variables and secret values, but command output can still contain hostnames or local paths.",
    "",
    "## System",
]
for key, value in data["system"].items():
    lines.append(f"- **{key}:** `{value}`")
lines += ["", "## Tools"]
for name, result in data["tools"].items():
    lines.append(f"### {name}")
    lines.append(f"- available: `{result.get('available', False)}`")
    if result.get("path"):
        lines.append(f"- path: `{result['path']}`")
    if result.get("returncode") is not None:
        lines.append(f"- return code: `{result['returncode']}`")
    if result.get("stdout"):
        lines += ["", "```text", result["stdout"], "```"]
    if result.get("stderr"):
        lines += ["", "```text", result["stderr"], "```"]
lines += ["", "## Ports"]
for port, result in data["ports"].items():
    lines.append(f"- `{port}`: {'available' if result['available'] else 'in use'}")
lines += ["", "## Paths"]
for key, value in data.get("paths", {}).items():
    lines.append(f"- **{key}:** `{value}`")
lines += ["", "## Summary", "", "```json", json.dumps(data["summary"], indent=2), "```", ""]
target.write_text("\n".join(lines))
PYCODE

# Commands are deliberately read-only and avoid environment/secret dumps.
commands=(
  "cat /etc/os-release"
  "uname -a"
  "lscpu"
  "free -h"
  "lsmem --summary 2>/dev/null"
  "df -hT ."
  "lsblk -o NAME,TYPE,FSTYPE,SIZE,MOUNTPOINTS 2>/dev/null"
  "id"
  "grep -E '^${USER:-nobody}:' /etc/subuid /etc/subgid 2>/dev/null"
  "stat -fc '%T' /sys/fs/cgroup 2>/dev/null"
  "loginctl show-session ${XDG_SESSION_ID:-__none__} -p Type -p Desktop -p Remote -p State 2>/dev/null"
  "hyprctl monitors -j 2>/dev/null"
  "wlr-randr 2>/dev/null"
  "xrandr --current 2>/dev/null"
  "lspci -nnk 2>/dev/null | grep -A3 -Ei 'VGA|3D|Display'"
  "podman version 2>/dev/null"
  "podman info --debug 2>/dev/null"
  "podman system connection list 2>/dev/null"
  "podman unshare cat /proc/self/uid_map 2>/dev/null"
  "nvidia-smi 2>/dev/null"
  "nvidia-ctk --version 2>/dev/null"
  "ollama --version 2>/dev/null"
  "ollama list 2>/dev/null"
  "getenforce 2>/dev/null"
  "sestatus 2>/dev/null"
  "systemctl --user is-system-running 2>/dev/null"
  "systemctl --user list-unit-files 'punty*' 2>/dev/null"
  "ss -ltn 2>/dev/null | grep -E ':(8000|5180|5432|4222|8222|11434|8001)\\b'"
)

{
  echo
  echo "## Supplemental commands"
  echo
  for cmd in "${commands[@]}"; do
    echo "### \`${cmd}\`"
    echo '```text'
    timeout 15s bash -lc "${cmd}" 2>&1 | sed -E "s#${HOME}#~#g" || true
    echo '```'
    echo
  done
} >> "${MD_OUT}"
cp "${MD_OUT}" "${LATEST_MD}"

printf 'Wrote:\n  %s\n  %s\n' "${JSON_OUT}" "${MD_OUT}"
printf 'Claude Code should now read local/system-info/latest.md and local/CLAUDE_LOCAL_FINISH_PROMPT.md\n'
