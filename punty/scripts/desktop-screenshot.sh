#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  scripts/desktop-screenshot.sh --check
  scripts/desktop-screenshot.sh \
    --binary PATH --scenario NAME --output PNG \
    [--width PX] [--height PX] [--scale-milli N] [--timeout SECONDS] [--overwrite] \
    [--workflow JSON] [--driver PATH] [--step-timeout SECONDS]

The desktop binary must accept:
  --fixture NAME
  --screenshot-ready-file PATH
  --screenshot-width PX
  --screenshot-height PX
  --screenshot-scale-milli N

It must atomically write the version-1 ScreenshotReadiness JSON contract after a
settled frame. This driver captures only after that document validates.

When --workflow is supplied, the harness creates a private Unix socket path and
passes it to the desktop as PUNTY_UI_AUTOMATION_SOCKET. The companion
desktop-ui-driver defaults to the desktop binary's directory, or may be selected
with --driver. Stable-ID actions are acknowledged over the socket. Explicit
screenshot steps are saved next to OUTPUT as STEM.NAME.png; every capture is
validated against the requested compositor dimensions.

Build the companion with:
  cargo build --locked -p desktop_testing --bin desktop-ui-driver
EOF
}

required_tools=(bash cage wlr-randr grim jq identify realpath mktemp)

check_availability() {
  local missing=()
  local tool
  for tool in "${required_tools[@]}"; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      missing+=("$tool")
    fi
  done
  if ((${#missing[@]} > 0)); then
    printf 'desktop screenshot harness unavailable; missing:' >&2
    printf ' %s' "${missing[@]}" >&2
    printf '\n' >&2
    return 1
  fi
  printf 'desktop screenshot harness available'
  printf ' cage=%s' "$(rpm -q --qf '%{VERSION}-%{RELEASE}' cage 2>/dev/null || printf unknown)"
  printf ' grim=%s' "$(rpm -q --qf '%{VERSION}-%{RELEASE}' grim 2>/dev/null || printf unknown)"
  printf ' wlroots=%s\n' "$(rpm -q --qf '%{VERSION}-%{RELEASE}' wlroots 2>/dev/null || printf unknown)"
}

if [[ ${1:-} == "--check" ]]; then
  (($# == 1)) || {
    usage >&2
    exit 2
  }
  check_availability
  exit
fi

binary=""
scenario=""
output=""
width=1920
height=1080
scale_milli=1000
capture_timeout=30
step_timeout=10
overwrite=false
workflow=""
driver=""
workflow_runner=""

while (($# > 0)); do
  case "$1" in
    --binary)
      (($# >= 2)) || { printf '%s\n' 'missing value for --binary' >&2; exit 2; }
      binary=$2
      shift 2
      ;;
    --scenario)
      (($# >= 2)) || { printf '%s\n' 'missing value for --scenario' >&2; exit 2; }
      scenario=$2
      shift 2
      ;;
    --output)
      (($# >= 2)) || { printf '%s\n' 'missing value for --output' >&2; exit 2; }
      output=$2
      shift 2
      ;;
    --width)
      (($# >= 2)) || { printf '%s\n' 'missing value for --width' >&2; exit 2; }
      width=$2
      shift 2
      ;;
    --height)
      (($# >= 2)) || { printf '%s\n' 'missing value for --height' >&2; exit 2; }
      height=$2
      shift 2
      ;;
    --scale-milli)
      (($# >= 2)) || { printf '%s\n' 'missing value for --scale-milli' >&2; exit 2; }
      scale_milli=$2
      shift 2
      ;;
    --timeout)
      (($# >= 2)) || { printf '%s\n' 'missing value for --timeout' >&2; exit 2; }
      capture_timeout=$2
      shift 2
      ;;
    --step-timeout)
      (($# >= 2)) || { printf '%s\n' 'missing value for --step-timeout' >&2; exit 2; }
      step_timeout=$2
      shift 2
      ;;
    --workflow)
      (($# >= 2)) || { printf '%s\n' 'missing value for --workflow' >&2; exit 2; }
      workflow=$2
      shift 2
      ;;
    --driver)
      (($# >= 2)) || { printf '%s\n' 'missing value for --driver' >&2; exit 2; }
      driver=$2
      shift 2
      ;;
    --overwrite)
      overwrite=true
      shift
      ;;
    --help|-h)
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

check_availability >/dev/null

[[ -n $binary && -n $scenario && -n $output ]] || {
  usage >&2
  exit 2
}

case "$scenario" in
  full-workbench|waiting-approval|failed-run|long-transcript|deep-tree|config-pages) ;;
  *)
    printf 'unsupported deterministic scenario: %s\n' "$scenario" >&2
    exit 2
    ;;
esac

is_integer() {
  [[ $1 =~ ^[0-9]+$ ]]
}

if ! is_integer "$width" || ((width < 320 || width > 8192)); then
  printf '%s\n' '--width must be an integer from 320 through 8192' >&2
  exit 2
fi
if ! is_integer "$height" || ((height < 240 || height > 8192)); then
  printf '%s\n' '--height must be an integer from 240 through 8192' >&2
  exit 2
fi
if ! is_integer "$scale_milli" || ((scale_milli < 500 || scale_milli > 3000)); then
  printf '%s\n' '--scale-milli must be an integer from 500 through 3000' >&2
  exit 2
fi
if ! is_integer "$capture_timeout" || ((capture_timeout < 1 || capture_timeout > 300)); then
  printf '%s\n' '--timeout must be an integer from 1 through 300' >&2
  exit 2
fi
if ! is_integer "$step_timeout" || ((step_timeout < 1 || step_timeout > 300)); then
  printf '%s\n' '--step-timeout must be an integer from 1 through 300' >&2
  exit 2
fi

validate_workflow() {
  local path=$1
  local expected_scenario=$2
  jq -e --arg scenario "$expected_scenario" '
    def artifact_name:
      type == "string" and length >= 1 and length <= 64 and
      test("^[A-Za-z0-9._-]+$");
    def target:
      type == "string" and length >= 1 and
      test("^[A-Za-z0-9._:/-]+$");
    def exact_keys($expected):
      (keys_unsorted | sort) == ($expected | sort);
    type == "object" and
    exact_keys(["name", "scenario", "steps", "version"]) and
    .version == 1 and
    (.name | artifact_name) and
    .scenario == $scenario and
    (.steps | type == "array" and length >= 1 and length <= 256) and
    (all(.steps[];
      (.id | artifact_name) and
      if .action == "click" then
        exact_keys(["action", "id", "target"]) and (.target | target)
      elif .action == "type" then
        (exact_keys(["action", "id", "target", "text"]) or
         exact_keys(["action", "id", "replace", "target", "text"])) and
        (.target | target) and (.text | type == "string" and length <= 2097152) and
        ((.replace // false) | type == "boolean")
      elif .action == "key" then
        exact_keys(["action", "id", "keystroke"]) and
        (.keystroke | type == "string" and length >= 1 and length <= 64 and
         test("^[^[:space:]]+$"))
      elif .action == "wait_for" then
        ((.state == "value_equals" and
          exact_keys(["action", "id", "state", "target", "value"]) and
          (.value | type == "string")) or
         ((.state == "present" or .state == "enabled" or .state == "disabled") and
          exact_keys(["action", "id", "state", "target"]))) and
        (.target | target)
      elif .action == "screenshot" then
        exact_keys(["action", "id", "name"]) and (.name | artifact_name)
      else false end
    )) and
    ([.steps[].id] | length) == ([.steps[].id] | unique | length) and
    ([.steps[] | select(.action == "screenshot") | .name] | length) ==
      ([.steps[] | select(.action == "screenshot") | .name] | unique | length)
  ' "$path" >/dev/null 2>&1
}

[[ ! -L $binary ]] || {
  printf 'desktop binary must not be a symlink: %s\n' "$binary" >&2
  exit 2
}
binary=$(realpath "$binary")
[[ -f $binary && -x $binary ]] || {
  printf 'desktop binary must be a regular executable, not a symlink: %s\n' "$binary" >&2
  exit 2
}

if [[ -n $driver && -z $workflow ]]; then
  printf '%s\n' '--driver requires --workflow' >&2
  exit 2
fi
if [[ -n $workflow ]]; then
  command -v timeout >/dev/null 2>&1 || {
    printf '%s\n' 'desktop workflow harness unavailable; missing: timeout' >&2
    exit 1
  }
  [[ ! -L $workflow ]] || {
    printf 'workflow must not be a symlink: %s\n' "$workflow" >&2
    exit 2
  }
  workflow=$(realpath "$workflow")
  [[ -f $workflow ]] || {
    printf 'workflow must be a regular JSON file: %s\n' "$workflow" >&2
    exit 2
  }
  if ! validate_workflow "$workflow" "$scenario"; then
    printf 'workflow is invalid or targets a different scenario: %s\n' "$workflow" >&2
    exit 2
  fi
  if [[ -z $driver ]]; then
    driver=$(dirname "$binary")/desktop-ui-driver
  fi
  [[ ! -L $driver ]] || {
    printf 'desktop UI driver must not be a symlink: %s\n' "$driver" >&2
    exit 2
  }
  driver=$(realpath "$driver")
  [[ -f $driver && -x $driver ]] || {
    printf 'desktop UI driver must be a regular executable: %s\n' "$driver" >&2
    exit 2
  }
  workflow_runner=$(dirname "$(realpath "$0")")/desktop-workflow.sh
  [[ -f $workflow_runner && -x $workflow_runner && ! -L $workflow_runner ]] || {
    printf 'desktop workflow runner is unavailable: %s\n' "$workflow_runner" >&2
    exit 2
  }
fi

output=$(realpath -m "$output")
[[ $output == *.png ]] || {
  printf '%s\n' '--output must end in .png' >&2
  exit 2
}
output_parent=$(dirname "$output")
[[ -d $output_parent && -w $output_parent ]] || {
  printf 'output parent must already exist and be writable: %s\n' "$output_parent" >&2
  exit 2
}
[[ ! -L $output ]] || {
  printf 'refusing to replace a symlink output: %s\n' "$output" >&2
  exit 2
}
if [[ -e $output && $overwrite != true ]]; then
  printf 'output exists; pass --overwrite to replace it: %s\n' "$output" >&2
  exit 2
fi

output_stem=${output%.png}
checkpoint_names=()
if [[ -n $workflow ]]; then
  mapfile -t checkpoint_names < <(jq -r '.steps[] | select(.action == "screenshot") | .name' "$workflow")
  for checkpoint_name in "${checkpoint_names[@]}"; do
    checkpoint_output="$output_stem.$checkpoint_name.png"
    [[ ! -L $checkpoint_output ]] || {
      printf 'refusing to replace a symlink checkpoint: %s\n' "$checkpoint_output" >&2
      exit 2
    }
    if [[ -e $checkpoint_output && $overwrite != true ]]; then
      printf 'checkpoint exists; pass --overwrite to replace it: %s\n' "$checkpoint_output" >&2
      exit 2
    fi
  done
fi

screenshot_tmp=$(mktemp -d /tmp/punty-desktop-shot.XXXXXX)
runtime_dir="$screenshot_tmp/runtime"
ready_file="$screenshot_tmp/readiness.json"
workflow_file=""
automation_socket=""
checkpoint_tmp_dir="$screenshot_tmp/checkpoints"
capture_tmp=$(mktemp "$output_parent/.punty-desktop-shot.XXXXXX.png")
mkdir -m 700 "$runtime_dir"
mkdir -m 700 "$checkpoint_tmp_dir"
if [[ -n $workflow ]]; then
  workflow_file="$screenshot_tmp/workflow.json"
  automation_socket="$screenshot_tmp/automation.sock"
  jq -c . "$workflow" > "$workflow_file"
fi

cleanup() {
  local status=$?
  if [[ -n ${capture_tmp:-} && -f ${capture_tmp:-} ]]; then
    rm -f -- "$capture_tmp"
  fi
  case ${screenshot_tmp:-} in
    /tmp/punty-desktop-shot.*)
      rm -rf -- "$screenshot_tmp"
      ;;
  esac
  exit "$status"
}
trap cleanup EXIT INT TERM

scale_factor=$(printf '%d.%03d' "$((scale_milli / 1000))" "$((scale_milli % 1000))")

export XDG_RUNTIME_DIR="$runtime_dir"
export WLR_BACKENDS=headless
export WLR_HEADLESS_OUTPUTS=1
export WLR_LIBINPUT_NO_DEVICES=1
export WLR_RENDERER=pixman
export LC_ALL=C
export LANG=C
export TZ=UTC
export SOURCE_DATE_EPOCH=1786372200
export PUNTY_SCREENSHOT_MODE=1
if [[ -n $workflow_file ]]; then
  export PUNTY_UI_AUTOMATION_SOCKET="$automation_socket"
else
  unset PUNTY_UI_AUTOMATION_SOCKET || true
fi

# This program is intentionally expanded by the nested Bash process, not this one.
# shellcheck disable=SC2016
cage -d -- bash -c '
  set -euo pipefail
  binary=$1
  scenario=$2
  ready_file=$3
  capture_file=$4
  width=$5
  height=$6
  scale_milli=$7
  scale_factor=$8
  capture_timeout=$9
  workflow_file=${10}
  driver=${11}
  automation_socket=${12}
  checkpoint_dir=${13}
  workflow_runner=${14}
  step_timeout=${15}

  output_name=$(wlr-randr --json | jq -er ".[0].name")
  wlr-randr --output "$output_name" \
    --custom-mode "${width}x${height}@60Hz" \
    --scale "$scale_factor"

  "$binary" \
    --fixture "$scenario" \
    --screenshot-ready-file "$ready_file" \
    --screenshot-width "$width" \
    --screenshot-height "$height" \
    --screenshot-scale-milli "$scale_milli" &
  app_pid=$!

  stop_app() {
    if kill -0 "$app_pid" 2>/dev/null; then
      kill -TERM "$app_pid" 2>/dev/null || true
      for _ in $(seq 1 40); do
        kill -0 "$app_pid" 2>/dev/null || break
        sleep 0.05
      done
      if kill -0 "$app_pid" 2>/dev/null; then
        kill -KILL "$app_pid" 2>/dev/null || true
      fi
    fi
    wait "$app_pid" 2>/dev/null || true
  }
  trap stop_app EXIT INT TERM

  deadline=$((SECONDS + capture_timeout))
  while ((SECONDS <= deadline)); do
    if ! kill -0 "$app_pid" 2>/dev/null; then
      printf "%s\n" "desktop exited before screenshot readiness" >&2
      exit 1
    fi
    if [[ -s $ready_file ]] && jq -e \
      --arg scenario "$scenario" \
      --argjson width "$width" \
      --argjson height "$height" \
      --argjson scale "$scale_milli" \
      ".version == 1 and
       .ready == true and
       .scenario == \$scenario and
       .frame >= 1 and
       .pending_effects == 0 and
       .animations_disabled == true and
       .viewport.width == \$width and
       .viewport.height == \$height and
       .viewport.scale_milli == \$scale and
       (.theme_id | type == \"string\" and length > 0) and
       (.density_id | type == \"string\" and length > 0) and
       (.fixture_revision | type == \"string\" and length > 0)" \
      "$ready_file" >/dev/null 2>&1; then
      break
    fi
    sleep 0.05
  done

  if [[ ! -s $ready_file ]] || ! jq -e ".ready == true" "$ready_file" >/dev/null 2>&1; then
    printf "desktop did not become screenshot-ready within %s seconds\n" "$capture_timeout" >&2
    exit 1
  fi

  if [[ -n $workflow_file ]]; then
    "$workflow_runner" \
      --workflow "$workflow_file" \
      --driver "$driver" \
      --socket "$automation_socket" \
      --output-name "$output_name" \
      --checkpoint-dir "$checkpoint_dir" \
      --width "$width" \
      --height "$height" \
      --timeout "$step_timeout"
  fi

  # Readiness is emitted after the GPUI first-present boundary. Give the nested
  # compositor one short scheduling turn to publish that committed surface
  # before asking grim for the output buffer.
  sleep 0.25
  grim -o "$output_name" "$capture_file"
  dimensions=$(identify -format "%w %h" "$capture_file")
  [[ $dimensions == "$width $height" ]] || {
    printf "captured dimensions %s; expected %s %s\n" "$dimensions" "$width" "$height" >&2
    exit 1
  }
' screenshot-runner \
  "$binary" "$scenario" "$ready_file" "$capture_tmp" \
  "$width" "$height" "$scale_milli" "$scale_factor" "$capture_timeout" \
  "$workflow_file" "$driver" "$automation_socket" "$checkpoint_tmp_dir" \
  "$workflow_runner" "$step_timeout"

for checkpoint_name in "${checkpoint_names[@]}"; do
  checkpoint_output="$output_stem.$checkpoint_name.png"
  mv -f -- "$checkpoint_tmp_dir/$checkpoint_name.png" "$checkpoint_output"
  printf 'captured %s (%sx%s, scale %s)\n' \
    "$checkpoint_output" "$width" "$height" "$scale_factor"
done

mv -f -- "$capture_tmp" "$output"
capture_tmp=""
printf 'captured %s (%sx%s, scale %s)\n' "$output" "$width" "$height" "$scale_factor"
