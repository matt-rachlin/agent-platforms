#!/usr/bin/env bash
set -euo pipefail

# Remove only the installed Electron workbench client. Backend data, workspaces,
# artifacts, operator tokens, and XDG preferences are deliberately preserved.

prefix=/usr/local
destdir=""
confirmed=false
dry_run=false

usage() {
  cat <<'EOF'
Usage: deploy/electron/uninstall.sh [OPTIONS]

Options:
  --prefix PATH    Installation prefix (default: /usr/local)
  --destdir PATH   Remove below an existing absolute directory
  --yes            Confirm removal (required to delete anything)
  --dry-run        Print the exact target files without removing them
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
    --yes)
      confirmed=true
      shift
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

libdir="$destdir$prefix/lib/punty-workbench"
declare -a targets=(
  "$destdir$prefix/bin/punty-workbench"
  "$destdir$prefix/share/applications/dev.punty.Workbench.desktop"
  "$destdir$prefix/share/icons/hicolor/scalable/apps/dev.punty.Workbench.svg"
  "$destdir$prefix/share/metainfo/dev.punty.Workbench.metainfo.xml"
  "$destdir$prefix/share/licenses/punty-workbench/LICENSE"
  "$destdir$prefix/share/doc/punty-workbench/README.md"
)

if [[ $dry_run == true || $confirmed == false ]]; then
  printf 'rm -rf %q\n' "$libdir"
  for target in "${targets[@]}"; do
    printf 'rm -f %q\n' "$target"
  done
  if [[ $confirmed == false && $dry_run == false ]]; then
    printf '%s\n' 'refusing to remove without --yes' >&2
    exit 2
  fi
  exit 0
fi

# Only ever remove a directory that still looks like this application.
if [[ -e $libdir || -L $libdir ]]; then
  [[ ! -L $libdir ]] || {
    printf 'installed library path is a symlink; refusing to remove: %s\n' "$libdir" >&2
    exit 2
  }
  [[ -f $libdir/resources/app/package.json ]] || {
    printf 'installed library path does not contain the workbench; refusing to remove: %s\n' "$libdir" >&2
    exit 2
  }
  rm -rf -- "$libdir"
fi

for target in "${targets[@]}"; do
  rm -f -- "$target"
done

printf 'removed Punty Workbench from %s%s\n' "$destdir" "$prefix"
