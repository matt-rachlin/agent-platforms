"""Verify that the sandbox this deployment claims is the sandbox it actually gets.

``PodmanExecutor`` builds a correct argv on every host. That is not the same as the host
*honouring* it. Two controls fail quietly on a runtime the operator does not configure —
notably a nested container such as a RunPod GPU pod (ADR-020):

* ``:Z`` is a no-op without SELinux, so the workspace is never relabelled and concurrent
  sandboxes share no MCS category separation. The adversarial suite's SELinux test skips
  itself, and the suite still reports green.
* When the outer runtime denies a writable cgroup v2 subtree, rootless Podman emits one
  warning on stderr and then runs the container with ``--memory``, ``--cpus`` and
  ``--pids-limit`` **unapplied**. Nothing in the execution path reads that warning, so
  every ``ExecutionEnvelope`` would advertise ceilings that do not exist.

So every check here observes behaviour rather than reading a version string or asking
Podman what it configured: the cgroup checks start a real container and read
``/sys/fs/cgroup`` from inside it.

Two entry points, matching the house pattern in ``punty.api.app.build_runtime`` — an
explicitly requested runtime never silently degrades to a weaker one:

* :func:`probe_sandbox` never raises. Used by ``doctor`` and by ``health()``.
* :func:`require_sandbox` raises :class:`SandboxUnavailable` listing *every* failure.
  Used at startup when ``PUNTY_PODMAN_EXECUTOR_ENABLED`` is true.

A skipped check is recorded as a failed check. A check that cannot run because its
prerequisite failed is never silently absent — that is the ``scripts/release-gate.sh``
principle ("a gate that can skip its own evidence without saying so is worse than no
gate") applied at runtime.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Minimum Podman that parses ``--userns=keep-id:uid=<u>,gid=<g>``, which
# ``PodmanExecutor._default_userns`` emits unconditionally. Below this the flag is a
# parse error and every container fails.
MIN_PODMAN_VERSION = (4, 3)

# Sub-ID range wide enough to cover the in-container agent UID (10001) plus the ranges
# either side of it. A shorter range makes keep-id mapping fail.
MIN_SUBID_COUNT = 65536

# Filesystems that cannot host a container graphroot. overlayfs cannot be stacked on
# overlayfs; network filesystems lack the locking and xattr behaviour the store needs.
UNUSABLE_GRAPHROOT_FILESYSTEMS = frozenset({"overlayfs", "nfs", "fuseblk", "smb2", "cifs"})

_PROBE_TIMEOUT = 30.0


class SandboxUnavailable(RuntimeError):
    """The sandboxed executor was requested but cannot be honoured on this host."""

    def __init__(self, probe: SandboxProbe) -> None:
        super().__init__(probe.failure_summary())
        self.probe = probe


@dataclass(frozen=True, slots=True)
class SandboxCheck:
    """One observation. ``control`` names the runtime-profile entry it attests."""

    name: str
    passed: bool
    evidence: str
    control: str | None = None
    required: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "evidence": self.evidence,
            "control": self.control,
            "required": self.required,
        }


@dataclass(frozen=True, slots=True)
class SandboxProbe:
    """The ordered result of a probe run."""

    checks: tuple[SandboxCheck, ...] = field(default_factory=tuple)
    profile_id: str = "runpod-nested-v1"

    @property
    def failures(self) -> tuple[SandboxCheck, ...]:
        return tuple(c for c in self.checks if c.required and not c.passed)

    @property
    def advisories(self) -> tuple[SandboxCheck, ...]:
        return tuple(c for c in self.checks if not c.required and not c.passed)

    @property
    def ok(self) -> bool:
        return not self.failures

    @property
    def resource_limits_enforced(self) -> bool:
        """False when any cgroup ceiling was accepted and then ignored.

        Separated out because this is the failure that looks healthy: containers run,
        tool calls succeed, and only the limits are fiction.
        """

        names = {"cgroup_memory_enforced", "cgroup_pids_enforced", "cgroup_cpu_enforced"}
        return all(c.passed for c in self.checks if c.name in names)

    @property
    def unattested_controls(self) -> tuple[str, ...]:
        seen = [c.control for c in self.checks if not c.passed and c.control]
        return tuple(dict.fromkeys(c for c in seen if c))

    def failure_summary(self) -> str:
        if self.ok:
            return "sandbox probe passed"
        lines = [
            f"The sandboxed Podman executor was requested but {len(self.failures)} "
            f"required check(s) failed on this host:"
        ]
        lines.extend(f"  - {c.name}: {c.evidence}" for c in self.failures)
        lines.append(
            "Set PUNTY_PODMAN_EXECUTOR_ENABLED=false to run without sandboxed tools, or "
            "deploy on a host that satisfies deploy/runtime-profiles/. See ADR-020."
        )
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "ok": self.ok,
            "resource_limits_enforced": self.resource_limits_enforced,
            "unattested_controls": list(self.unattested_controls),
            "checks": [c.as_dict() for c in self.checks],
        }


def _run(argv: list[str], timeout: float = _PROBE_TIMEOUT) -> tuple[int, str, str]:
    """Run a command with a scrubbed environment.

    The environment is scrubbed for the same reason ``PodmanExecutor.execute_one_shot``
    scrubs it: Podman configuration must come from files under ``$HOME``, never from
    inherited variables, or different call sites resolve different graphroots.
    """

    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
    }
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False, env=env
        )
    except Exception as exc:  # noqa: BLE001 - any failure is a failed check, never a raise
        return 1, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _parse_version(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in text.strip().split(".")[:3]:
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _subid_count(path: str, username: str, uid: int) -> int:
    file = Path(path)
    if not file.exists():
        return 0
    total = 0
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split(":")
        if len(fields) != 3:
            continue
        # Accept the numeric form as an alternate key: some hosts key sub-ID ranges by
        # UID rather than by name.
        if fields[0] not in (username, str(uid)):
            continue
        if fields[2].strip().isdigit():
            total += int(fields[2].strip())
    return total


def _filesystem_type(path: Path) -> str:
    code, out, _ = _run(["stat", "-f", "-c", "%T", str(path)], timeout=5.0)
    return out.strip() if code == 0 else "unknown"


def probe_sandbox(
    image: str,
    user: str = "10001:10001",
    *,
    allow_vfs: bool | None = None,
    profile_id: str = "runpod-nested-v1",
) -> SandboxProbe:
    """Observe whether this host can honour the sandbox posture. Never raises."""

    if allow_vfs is None:
        allow_vfs = os.environ.get("PUNTY_PODMAN_ALLOW_VFS", "false").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    checks: list[SandboxCheck] = []

    def record(
        name: str,
        passed: bool,
        evidence: str,
        control: str | None = None,
        required: bool = True,
    ) -> bool:
        checks.append(SandboxCheck(name, passed, evidence, control, required))
        return passed

    def skip(name: str, because: str, control: str | None = None) -> None:
        # A skipped check is a failed check. Never record an absence.
        checks.append(SandboxCheck(name, False, f"skipped: {because}", control, True))

    uid_text, _, gid_text = user.partition(":")

    # 1 - binary present
    binary = shutil.which("podman")
    if not record("podman_present", binary is not None, binary or "podman not on PATH"):
        for name in (
            "podman_version",
            "rootless",
            "subid_ranges",
            "newuidmap_capable",
            "multi_range_map",
            "storage_driver",
            "graphroot_filesystem",
            "image_pinned_by_digest",
            "image_present",
            "container_runs",
            "cgroup_memory_enforced",
            "cgroup_pids_enforced",
            "cgroup_cpu_enforced",
            "egress_denied",
            "read_only_rootfs",
        ):
            skip(name, "podman is not installed")
        return SandboxProbe(tuple(checks), profile_id)

    # 2 - version supports keep-id:uid=,gid=
    _, version_out, _ = _run(["podman", "--version"], timeout=10.0)
    version = _parse_version(version_out.replace("podman version", "").strip())
    record(
        "podman_version",
        version >= MIN_PODMAN_VERSION,
        f"{version_out or 'unknown'} (need >= {'.'.join(str(p) for p in MIN_PODMAN_VERSION)} "
        "for --userns=keep-id:uid=,gid=)",
    )

    # 3 - genuinely rootless
    _, rootless_out, _ = _run(
        ["podman", "info", "--format", "{{.Host.Security.Rootless}}"], timeout=15.0
    )
    euid = os.geteuid()
    record(
        "rootless",
        euid != 0 and rootless_out.strip().lower() == "true",
        f"euid={euid}, podman reports rootless={rootless_out.strip() or 'unknown'}",
        control="rootless_user_namespace",
    )

    # 4 - sub-ID ranges. Resolve the username from the passwd database: $USER is routinely
    #     unset under a supervisor, and keying off it silently reports "no ranges".
    try:
        username = pwd.getpwuid(euid).pw_name
    except KeyError:
        username = str(euid)
    sub_uid = _subid_count("/etc/subuid", username, euid)
    sub_gid = _subid_count("/etc/subgid", username, euid)
    record(
        "subid_ranges",
        sub_uid >= MIN_SUBID_COUNT and sub_gid >= MIN_SUBID_COUNT,
        f"{username}: subuid={sub_uid}, subgid={sub_gid} (need >= {MIN_SUBID_COUNT} each)",
        control="rootless_user_namespace",
    )

    # 5 - setuid helpers. Without these Podman falls back to a single-ID mapping and
    #     --user 10001:10001 can never be satisfied.
    helper_notes: list[str] = []
    helpers_ok = True
    # Each helper carries the capability for the id space it writes: newuidmap needs
    # CAP_SETUID, newgidmap needs CAP_SETGID. Requiring cap_setuid from both — as this
    # did — fails every correctly configured host, because a distribution ships
    # newgidmap with cap_setgid and nothing else. The result was a service that refused
    # to boot precisely where the sandbox was properly set up.
    for helper, required_capability in (
        ("newuidmap", "cap_setuid"),
        ("newgidmap", "cap_setgid"),
    ):
        path = shutil.which(helper)
        if path is None:
            helpers_ok = False
            helper_notes.append(f"{helper}: missing")
            continue
        code, caps, _ = _run(["getcap", path], timeout=5.0)
        has_caps = code == 0 and required_capability in caps
        try:
            has_setuid = bool(Path(path).stat().st_mode & 0o4000)
        except OSError:
            has_setuid = False
        if not (has_caps or has_setuid):
            helpers_ok = False
            helper_notes.append(f"{helper}: no {required_capability} and not setuid-root")
        else:
            helper_notes.append(f"{helper}: ok")
    record(
        "newuidmap_capable",
        helpers_ok,
        "; ".join(helper_notes),
        control="rootless_user_namespace",
    )

    # 6 - the mapping actually materialises
    code, uid_map, map_err = _run(["podman", "unshare", "cat", "/proc/self/uid_map"])
    map_ranges = len([ln for ln in uid_map.splitlines() if ln.strip()])
    userns_ok = record(
        "multi_range_map",
        code == 0 and map_ranges >= 2,
        f"{map_ranges} range(s) in uid_map" + (f"; {map_err}" if map_err else ""),
        control="rootless_user_namespace",
    )

    # 7 - storage driver. vfs has no copy-on-write: every image layer and every container
    #     is a full tree copy, which the one-container-per-tool-call model cannot absorb.
    _, driver, _ = _run(["podman", "info", "--format", "{{.Store.GraphDriverName}}"], timeout=15.0)
    driver = driver.strip()
    record(
        "storage_driver",
        driver == "overlay" or (driver == "vfs" and allow_vfs),
        f"{driver or 'unknown'}"
        + (
            " (vfs explicitly allowed via PUNTY_PODMAN_ALLOW_VFS)"
            if driver == "vfs" and allow_vfs
            else ""
        )
        + (" - vfs has no copy-on-write" if driver == "vfs" and not allow_vfs else ""),
    )

    # 8 - graphroot filesystem
    _, graphroot, _ = _run(["podman", "info", "--format", "{{.Store.GraphRoot}}"], timeout=15.0)
    fstype = _filesystem_type(Path(graphroot)) if graphroot else "unknown"
    record(
        "graphroot_filesystem",
        fstype not in UNUSABLE_GRAPHROOT_FILESYSTEMS,
        f"{graphroot or 'unknown'} is {fstype}",
    )

    # 9 - immutability of what will run
    pinned = "@sha256:" in image or image.startswith("sha256:")
    record("image_pinned_by_digest", pinned, image, control="image_pinned_by_digest")

    # 10 - plan_container uses --pull=never, so the image must already be local
    code, _, _ = _run(["podman", "image", "exists", image], timeout=20.0)
    image_ok = record(
        "image_present",
        code == 0,
        f"{image} {'present' if code == 0 else 'not in local storage (plan_container uses --pull=never)'}",
    )

    # 11-16 - behavioural checks against a real container, using the posture
    #         plan_container actually emits.
    base = [
        "podman",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--user={user}",
    ]
    if userns_ok and uid_text.isdigit() and gid_text.isdigit():
        base.append(f"--userns=keep-id:uid={uid_text},gid={gid_text}")

    behavioural = (
        "container_runs",
        "cgroup_memory_enforced",
        "cgroup_pids_enforced",
        "cgroup_cpu_enforced",
        "egress_denied",
        "read_only_rootfs",
    )
    if not image_ok:
        for name in behavioural:
            skip(name, "sandbox image is not present")
        return SandboxProbe(tuple(checks), profile_id)

    code, out, err = _run([*base, image, "id", "-u"])
    runs_ok = record(
        "container_runs",
        code == 0 and out.strip() == uid_text,
        f"exit={code}, uid={out.strip() or '<none>'}"
        + (f", {err.splitlines()[-1]}" if err else ""),
    )

    if not runs_ok:
        for name in behavioural[1:]:
            skip(
                name,
                "no container could be started (the outer runtime most likely denies mount())",
                control="cgroup_v2_resource_enforcement" if "cgroup" in name else None,
            )
        return SandboxProbe(tuple(checks), profile_id)

    # These three are the point of the whole module. Podman accepts the flags on a host
    # with a read-only cgroup tree and then does not apply them.
    _, mem, _ = _run([*base, "--memory", "64m", image, "cat", "/sys/fs/cgroup/memory.max"])
    record(
        "cgroup_memory_enforced",
        mem.strip() == "67108864",
        f"memory.max={mem.strip() or '<empty>'} (expected 67108864 for --memory 64m)",
        control="cgroup_v2_resource_enforcement",
    )

    _, pids, _ = _run([*base, "--pids-limit", "8", image, "cat", "/sys/fs/cgroup/pids.max"])
    record(
        "cgroup_pids_enforced",
        pids.strip() == "8",
        f"pids.max={pids.strip() or '<empty>'} (expected 8 for --pids-limit 8)",
        control="cgroup_v2_resource_enforcement",
    )

    _, cpu, _ = _run([*base, "--cpus", "1", image, "cat", "/sys/fs/cgroup/cpu.max"])
    record(
        "cgroup_cpu_enforced",
        bool(cpu.strip()) and not cpu.strip().startswith("max"),
        f"cpu.max={cpu.strip() or '<empty>'} (expected a quota, not 'max')",
        control="cgroup_v2_resource_enforcement",
    )

    code, out, _ = _run(
        [
            *base,
            image,
            "python3",
            "-c",
            "import socket;s=socket.socket();s.settimeout(3);print(s.connect_ex(('1.1.1.1',443)))",
        ]
    )
    record(
        "egress_denied",
        code != 0 or out.strip() not in {"0", ""},
        f"connect_ex returned {out.strip() or f'<no output, exit {code}>'}",
        control="default_deny_egress",
    )

    code, _, _ = _run([*base, image, "touch", "/probe-write"])
    record(
        "read_only_rootfs",
        code != 0,
        f"touch / exited {code} (non-zero means the rootfs is read-only)",
        control="read_only_root_filesystem",
    )

    # 17 - SELinux is REPORTED, never required. On a Debian/Ubuntu pod it is always
    #      absent, and making it fatal would make ADR-020's profile impossible. It feeds
    #      the withdrawn-controls list instead of blocking startup.
    selinux_present = Path("/sys/fs/selinux/enforce").exists()
    record(
        "selinux_mcs_isolation",
        selinux_present,
        "SELinux present; ':Z' relabel is effective"
        if selinux_present
        else "SELinux absent; ':Z' is a no-op and concurrent sandboxes share no MCS category",
        control="selinux_mcs_isolation",
        required=False,
    )

    return SandboxProbe(tuple(checks), profile_id)


def require_sandbox(
    image: str,
    user: str = "10001:10001",
    *,
    allow_vfs: bool | None = None,
    profile_id: str = "runpod-nested-v1",
) -> SandboxProbe:
    """Probe, and refuse to continue if the requested sandbox cannot be honoured.

    Mirrors ``build_runtime``: an operator who asked for the sandboxed executor never
    silently gets a weaker one. There is no fallback path to take by accident, because
    ``plan_container`` already refuses with ``backend_disabled`` when the backend is off.
    """

    probe = probe_sandbox(image, user, allow_vfs=allow_vfs, profile_id=profile_id)
    if not probe.ok:
        raise SandboxUnavailable(probe)
    return probe
