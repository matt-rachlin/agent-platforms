#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: desktop-workflow.sh --workflow JSON --driver PATH --socket PATH \
  --output-name NAME --checkpoint-dir PATH --width PX --height PX \
  [--timeout SECONDS]

Internal compositor workflow runner for desktop-screenshot.sh. It sends one
version-1 UiInteractionRequest JSON line per action through desktop-ui-driver.
EOF
}

workflow=""
driver=""
socket=""
output_name=""
checkpoint_dir=""
width=""
height=""
step_timeout=10

while (($# > 0)); do
  case "$1" in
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
    --socket)
      (($# >= 2)) || { printf '%s\n' 'missing value for --socket' >&2; exit 2; }
      socket=$2
      shift 2
      ;;
    --output-name)
      (($# >= 2)) || { printf '%s\n' 'missing value for --output-name' >&2; exit 2; }
      output_name=$2
      shift 2
      ;;
    --checkpoint-dir)
      (($# >= 2)) || { printf '%s\n' 'missing value for --checkpoint-dir' >&2; exit 2; }
      checkpoint_dir=$2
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
    --timeout)
      (($# >= 2)) || { printf '%s\n' 'missing value for --timeout' >&2; exit 2; }
      step_timeout=$2
      shift 2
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

[[ -n $workflow && -n $driver && -n $socket && -n $output_name && -n $checkpoint_dir ]] || {
  usage >&2
  exit 2
}
[[ -f $workflow && ! -L $workflow ]] || {
  printf 'workflow is not a regular file: %s\n' "$workflow" >&2
  exit 2
}
[[ -x $driver && -f $driver && ! -L $driver ]] || {
  printf 'desktop UI driver is not a regular executable: %s\n' "$driver" >&2
  exit 2
}
[[ -d $checkpoint_dir && -w $checkpoint_dir ]] || {
  printf 'checkpoint directory is not writable: %s\n' "$checkpoint_dir" >&2
  exit 2
}
[[ $width =~ ^[0-9]+$ && $height =~ ^[0-9]+$ ]] || {
  printf '%s\n' 'workflow capture dimensions must be integers' >&2
  exit 2
}
if [[ ! $step_timeout =~ ^[0-9]+$ ]] || ((step_timeout < 1 || step_timeout > 300)); then
  printf '%s\n' 'workflow timeout must be from 1 through 300 seconds' >&2
  exit 2
fi

request_file=$(mktemp "$checkpoint_dir/request.XXXXXX.json")
response_file=$(mktemp "$checkpoint_dir/response.XXXXXX.json")
cleanup() {
  local status=$?
  rm -f -- "$request_file" "$response_file"
  exit "$status"
}
trap cleanup EXIT INT TERM

socket_deadline=$((SECONDS + step_timeout))
while [[ ! -S $socket ]] && ((SECONDS <= socket_deadline)); do
  sleep 0.05
done
[[ -S $socket ]] || {
  printf 'desktop automation socket did not appear within %s seconds\n' "$step_timeout" >&2
  exit 1
}

request_sequence=0
request_timeout=$step_timeout

write_request() {
  local index=$1
  request_sequence=$((request_sequence + 1))
  jq -c --argjson index "$index" --argjson sequence "$request_sequence" '
    .steps[$index] |
    {version: 1, sequence: $sequence,
     interaction:
       if .action == "click" then
         {type: "click", target: .target}
       elif .action == "type" then
         {type: "type", target: .target, text: .text, replace: (.replace // false)}
       elif .action == "key" then
         {type: "key", keystroke: .keystroke}
       elif .action == "wait_for" then
         {type: "inspect", target: .target}
       else error("step does not produce an interaction") end}
  ' "$workflow" > "$request_file"
}

invoke_driver() {
  if ! timeout --foreground "${request_timeout}s" \
    "$driver" \
      --socket "$socket" \
      --request "$request_file" \
      --timeout-ms "$((request_timeout * 1000))" > "$response_file"; then
    printf 'desktop UI driver failed for request %s\n' "$request_sequence" >&2
    return 1
  fi
  if ! jq -e --argjson sequence "$request_sequence" '
    type == "object" and
    .version == 1 and
    .sequence == $sequence and
    (.success | type == "boolean") and
    (.tree_revision | type == "number" and floor == . and . >= 0) and
    ((.target == null) or (.target | type == "object")) and
    ((.error == null) or (.error | type == "string"))
  ' "$response_file" >/dev/null; then
    printf 'desktop UI driver returned an invalid response for request %s\n' "$request_sequence" >&2
    return 1
  fi
}

response_error() {
  jq -r '.error // "desktop rejected the interaction"' "$response_file"
}

wait_condition_met() {
  local index=$1
  jq -e --argjson index "$index" --slurpfile workflow "$workflow" '
    .success == true and
    .target != null and
    ($workflow[0].steps[$index] as $step |
      .target.id == $step.target and
      if $step.state == "present" then true
      elif $step.state == "enabled" then .target.disabled == false
      elif $step.state == "disabled" then .target.disabled == true
      elif $step.state == "value_equals" then .target.value == $step.value
      else false end)
  ' "$response_file" >/dev/null
}

capture_checkpoint() {
  local name=$1
  local capture_file="$checkpoint_dir/$name.png"
  # Driver acknowledgements occur on the UI thread. A bounded compositor turn
  # lets the corresponding committed surface reach the headless output.
  sleep 0.10
  grim -o "$output_name" "$capture_file"
  local dimensions
  dimensions=$(identify -format '%w %h' "$capture_file")
  [[ $dimensions == "$width $height" ]] || {
    printf 'checkpoint %s dimensions %s; expected %s %s\n' \
      "$name" "$dimensions" "$width" "$height" >&2
    return 1
  }
}

step_count=$(jq -r '.steps | length' "$workflow")
for ((index = 0; index < step_count; index += 1)); do
  step_id=$(jq -r --argjson index "$index" '.steps[$index].id' "$workflow")
  action=$(jq -r --argjson index "$index" '.steps[$index].action' "$workflow")
  if [[ $action == "screenshot" ]]; then
    checkpoint_name=$(jq -r --argjson index "$index" '.steps[$index].name' "$workflow")
    capture_checkpoint "$checkpoint_name"
    printf 'completed desktop workflow step %s (screenshot %s)\n' \
      "$step_id" "$checkpoint_name"
    continue
  fi

  if [[ $action == "wait_for" ]]; then
    step_deadline=$((SECONDS + step_timeout))
    matched=false
    while ((SECONDS < step_deadline)); do
      request_timeout=$((step_deadline - SECONDS))
      write_request "$index"
      invoke_driver
      if wait_condition_met "$index"; then
        matched=true
        break
      fi
      sleep 0.05
    done
    request_timeout=$step_timeout
    if [[ $matched != true ]]; then
      printf 'desktop workflow wait step %s did not match within %s seconds\n' \
        "$step_id" "$step_timeout" >&2
      exit 1
    fi
  else
    write_request "$index"
    invoke_driver
    if ! jq -e '.success == true' "$response_file" >/dev/null; then
      printf 'desktop workflow step %s failed: %s\n' "$step_id" "$(response_error)" >&2
      exit 1
    fi
  fi

  tree_revision=$(jq -r '.tree_revision' "$response_file")
  printf 'completed desktop workflow step %s (tree revision %s)\n' \
    "$step_id" "$tree_revision"
done
