#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/../.." && pwd -P)
binary=""
output=""
overwrite=false

usage() {
  cat <<'EOF'
Usage: deploy/desktop/bundle.sh --binary PATH --output FILE.tar.xz [--overwrite]

Create a reproducible binary distribution below one versioned archive root.
The production binary must be a regular executable whose --version output
matches `punty-desktop X.Y.Z`.
EOF
}

while (($# > 0)); do
  case "$1" in
    --binary)
      (($# >= 2)) || { printf '%s\n' 'missing value for --binary' >&2; exit 2; }
      binary=$2
      shift 2
      ;;
    --output)
      (($# >= 2)) || { printf '%s\n' 'missing value for --output' >&2; exit 2; }
      output=$2
      shift 2
      ;;
    --overwrite)
      overwrite=true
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

[[ -n $binary && -n $output ]] || { usage >&2; exit 2; }
[[ ! -L $binary ]] || { printf 'binary must not be a symlink: %s\n' "$binary" >&2; exit 2; }
binary=$(realpath "$binary")
[[ -f $binary && -x $binary ]] || {
  printf 'binary must be a regular executable: %s\n' "$binary" >&2
  exit 2
}

identity=$($binary --version)
version=${identity#punty-desktop }
[[ $identity == "punty-desktop $version" && $version =~ ^[0-9]+\.[0-9]+\.[0-9]+([+~-][A-Za-z0-9._-]+)?$ ]] || {
  printf 'unexpected binary identity: %s\n' "$identity" >&2
  exit 2
}

output=$(realpath -m "$output")
[[ $output == *.tar.xz ]] || { printf '%s\n' 'output must end in .tar.xz' >&2; exit 2; }
output_parent=$(dirname -- "$output")
[[ -d $output_parent && -w $output_parent ]] || {
  printf 'output parent must already exist and be writable: %s\n' "$output_parent" >&2
  exit 2
}
[[ ! -L $output ]] || { printf 'refusing symlink output: %s\n' "$output" >&2; exit 2; }
if [[ -e $output && $overwrite != true ]]; then
  printf 'output exists; pass --overwrite to replace it: %s\n' "$output" >&2
  exit 2
fi

bundle_tmp=$(mktemp -d /tmp/punty-desktop-bundle.XXXXXX)
archive_tmp=$(mktemp "$output_parent/.punty-desktop-bundle.XXXXXX.tar.xz")
cleanup() {
  local status=$?
  [[ -z ${archive_tmp:-} || ! -f ${archive_tmp:-} ]] || rm -f -- "$archive_tmp"
  case ${bundle_tmp:-} in
    /tmp/punty-desktop-bundle.*)
      rm -rf -- "$bundle_tmp"
      ;;
  esac
  exit "$status"
}
trap cleanup EXIT INT TERM

bundle_name="punty-desktop-$version"
bundle_root="$bundle_tmp/$bundle_name"
install -D -m 0755 -- "$binary" "$bundle_root/target/release/punty-desktop"
install -D -m 0644 -- "$repo_root/LICENSE" "$bundle_root/LICENSE"
install -D -m 0644 -- "$repo_root/docs/desktop/FEDORA_RUNBOOK.md" \
  "$bundle_root/docs/desktop/FEDORA_RUNBOOK.md"
for file in README.md install.sh uninstall.sh validate.sh bundle.sh \
  dev.punty.Desktop.desktop dev.punty.Desktop.svg \
  dev.punty.Desktop.metainfo.xml; do
  mode=0644
  [[ $file == *.sh ]] && mode=0755
  install -D -m "$mode" -- "$script_dir/$file" "$bundle_root/deploy/desktop/$file"
done

epoch=${SOURCE_DATE_EPOCH:-1786372200}
[[ $epoch =~ ^[0-9]+$ ]] || { printf '%s\n' 'SOURCE_DATE_EPOCH must be an integer' >&2; exit 2; }
tar --sort=name --mtime="@$epoch" --owner=0 --group=0 --numeric-owner \
  -C "$bundle_tmp" -cJf "$archive_tmp" "$bundle_name"

while IFS= read -r entry; do
  [[ $entry == "$bundle_name" || $entry == "$bundle_name/"* ]] || {
    printf 'archive entry escaped its versioned root: %s\n' "$entry" >&2
    exit 1
  }
  [[ $entry != /* && $entry != *'/../'* && $entry != ../* ]] || {
    printf 'archive contains an unsafe path: %s\n' "$entry" >&2
    exit 1
  }
done < <(tar -tf "$archive_tmp")

mv -f -- "$archive_tmp" "$output"
archive_tmp=""
printf 'created %s\n' "$output"
