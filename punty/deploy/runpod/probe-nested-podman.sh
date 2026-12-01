#!/usr/bin/env bash
# Decide whether nested rootless Podman can actually work inside a RunPod pod.
#
# Run this AS ROOT on the cheapest pod of the template you intend to use, BEFORE
# building the real image. It costs about a dollar and five minutes, and it is the
# only thing that distinguishes "the sandbox works here" from "the sandbox reports
# limits it does not enforce".
#
# Three independent gates have to hold, and RunPod exposes none of the Docker
# security options that would let you fix them from outside:
#
#   A. unshare(CLONE_NEWUSER)  Docker's default seccomp profile exempts CLONE_NEWUSER
#                              from its namespace denial, so this usually passes.
#
#   B. mount() in that userns  The same profile denies mount outright unless the OUTER
#                              container holds CAP_SYS_ADMIN. Seccomp is a fixed BPF
#                              program compiled when the outer container starts, so
#                              gaining CAP_SYS_ADMIN inside a nested userns does not
#                              re-enable it. Fails loudly: every podman run dies.
#
#   C. writable cgroup v2 tree Docker mounts /sys/fs/cgroup read-only for unprivileged
#                              containers. Rootless Podman then CANNOT create a
#                              sub-cgroup, warns once on stderr, and runs the container
#                              with --memory, --cpus and --pids-limit UNAPPLIED.
#
# Gate C is the one that matters. It fails silently, in the direction of looking
# healthy, and it would turn every ExecutionEnvelope's ResourceLimits into a lie.
# That is why this script reads the limits back from inside a real container rather
# than asking Podman what it thinks it configured.
#
# Exit status: 0 = all gates held. 1 = a fatal gate failed. 2 = usable with caveats.
set -uo pipefail

TEST_USER="${PROBE_USER:-puntyprobe}"
TEST_UID="${PROBE_UID:-1000}"
TEST_IMAGE="${PROBE_IMAGE:-docker.io/library/alpine:3}"
VOLUME_PATH="${PROBE_VOLUME:-/runpod-volume}"

pass_count=0
fail_count=0
warn_count=0
declare -a FATAL=()
declare -a WARN=()
declare -A FACT=()

say()  { printf '%s\n' "$*"; }
ok()   { printf '  \033[32mPASS\033[0m  %s\n' "$*"; pass_count=$((pass_count + 1)); }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$*"; fail_count=$((fail_count + 1)); FATAL+=("$*"); }
warn() { printf '  \033[33mWARN\033[0m  %s\n' "$*"; warn_count=$((warn_count + 1)); WARN+=("$*"); }
head1() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

as_test() { su "$TEST_USER" -c "$1" 2>&1; }

if [ "$(id -u)" -ne 0 ]; then
  say "This probe must run as root on a fresh pod. Current uid: $(id -u)."
  exit 1
fi

# ---------------------------------------------------------------- environment ---
head1 "Environment"

FACT[kernel]="$(uname -r)"
FACT[distro]="$( . /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-unknown}" )"
say "  kernel      ${FACT[kernel]}"
say "  distro      ${FACT[distro]}"

if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
  FACT[cgroup_version]="v2"
  ok "cgroup v2 is mounted"
else
  FACT[cgroup_version]="v1-or-absent"
  bad "cgroup v2 is not mounted; rootless Podman resource limits cannot work at all"
fi

# The single most predictive fact for gate C. A read-only /sys/fs/cgroup cannot be
# remounted rw from a nested userns: the mount belongs to the initial namespace.
if mkdir -p /sys/fs/cgroup/.punty-probe 2>/dev/null; then
  rmdir /sys/fs/cgroup/.punty-probe 2>/dev/null || true
  FACT[cgroup_writable]="true"
  ok "/sys/fs/cgroup is writable (gate C has a chance)"
else
  FACT[cgroup_writable]="false"
  warn "/sys/fs/cgroup is read-only; expect gate C to fail (limits silently unenforced)"
fi

if [ -e /dev/fuse ] && [ -r /dev/fuse ]; then
  FACT[dev_fuse]="present"
  ok "/dev/fuse is present (fuse-overlayfs is possible)"
else
  FACT[dev_fuse]="absent"
  warn "/dev/fuse absent; fuse-overlayfs unavailable, storage may fall back to vfs"
fi

for path in / "$VOLUME_PATH"; do
  if [ -d "$path" ]; then
    fstype="$(stat -f -c '%T' "$path" 2>/dev/null || echo unknown)"
    FACT[fs${path//\//_}]="$fstype"
    case "$fstype" in
      overlayfs|nfs|fuseblk)
        warn "filesystem at $path is $fstype; a Podman graphroot here cannot use native overlay" ;;
      *)
        ok "filesystem at $path is $fstype" ;;
    esac
  fi
done

# ------------------------------------------------------------------- install ---
head1 "Installing podman, uidmap, crun"

export DEBIAN_FRONTEND=noninteractive
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq >/dev/null 2>&1
  apt-get install -y -qq podman uidmap crun ca-certificates >/dev/null 2>&1
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y -q podman shadow-utils crun >/dev/null 2>&1
fi

if ! command -v podman >/dev/null 2>&1; then
  bad "podman could not be installed; cannot probe further"
  exit 1
fi

FACT[podman_version]="$(podman --version 2>/dev/null | awk '{print $3}')"
say "  podman      ${FACT[podman_version]}"

# --userns=keep-id:uid=,gid= (which PodmanExecutor._default_userns emits
# unconditionally) needs Podman >= 4.3. Older parses it as an error.
major="${FACT[podman_version]%%.*}"
minor="$(printf '%s' "${FACT[podman_version]}" | cut -d. -f2)"
if [ "${major:-0}" -gt 4 ] || { [ "${major:-0}" -eq 4 ] && [ "${minor:-0}" -ge 3 ]; }; then
  ok "podman ${FACT[podman_version]} supports keep-id:uid=,gid="
else
  bad "podman ${FACT[podman_version]} is older than 4.3; keep-id:uid=,gid= will not parse"
fi

for helper in newuidmap newgidmap; do
  if command -v "$helper" >/dev/null 2>&1; then
    caps="$(getcap "$(command -v "$helper")" 2>/dev/null || true)"
    if [ -n "$caps" ]; then
      ok "$helper present with file capabilities: $caps"
    else
      # Also acceptable if setuid-root.
      if [ -u "$(command -v "$helper")" ]; then
        ok "$helper present and setuid-root"
      else
        bad "$helper has neither cap_setuid nor setuid bit; multi-range mapping will fail"
      fi
    fi
  else
    bad "$helper is missing; Podman will fall back to single-ID mapping and --user will fail"
  fi
done

# --------------------------------------------------------------- test account ---
head1 "Preparing an unprivileged account"

if ! id "$TEST_USER" >/dev/null 2>&1; then
  useradd -m -u "$TEST_UID" -s /bin/bash "$TEST_USER" 2>/dev/null || useradd -m "$TEST_USER"
fi
TEST_UID="$(id -u "$TEST_USER")"

grep -q "^${TEST_USER}:" /etc/subuid 2>/dev/null || printf '%s:100000:65536\n' "$TEST_USER" >> /etc/subuid
grep -q "^${TEST_USER}:" /etc/subgid 2>/dev/null || printf '%s:100000:65536\n' "$TEST_USER" >> /etc/subgid
ok "subuid/subgid ranges configured for $TEST_USER (uid $TEST_UID)"

install -d -m 0700 -o "$TEST_USER" -g "$TEST_USER" "/run/user/${TEST_UID}"
install -d -m 0755 -o "$TEST_USER" -g "$TEST_USER" "/home/${TEST_USER}/.config/containers"

# cgroup_manager=cgroupfs and events_logger=file are the two settings that most often
# turn a working Podman into a completely broken one inside a container: there is no
# systemd session to create a transient scope, and no journald to log events to.
cat > "/home/${TEST_USER}/.config/containers/containers.conf" <<'CONF'
[containers]
netns = "none"
cgroupns = "private"

[engine]
cgroup_manager = "cgroupfs"
events_logger = "file"
runtime = "crun"
CONF
chown "$TEST_USER:$TEST_USER" "/home/${TEST_USER}/.config/containers/containers.conf"
ok "wrote containers.conf (cgroupfs manager, file events logger, crun)"

# ------------------------------------------------------------------- gate A ---
head1 "Gate A — unprivileged user namespace"

uid_map="$(as_test 'podman unshare cat /proc/self/uid_map' || true)"
map_lines="$(printf '%s' "$uid_map" | grep -c '[0-9]' || true)"
if [ "${map_lines:-0}" -ge 2 ]; then
  FACT[gate_a]="pass"
  ok "multi-range uid_map created ($map_lines ranges)"
  printf '%s\n' "$uid_map" | sed 's/^/        /'
else
  FACT[gate_a]="fail"
  bad "could not create a multi-range user namespace"
  printf '%s\n' "$uid_map" | sed 's/^/        /'
fi

# ------------------------------------------------------------------- gate B ---
head1 "Gate B — mount() inside the user namespace"

run_out="$(as_test "podman run --rm --network=none ${TEST_IMAGE} id -u" || true)"
if printf '%s' "$run_out" | grep -qx '0'; then
  FACT[gate_b]="pass"
  ok "a container ran to completion with --network=none"
else
  FACT[gate_b]="fail"
  bad "podman run failed; the outer seccomp profile most likely denies mount()"
  printf '%s\n' "$run_out" | tail -5 | sed 's/^/        /'
fi

# ------------------------------------------------------------------- gate C ---
head1 "Gate C — are resource limits actually ENFORCED?"
say "  (reading the ceilings back from inside the container, not asking podman)"

if [ "${FACT[gate_b]}" = "pass" ]; then
  mem="$(as_test "podman run --rm --network=none --memory 64m ${TEST_IMAGE} cat /sys/fs/cgroup/memory.max" | tr -d '[:space:]')"
  if [ "$mem" = "67108864" ]; then
    FACT[gate_c_memory]="enforced"
    ok "memory.max is 67108864 — --memory is enforced"
  else
    FACT[gate_c_memory]="UNENFORCED"
    bad "memory.max is '${mem:-<empty>}', expected 67108864 — --memory is SILENTLY IGNORED"
  fi

  pids="$(as_test "podman run --rm --network=none --pids-limit 8 ${TEST_IMAGE} cat /sys/fs/cgroup/pids.max" | tr -d '[:space:]')"
  if [ "$pids" = "8" ]; then
    FACT[gate_c_pids]="enforced"
    ok "pids.max is 8 — --pids-limit is enforced"
  else
    FACT[gate_c_pids]="UNENFORCED"
    bad "pids.max is '${pids:-<empty>}', expected 8 — a fork bomb would take the whole pod"
  fi

  cpu="$(as_test "podman run --rm --network=none --cpus 1 ${TEST_IMAGE} cat /sys/fs/cgroup/cpu.max" | tr -d '\r\n')"
  if [ -n "$cpu" ] && ! printf '%s' "$cpu" | grep -q '^max'; then
    FACT[gate_c_cpu]="enforced"
    ok "cpu.max is '$cpu' — --cpus is enforced"
  else
    FACT[gate_c_cpu]="UNENFORCED"
    bad "cpu.max is '${cpu:-<empty>}' — --cpus is SILENTLY IGNORED"
  fi
else
  FACT[gate_c_memory]="skipped"
  FACT[gate_c_pids]="skipped"
  FACT[gate_c_cpu]="skipped"
  bad "gate C skipped because gate B failed — a skipped check is a failed check"
fi

# ------------------------------------------------------- containment spot check ---
head1 "Containment spot checks"

if [ "${FACT[gate_b]}" = "pass" ]; then
  egress="$(as_test "podman run --rm --network=none ${TEST_IMAGE} sh -c 'wget -q -T3 -O- http://1.1.1.1 >/dev/null 2>&1; echo \$?'" | tr -d '[:space:]')"
  if [ "$egress" != "0" ]; then
    ok "--network=none denies egress"
  else
    bad "--network=none did NOT deny egress"
  fi

  ro="$(as_test "podman run --rm --network=none --read-only ${TEST_IMAGE} sh -c 'touch /probe >/dev/null 2>&1; echo \$?'" | tr -d '[:space:]')"
  if [ "$ro" != "0" ]; then
    ok "--read-only gives a read-only rootfs"
  else
    bad "--read-only did NOT prevent a write to /"
  fi
fi

# ------------------------------------------------------------------ storage ---
head1 "Storage driver"

driver="$(as_test 'podman info --format "{{.Store.GraphDriverName}}"' | tr -d '[:space:]')"
FACT[storage_driver]="$driver"
case "$driver" in
  overlay)
    ok "storage driver is overlay (copy-on-write available)" ;;
  vfs)
    FACT[storage_driver]="vfs"
    bad "storage driver is vfs — no copy-on-write. The ~3 GB Fedora worker image becomes"
    say "        roughly 20 GB on disk and copies in full for EVERY tool call. This alone"
    say "        makes the one-container-per-tool-call model impractical."
    ;;
  *)
    warn "storage driver is '${driver:-unknown}'" ;;
esac

# ------------------------------------------------------------------- verdict ---
head1 "Verdict"

say "  passed: $pass_count   failed: $fail_count   warnings: $warn_count"
say ""

if [ "$fail_count" -eq 0 ]; then
  say "  \033[32mNested rootless Podman is viable on this template.\033[0m"
  say "  Proceed with the full pod image."
  verdict="viable"
  status=0
elif [ "${FACT[gate_c_memory]:-}" = "UNENFORCED" ] || [ "${FACT[gate_c_pids]:-}" = "UNENFORCED" ]; then
  say "  \033[31mSTOP. Resource limits are not enforced on this template.\033[0m"
  say "  Podman accepts --memory/--cpus/--pids-limit and silently ignores them, so every"
  say "  ExecutionEnvelope would advertise ceilings that do not exist. Do not ship the"
  say "  nested-Podman profile here. Fall back to the container-appliance profile"
  say "  (PUNTY_PODMAN_EXECUTOR_ENABLED=false) or choose a template that grants a"
  say "  writable cgroup subtree."
  verdict="limits_unenforced"
  status=1
else
  say "  \033[31mNested rootless Podman is NOT viable on this template.\033[0m"
  verdict="not_viable"
  status=1
fi

for item in "${FATAL[@]:-}"; do [ -n "$item" ] && say "    fatal: $item"; done
for item in "${WARN[@]:-}";  do [ -n "$item" ] && say "    warn:  $item"; done

# Machine-readable tail, so the result can be pasted straight back into the design.
say ""
say "--- probe json ---"
{
  printf '{"verdict":"%s","passed":%d,"failed":%d,"warnings":%d' \
    "$verdict" "$pass_count" "$fail_count" "$warn_count"
  for key in "${!FACT[@]}"; do
    printf ',"%s":"%s"' "$key" "${FACT[$key]}"
  done
  printf '}\n'
}

exit "$status"
