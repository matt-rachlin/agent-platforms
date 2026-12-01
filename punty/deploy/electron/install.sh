#!/usr/bin/env bash
set -euo pipefail

# Install a staged Electron workbench tree and its launcher metadata. This
# installs a client only: it never starts, supervises, or configures the Python
# control plane, and it never writes an operator token into a launcher, desktop
# entry, or command line.

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/../.." && pwd -P)
stage=""
prefix=/usr/local
destdir=""
data_dir=""
api_base_url="http://127.0.0.1:8000"
dry_run=false

usage() {
  cat <<'EOF'
Usage: deploy/electron/install.sh --stage PATH [OPTIONS]

Install the staged Electron workbench produced by deploy/electron/bundle.sh.

Options:
  --stage PATH      Staged workbench tree (required)
  --prefix PATH     Installation prefix (default: /usr/local)
  --destdir PATH    Stage below an existing absolute directory
  --data-dir PATH   Default backend data directory holding `operator-token`
                    (default: the prefix-local share directory)
  --api-base-url U  Default control-plane URL (default: http://127.0.0.1:8000)
  --dry-run         Print the exact target files without writing them
  -h, --help        Show this help

The launcher applies these defaults only when the corresponding variable is
absent from the environment and from the operator's optional
`$XDG_CONFIG_HOME/punty/workbench.env`.

Examples:
  deploy/electron/install.sh --stage /tmp/workbench-stage --prefix "$HOME/.local"
  sudo deploy/electron/install.sh --stage /tmp/workbench-stage
EOF
}

while (($# > 0)); do
  case "$1" in
    --stage)
      (($# >= 2)) || { printf '%s\n' 'missing value for --stage' >&2; exit 2; }
      stage=$2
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
    --data-dir)
      (($# >= 2)) || { printf '%s\n' 'missing value for --data-dir' >&2; exit 2; }
      data_dir=$2
      shift 2
      ;;
    --api-base-url)
      (($# >= 2)) || { printf '%s\n' 'missing value for --api-base-url' >&2; exit 2; }
      api_base_url=$2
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

[[ -n $stage ]] || { usage >&2; exit 2; }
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

[[ ! -L $stage ]] || { printf 'stage must not be a symlink: %s\n' "$stage" >&2; exit 2; }
[[ -d $stage ]] || { printf 'stage must be an existing directory: %s\n' "$stage" >&2; exit 2; }
stage=$(realpath "$stage")
declare -a staged_required=(
  "$stage/electron"
  "$stage/resources/app/package.json"
  "$stage/resources/app/dist/main/main.js"
  "$stage/resources/app/dist/main/preload.cjs"
  "$stage/resources/app/dist/renderer/index.html"
)
for artifact in "${staged_required[@]}"; do
  [[ -f $artifact && ! -L $artifact ]] || {
    printf 'staged workbench is incomplete: %s\n' "$artifact" >&2
    printf '%s\n' 'run deploy/electron/bundle.sh first' >&2
    exit 2
  }
done

case "$api_base_url" in
  https://*) ;;
  http://127.0.0.1|http://127.0.0.1:*|http://localhost|http://localhost:*) ;;
  "http://[::1]"|"http://[::1]:"*) ;;
  *)
    printf 'api base url must be loopback HTTP or HTTPS: %s\n' "$api_base_url" >&2
    exit 2
    ;;
esac
[[ $api_base_url != *[$'\n\r\t']* ]] || {
  printf '%s\n' 'api base url must not contain control characters' >&2
  exit 2
}

if [[ -z $data_dir ]]; then
  data_dir="$prefix/share/punty/data"
fi
[[ $data_dir == /* && $data_dir != *'/../'* && $data_dir != */.. ]] || {
  printf 'data dir must be an absolute path without parent traversal: %s\n' "$data_dir" >&2
  exit 2
}

libdir="$prefix/lib/punty-workbench"
launcher_source=$(mktemp)
cleanup() {
  local status=$?
  rm -f -- "$launcher_source"
  exit "$status"
}
trap cleanup EXIT INT TERM

cat >"$launcher_source" <<EOF
#!/usr/bin/env bash
set -euo pipefail

# Punty Workbench launcher. It starts a client only and never carries
# an operator credential on its command line.

config_file="\${XDG_CONFIG_HOME:-\$HOME/.config}/punty/workbench.env"
if [[ -f \$config_file && ! -L \$config_file ]]; then
  set -a
  # shellcheck disable=SC1090
  source -- "\$config_file"
  set +a
fi

: "\${PUNTY_API_BASE_URL:=$(printf '%q' "$api_base_url")}"
: "\${PUNTY_DATA_DIR:=$(printf '%q' "$data_dir")}"
export PUNTY_API_BASE_URL PUNTY_DATA_DIR

exec $(printf '%q' "$libdir/electron") "\$@"
EOF

if [[ $dry_run == true ]]; then
  printf 'install -d -m 0755 %q\n' "$destdir$libdir"
  printf 'copy staged tree %q -> %q\n' "$stage" "$destdir$libdir"
else
  install -d -m 0755 -- "$destdir$libdir"
  # Replace any previous installation content rather than merging two versions.
  find "$destdir$libdir" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
  cp -R -- "$stage/." "$destdir$libdir/"
  chmod 0755 -- "$destdir$libdir/electron"
fi

declare -a sources=(
  "$launcher_source"
  "$script_dir/dev.punty.Workbench.desktop"
  "$script_dir/dev.punty.Workbench.svg"
  "$script_dir/dev.punty.Workbench.metainfo.xml"
  "$repo_root/LICENSE"
  "$script_dir/README.md"
)
declare -a targets=(
  "$destdir$prefix/bin/punty-workbench"
  "$destdir$prefix/share/applications/dev.punty.Workbench.desktop"
  "$destdir$prefix/share/icons/hicolor/scalable/apps/dev.punty.Workbench.svg"
  "$destdir$prefix/share/metainfo/dev.punty.Workbench.metainfo.xml"
  "$destdir$prefix/share/licenses/punty-workbench/LICENSE"
  "$destdir$prefix/share/doc/punty-workbench/README.md"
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
  printf 'installed Punty Workbench under %s%s\n' "$destdir" "$prefix"
  printf 'control plane default: %s\n' "$api_base_url"
  printf 'operator token directory default: %s\n' "$data_dir"
fi
