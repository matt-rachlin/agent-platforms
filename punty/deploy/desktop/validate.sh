#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/../.." && pwd -P)
binary=""

usage() {
  cat <<'EOF'
Usage: deploy/desktop/validate.sh [--binary PATH]

Validate launcher/AppStream/icon metadata and exercise a staged install and
uninstall entirely below a temporary directory. If --binary is supplied, also
validate the actual release executable and its dynamic links.
EOF
}

while (($# > 0)); do
  case "$1" in
    --binary)
      (($# >= 2)) || { printf '%s\n' 'missing value for --binary' >&2; exit 2; }
      binary=$2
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

for command in bash desktop-file-validate appstreamcli xmllint realpath install; do
  command -v "$command" >/dev/null 2>&1 || {
    printf 'required packaging validator is unavailable: %s\n' "$command" >&2
    exit 1
  }
done

desktop-file-validate "$script_dir/dev.punty.Desktop.desktop"
# The live repository intentionally has no public homepage URL. Downgrade that
# optional metadata recommendation instead of publishing a fabricated address.
appstreamcli validate --no-net --override=url-homepage-missing=pedantic \
  "$script_dir/dev.punty.Desktop.metainfo.xml"
xmllint --noout "$script_dir/dev.punty.Desktop.svg"
bash -n "$script_dir/install.sh"
bash -n "$script_dir/uninstall.sh"
bash -n "$script_dir/validate.sh"
bash -n "$script_dir/bundle.sh"
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck "$script_dir/install.sh" "$script_dir/uninstall.sh" \
    "$script_dir/validate.sh" "$script_dir/bundle.sh"
fi

if [[ -z $binary ]]; then
  if [[ -x $repo_root/target/release/punty-desktop ]]; then
    binary=$repo_root/target/release/punty-desktop
  elif [[ -x $repo_root/target/debug/punty-desktop ]]; then
    binary=$repo_root/target/debug/punty-desktop
  else
    binary=/usr/bin/true
  fi
fi
[[ ! -L $binary ]] || {
  printf 'binary must not be a symlink: %s\n' "$binary" >&2
  exit 2
}
binary=$(realpath "$binary")
[[ -f $binary && -x $binary ]] || {
  printf 'binary must be a regular executable, not a symlink: %s\n' "$binary" >&2
  exit 2
}

validate_tmp=$(mktemp -d /tmp/punty-desktop-package.XXXXXX)
cleanup() {
  local status=$?
  case ${validate_tmp:-} in
    /tmp/punty-desktop-package.*)
      rm -rf -- "$validate_tmp"
      ;;
  esac
  exit "$status"
}
trap cleanup EXIT INT TERM

"$script_dir/install.sh" --binary "$binary" --prefix /usr --destdir "$validate_tmp"

if "$script_dir/install.sh" --binary "$binary" --prefix / --dry-run >/dev/null 2>&1; then
  printf '%s\n' 'installer accepted the filesystem root as a prefix' >&2
  exit 1
fi
ln -s -- "$binary" "$validate_tmp/binary-link"
if "$script_dir/install.sh" --binary "$validate_tmp/binary-link" \
  --prefix /usr --destdir "$validate_tmp" --dry-run >/dev/null 2>&1; then
  printf '%s\n' 'installer accepted a symlink binary' >&2
  exit 1
fi

declare -a staged=(
  "$validate_tmp/usr/bin/punty-desktop"
  "$validate_tmp/usr/share/applications/dev.punty.Desktop.desktop"
  "$validate_tmp/usr/share/icons/hicolor/scalable/apps/dev.punty.Desktop.svg"
  "$validate_tmp/usr/share/metainfo/dev.punty.Desktop.metainfo.xml"
  "$validate_tmp/usr/share/licenses/punty-desktop/LICENSE"
  "$validate_tmp/usr/share/doc/punty-desktop/FEDORA_RUNBOOK.md"
)
for target in "${staged[@]}"; do
  [[ -f $target && ! -L $target ]] || {
    printf 'staged package file is missing or a symlink: %s\n' "$target" >&2
    exit 1
  }
done
[[ -x ${staged[0]} ]] || { printf '%s\n' 'staged binary is not executable' >&2; exit 1; }
printf '%s\n' 'operator state sentinel' >"$validate_tmp/operator-state"

if [[ $binary != /usr/bin/true ]]; then
  "$binary" --version | grep -Eq '^punty-desktop [0-9]+\.[0-9]+\.[0-9]+'
  "$binary" --help | grep -Fq 'Python control-plane base URL'
  if command -v ldd >/dev/null 2>&1; then
    if ldd "$binary" | grep -Fq 'not found'; then
      printf '%s\n' 'release binary has unresolved dynamic libraries' >&2
      ldd "$binary" >&2
      exit 1
    fi
  fi
fi

if "$script_dir/uninstall.sh" --prefix /usr --destdir "$validate_tmp" >/dev/null 2>&1; then
  printf '%s\n' 'uninstaller removed files without explicit confirmation' >&2
  exit 1
fi
[[ -x ${staged[0]} ]] || {
  printf '%s\n' 'unconfirmed uninstall mutated the staged package' >&2
  exit 1
}
"$script_dir/uninstall.sh" --prefix /usr --destdir "$validate_tmp" --yes
for target in "${staged[@]}"; do
  [[ ! -e $target && ! -L $target ]] || {
    printf 'staged uninstall left a package file behind: %s\n' "$target" >&2
    exit 1
  }
done
[[ $(<"$validate_tmp/operator-state") == 'operator state sentinel' ]] || {
  printf '%s\n' 'uninstaller changed unrelated operator state' >&2
  exit 1
}

printf '%s\n' 'desktop package validation passed'
