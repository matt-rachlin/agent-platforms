#!/usr/bin/env bash
set -euo pipefail

# Validate launcher/AppStream/icon metadata, then exercise a real bundle,
# staged install, and staged uninstall entirely below a temporary directory.

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
skip_bundle=false

usage() {
  cat <<'EOF'
Usage: deploy/electron/validate.sh [--metadata-only]

Options:
  --metadata-only  Validate metadata and script syntax without bundling
  -h, --help       Show this help
EOF
}

while (($# > 0)); do
  case "$1" in
    --metadata-only)
      skip_bundle=true
      shift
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

for command in bash desktop-file-validate appstreamcli xmllint realpath install python3; do
  command -v "$command" >/dev/null 2>&1 || {
    printf 'required packaging validator is unavailable: %s\n' "$command" >&2
    exit 1
  }
done

desktop-file-validate "$script_dir/dev.punty.Workbench.desktop"
# The live repository intentionally has no public homepage URL. Downgrade that
# optional metadata recommendation instead of publishing a fabricated address.
appstreamcli validate --no-net --override=url-homepage-missing=pedantic \
  "$script_dir/dev.punty.Workbench.metainfo.xml"
xmllint --noout "$script_dir/dev.punty.Workbench.svg"
bash -n "$script_dir/bundle.sh"
bash -n "$script_dir/install.sh"
bash -n "$script_dir/uninstall.sh"
bash -n "$script_dir/validate.sh"
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck "$script_dir/bundle.sh" "$script_dir/install.sh" \
    "$script_dir/uninstall.sh" "$script_dir/validate.sh"
fi

if [[ $skip_bundle == true ]]; then
  printf '%s\n' 'workbench package metadata validation passed'
  exit 0
fi

validate_tmp=$(mktemp -d /tmp/punty-workbench-package.XXXXXX)
cleanup() {
  local status=$?
  case ${validate_tmp:-} in
    /tmp/punty-workbench-package.*)
      rm -rf -- "$validate_tmp"
      ;;
  esac
  exit "$status"
}
trap cleanup EXIT INT TERM

"$script_dir/bundle.sh" --stage "$validate_tmp/stage"

# The packaged application must be the harness workbench, not Electron's
# default application shell.
[[ ! -e $validate_tmp/stage/resources/default_app.asar ]] || {
  printf '%s\n' 'staged tree still contains the Electron default application' >&2
  exit 1
}
[[ -z $(find "$validate_tmp/stage/resources/app" -name '*.map' -print -quit) ]] || {
  printf '%s\n' 'staged tree contains source maps' >&2
  exit 1
}
grep -Fq '"main": "dist/main/main.js"' "$validate_tmp/stage/resources/app/package.json" || {
  printf '%s\n' 'staged application manifest does not point at the built main process' >&2
  exit 1
}

mkdir -p "$validate_tmp/root"
"$script_dir/install.sh" --stage "$validate_tmp/stage" --prefix /usr \
  --destdir "$validate_tmp/root" --data-dir /var/lib/punty

if "$script_dir/install.sh" --stage "$validate_tmp/stage" --prefix / --dry-run >/dev/null 2>&1; then
  printf '%s\n' 'installer accepted the filesystem root as a prefix' >&2
  exit 1
fi
if "$script_dir/install.sh" --stage "$validate_tmp/stage" --prefix /usr \
  --destdir "$validate_tmp/root" --api-base-url http://198.51.100.7:8000 \
  --dry-run >/dev/null 2>&1; then
  printf '%s\n' 'installer accepted a non-loopback plaintext control-plane url' >&2
  exit 1
fi

declare -a staged=(
  "$validate_tmp/root/usr/bin/punty-workbench"
  "$validate_tmp/root/usr/lib/punty-workbench/electron"
  "$validate_tmp/root/usr/lib/punty-workbench/resources/app/dist/main/main.js"
  "$validate_tmp/root/usr/share/applications/dev.punty.Workbench.desktop"
  "$validate_tmp/root/usr/share/icons/hicolor/scalable/apps/dev.punty.Workbench.svg"
  "$validate_tmp/root/usr/share/metainfo/dev.punty.Workbench.metainfo.xml"
  "$validate_tmp/root/usr/share/licenses/punty-workbench/LICENSE"
  "$validate_tmp/root/usr/share/doc/punty-workbench/README.md"
)
for target in "${staged[@]}"; do
  [[ -f $target && ! -L $target ]] || {
    printf 'staged package file is missing or a symlink: %s\n' "$target" >&2
    exit 1
  }
done
[[ -x ${staged[0]} ]] || { printf '%s\n' 'staged launcher is not executable' >&2; exit 1; }
bash -n "${staged[0]}"

# The launcher must never serialize a credential.
if grep -Eq 'PUNTY_OPERATOR_TOKEN=[^[:space:]]' "${staged[0]}"; then
  printf '%s\n' 'launcher serialized an operator token' >&2
  exit 1
fi
grep -Fq '/var/lib/punty' "${staged[0]}" || {
  printf '%s\n' 'launcher did not record the configured data directory' >&2
  exit 1
}
desktop-file-validate "${staged[3]}"

printf '%s\n' 'operator state sentinel' >"$validate_tmp/root/operator-state"

if "$script_dir/uninstall.sh" --prefix /usr --destdir "$validate_tmp/root" >/dev/null 2>&1; then
  printf '%s\n' 'uninstaller removed files without explicit confirmation' >&2
  exit 1
fi
[[ -x ${staged[0]} ]] || {
  printf '%s\n' 'unconfirmed uninstall mutated the staged package' >&2
  exit 1
}
"$script_dir/uninstall.sh" --prefix /usr --destdir "$validate_tmp/root" --yes
for target in "${staged[@]}"; do
  [[ ! -e $target && ! -L $target ]] || {
    printf 'staged uninstall left a package file behind: %s\n' "$target" >&2
    exit 1
  }
done
[[ ! -d $validate_tmp/root/usr/lib/punty-workbench ]] || {
  printf '%s\n' 'staged uninstall left the application library directory behind' >&2
  exit 1
}
[[ $(<"$validate_tmp/root/operator-state") == 'operator state sentinel' ]] || {
  printf '%s\n' 'uninstaller changed unrelated operator state' >&2
  exit 1
}

printf '%s\n' 'workbench package validation passed'
