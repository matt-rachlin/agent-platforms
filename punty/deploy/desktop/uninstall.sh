#!/usr/bin/env bash
set -euo pipefail

prefix=/usr/local
destdir=""
dry_run=false
confirmed=false

usage() {
  cat <<'EOF'
Usage: deploy/desktop/uninstall.sh [OPTIONS]

Remove only the six files installed by deploy/desktop/install.sh. Operator
preferences, layouts, session state, workspaces, and backend data are preserved.

Options:
  --prefix PATH    Installation prefix used at install time (default: /usr/local)
  --destdir PATH   Staged package root used at install time
  --dry-run        Print exact files and do not remove anything
  --yes            Confirm removal (required unless --dry-run is used)
  -h, --help       Show this help
EOF
}

while (($# > 0)); do
  case "$1" in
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
    --yes)
      confirmed=true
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

if [[ $dry_run != true && $confirmed != true ]]; then
  printf '%s\n' 'refusing to uninstall without --yes (use --dry-run to inspect targets)' >&2
  exit 2
fi

declare -a targets=(
  "$destdir$prefix/bin/punty-desktop"
  "$destdir$prefix/share/applications/dev.punty.Desktop.desktop"
  "$destdir$prefix/share/icons/hicolor/scalable/apps/dev.punty.Desktop.svg"
  "$destdir$prefix/share/metainfo/dev.punty.Desktop.metainfo.xml"
  "$destdir$prefix/share/licenses/punty-desktop/LICENSE"
  "$destdir$prefix/share/doc/punty-desktop/FEDORA_RUNBOOK.md"
)

for target in "${targets[@]}"; do
  if [[ $dry_run == true ]]; then
    printf 'remove %q\n' "$target"
  else
    rm -f -- "$target"
  fi
done

if [[ $dry_run == false ]]; then
  printf 'removed Punty desktop package files under %s%s\n' "$destdir" "$prefix"
  printf '%s\n' 'preserved all XDG operator state and all backend/workspace data'
fi
