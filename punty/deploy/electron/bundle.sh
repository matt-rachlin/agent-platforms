#!/usr/bin/env bash
set -euo pipefail

# Stage a self-contained Electron workbench tree from the repository build
# outputs. The staged tree contains the Electron runtime plus the already
# bundled main/preload/renderer artifacts; it never contains npm workspace
# sources, node_modules, or an operator credential.

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/../.." && pwd -P)
stage=""
runtime="$repo_root/node_modules/electron/dist"
application="$repo_root/apps/electron"

usage() {
  cat <<'EOF'
Usage: deploy/electron/bundle.sh --stage PATH [OPTIONS]

Stage the packaged Electron workbench below an empty or absent directory.

Options:
  --stage PATH       Destination directory to create (required)
  --runtime PATH     Electron runtime dist (default: node_modules/electron/dist)
  --application PATH Electron workspace root (default: apps/electron)
  -h, --help         Show this help

The workbench must already be built:

  npm --workspace @punty/electron run build
EOF
}

while (($# > 0)); do
  case "$1" in
    --stage)
      (($# >= 2)) || { printf '%s\n' 'missing value for --stage' >&2; exit 2; }
      stage=$2
      shift 2
      ;;
    --runtime)
      (($# >= 2)) || { printf '%s\n' 'missing value for --runtime' >&2; exit 2; }
      runtime=$2
      shift 2
      ;;
    --application)
      (($# >= 2)) || { printf '%s\n' 'missing value for --application' >&2; exit 2; }
      application=$2
      shift 2
      ;;
    -h|--help)
      usage
      exit
      ;;
    *)
      printf 'unknown argument: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

[[ -n $stage ]] || { usage >&2; exit 2; }
[[ $stage == /* && $stage != / && $stage != *'/../'* && $stage != */.. ]] || {
  printf 'stage must be an absolute non-root path without parent traversal: %s\n' "$stage" >&2
  exit 2
}
stage=${stage%/}
[[ ! -L $stage ]] || { printf 'stage must not be a symlink: %s\n' "$stage" >&2; exit 2; }
if [[ -e $stage ]]; then
  [[ -d $stage ]] || { printf 'stage exists and is not a directory: %s\n' "$stage" >&2; exit 2; }
  [[ -z $(ls -A -- "$stage") ]] || {
    printf 'stage directory is not empty: %s\n' "$stage" >&2
    exit 2
  }
fi

[[ -d $runtime && ! -L $runtime ]] || {
  printf 'electron runtime is unavailable: %s\n' "$runtime" >&2
  printf '%s\n' 'run: npm install' >&2
  exit 1
}
[[ -f $runtime/electron && -x $runtime/electron ]] || {
  printf 'electron runtime executable is missing: %s\n' "$runtime/electron" >&2
  exit 1
}

declare -a required=(
  "$application/dist/main/main.js"
  "$application/dist/main/preload.cjs"
  "$application/dist/renderer/index.html"
)
for artifact in "${required[@]}"; do
  [[ -f $artifact && ! -L $artifact ]] || {
    printf 'built workbench artifact is missing: %s\n' "$artifact" >&2
    printf '%s\n' 'run: npm --workspace @punty/electron run build' >&2
    exit 1
  }
done

version=$(
  APPLICATION_PACKAGE="$application/package.json" python3 - <<'PY'
import json
import os

with open(os.environ["APPLICATION_PACKAGE"], encoding="utf-8") as handle:
    package = json.load(handle)
version = str(package.get("version", ""))
if not version:
    raise SystemExit("electron package.json has no version")
print(version)
PY
)

mkdir -p -- "$stage"
# Copy the runtime without preserving ownership so the tree can be staged and
# installed by an unprivileged operator.
cp -R -- "$runtime/." "$stage/"
# The default Electron application must never survive into a packaged tree; the
# harness application below resources/app replaces it.
rm -f -- "$stage/resources/default_app.asar"
rm -rf -- "$stage/resources/app"
mkdir -p -- "$stage/resources/app"
cp -R -- "$application/dist" "$stage/resources/app/dist"
# Source maps are development aids and are not part of the deployed surface.
find "$stage/resources/app/dist" -type f -name '*.map' -delete

VERSION="$version" python3 - "$stage/resources/app/package.json" <<'PY'
import json
import os
import sys

manifest = {
    "name": "punty-workbench",
    "productName": "Punty Workbench",
    "version": os.environ["VERSION"],
    "private": True,
    "type": "module",
    "main": "dist/main/main.js",
}
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY

# The setuid sandbox helper cannot be installed setuid by an unprivileged
# operator and Electron uses the unprivileged user-namespace sandbox on this
# platform. Removing it prevents Chromium from selecting a helper it cannot use.
rm -f -- "$stage/chrome-sandbox"

chmod 0755 -- "$stage/electron" "$stage/chrome_crashpad_handler"

printf 'staged Punty Workbench %s at %s\n' "$version" "$stage"
