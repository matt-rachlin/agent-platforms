#!/usr/bin/env bash
set -euo pipefail

# Render and install the native-host Punty API user service. This writes
# unit and environment files only; it never enables, starts, or reloads systemd,
# so an operator always performs the activating step explicitly.

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/../.." && pwd -P)
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
environment_file="${XDG_CONFIG_HOME:-$HOME/.config}/punty/api.env"
python_bin="$repo_root/.venv/bin/python"
source_env="$repo_root/.env"
dry_run=false

usage() {
  cat <<'EOF'
Usage: deploy/systemd/install.sh [OPTIONS]

Render the native-host API user unit and its environment file.

Options:
  --unit-dir PATH      systemd user unit directory
                       (default: $XDG_CONFIG_HOME/systemd/user)
  --environment PATH   Environment file to write
                       (default: $XDG_CONFIG_HOME/punty/api.env)
  --source-env PATH    Existing environment to copy settings from
                       (default: the repository .env)
  --python PATH        Interpreter to run uvicorn with (default: .venv/bin/python)
  --dry-run            Print the rendered unit without writing anything
  -h, --help           Show this help

This script never runs systemctl. After it completes, activate the service:

  systemctl --user daemon-reload
  systemctl --user enable --now punty-api.service
EOF
}

while (($# > 0)); do
  case "$1" in
    --unit-dir)
      (($# >= 2)) || { printf '%s\n' 'missing value for --unit-dir' >&2; exit 2; }
      unit_dir=$2
      shift 2
      ;;
    --environment)
      (($# >= 2)) || { printf '%s\n' 'missing value for --environment' >&2; exit 2; }
      environment_file=$2
      shift 2
      ;;
    --source-env)
      (($# >= 2)) || { printf '%s\n' 'missing value for --source-env' >&2; exit 2; }
      source_env=$2
      shift 2
      ;;
    --python)
      (($# >= 2)) || { printf '%s\n' 'missing value for --python' >&2; exit 2; }
      python_bin=$2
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

[[ -x $python_bin ]] || {
  printf 'python interpreter is not executable: %s\n' "$python_bin" >&2
  printf '%s\n' 'run: make bootstrap' >&2
  exit 1
}
[[ -f $source_env && ! -L $source_env ]] || {
  printf 'source environment is missing or a symlink: %s\n' "$source_env" >&2
  exit 1
}
for path in "$unit_dir" "$environment_file"; do
  [[ $path == /* && $path != *'/../'* && $path != */.. ]] || {
    printf 'path must be absolute and free of parent traversal: %s\n' "$path" >&2
    exit 2
  }
done

unit=$(
  sed \
    -e "s|@REPO_ROOT@|$repo_root|g" \
    -e "s|@PYTHON@|$python_bin|g" \
    -e "s|@ENVIRONMENT_FILE@|$environment_file|g" \
    "$script_dir/punty-api.service.in"
)

if [[ $dry_run == true ]]; then
  printf '%s\n' "--- $unit_dir/punty-api.service ---"
  printf '%s\n' "$unit"
  printf '%s\n' "--- $environment_file ---"
  printf '%s\n' '(rendered from '"$source_env"' with secrets preserved)'
  exit 0
fi

install -d -m 0700 -- "$(dirname -- "$environment_file")"
install -d -m 0755 -- "$unit_dir"

# systemd EnvironmentFile does not perform shell expansion, so the rendered file
# must contain literal values only. Comments and blank lines are preserved.
SOURCE_ENV="$source_env" "$python_bin" - "$environment_file" <<'PY'
import os
import sys

source = os.environ["SOURCE_ENV"]
destination = sys.argv[1]
lines = []
with open(source, encoding="utf-8") as handle:
    for raw in handle:
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            lines.append(line)
            continue
        name, separator, value = stripped.partition("=")
        if not separator:
            continue
        if "$" in value:
            raise SystemExit(
                f"{source}: {name} uses shell expansion, which systemd will not resolve"
            )
        lines.append(f"{name.strip()}={value}")
descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
    handle.write("\n".join(lines).rstrip("\n") + "\n")
os.chmod(destination, 0o600)
PY

printf '%s\n' "$unit" >"$unit_dir/punty-api.service.tmp"
chmod 0644 -- "$unit_dir/punty-api.service.tmp"
mv -- "$unit_dir/punty-api.service.tmp" "$unit_dir/punty-api.service"

printf 'installed %s\n' "$unit_dir/punty-api.service"
printf 'installed %s (mode 0600)\n' "$environment_file"
printf '\n%s\n' 'activate the service with:'
printf '  systemctl --user daemon-reload\n'
printf '  systemctl --user enable --now punty-api.service\n'
printf '  loginctl enable-linger %q   # optional: run without an active session\n' "$USER"
