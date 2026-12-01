#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/../.." && pwd -P)
binary=""
prefix=/usr/local
destdir=""
dry_run=false

usage() {
  cat <<'EOF'
Usage: deploy/desktop/install.sh --binary PATH [OPTIONS]

Install the prebuilt native desktop and its launcher metadata.

Options:
  --binary PATH    Release binary to install (required; must be a regular executable)
  --prefix PATH    Installation prefix (default: /usr/local)
  --destdir PATH   Stage below an existing absolute directory
  --dry-run        Print the exact target files without writing them
  -h, --help       Show this help

Examples:
  deploy/desktop/install.sh --binary target/release/punty-desktop
  deploy/desktop/install.sh --binary target/release/punty-desktop --prefix "$HOME/.local"
  deploy/desktop/install.sh --binary target/release/punty-desktop \
    --prefix /usr --destdir /tmp/punty-package-root
EOF
}

while (($# > 0)); do
  case "$1" in
    --binary)
      (($# >= 2)) || { printf '%s\n' 'missing value for --binary' >&2; exit 2; }
      binary=$2
      shift 2
      ;;
    --prefix)
      (($# >= 2)) || { printf '%s\n' 'missing value for --prefix' >&2; exit 2; }
      prefix=$2
      shift 2
      ;;
    --destdir)
      (($# >= 2)) || { printf '%s\n' 'missing value for --destdir' >&2; exit 2; }
      destdir=$2
      shift 2
      ;;
    --dry-run)
      dry_run=true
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

[[ -n $binary ]] || { usage >&2; exit 2; }
[[ $prefix == /* && $prefix != / && $prefix != *'/../'* && $prefix != */.. ]] || {
  printf 'prefix must be an absolute non-root path without parent traversal: %s\n' "$prefix" >&2
  exit 2
}
prefix=${prefix%/}

if [[ -n $destdir ]]; then
  [[ $destdir == /* && $destdir != / && -d $destdir && ! -L $destdir ]] || {
    printf 'destdir must be an existing absolute non-root directory, not a symlink: %s\n' "$destdir" >&2
    exit 2
  }
  destdir=${destdir%/}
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

declare -a sources=(
  "$binary"
  "$script_dir/dev.punty.Desktop.desktop"
  "$script_dir/dev.punty.Desktop.svg"
  "$script_dir/dev.punty.Desktop.metainfo.xml"
  "$repo_root/LICENSE"
  "$repo_root/docs/desktop/FEDORA_RUNBOOK.md"
)
declare -a targets=(
  "$destdir$prefix/bin/punty-desktop"
  "$destdir$prefix/share/applications/dev.punty.Desktop.desktop"
  "$destdir$prefix/share/icons/hicolor/scalable/apps/dev.punty.Desktop.svg"
  "$destdir$prefix/share/metainfo/dev.punty.Desktop.metainfo.xml"
  "$destdir$prefix/share/licenses/punty-desktop/LICENSE"
  "$destdir$prefix/share/doc/punty-desktop/FEDORA_RUNBOOK.md"
)
declare -a modes=(0755 0644 0644 0644 0644 0644)

for index in "${!sources[@]}"; do
  if [[ $dry_run == true ]]; then
    printf 'install -D -m %s %q %q\n' "${modes[$index]}" "${sources[$index]}" "${targets[$index]}"
  else
    install -D -m "${modes[$index]}" -- "${sources[$index]}" "${targets[$index]}"
  fi
done

if [[ $dry_run == false ]]; then
  printf 'installed Punty desktop under %s%s\n' "$destdir" "$prefix"
fi
