from __future__ import annotations

import os
import platform
import pwd
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from punty.config import env_flag


def _command(argv: list[str], timeout: float = 3.0) -> dict[str, Any]:
    path = shutil.which(argv[0])
    if path is None:
        return {"available": False, "command": argv[0]}
    try:
        result = subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)
        return {
            "available": True,
            "path": path,
            "returncode": result.returncode,
            "stdout": result.stdout.strip()[:20_000],
            "stderr": result.stderr.strip()[:4_000],
        }
    except Exception as exc:
        return {"available": True, "path": path, "error": f"{type(exc).__name__}: {exc}"}


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _read_os_release() -> dict[str, str]:
    path = Path("/etc/os-release")
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"')
    return values


def _memory_total_bytes() -> int | None:
    path = Path("/proc/meminfo")
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            return int(parts[1]) * 1024 if len(parts) >= 2 else None
    return None


def _current_subid(path: str) -> str | None:
    file = Path(path)
    if not file.exists():
        return None
    # Resolve the name from the passwd database rather than $USER. Under a supervisor,
    # a bare `su -c`, or a container entrypoint, $USER is routinely unset, and falling
    # back to the numeric uid then fails to match a file keyed by name — reporting "no
    # ranges" for a correctly configured host.
    uid = os.getuid()
    try:
        username = pwd.getpwuid(uid).pw_name
    except KeyError:
        username = str(uid)
    keys = {username, str(uid)}
    matches = [
        line
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.split(":", 1)[0] in keys
    ]
    return "\n".join(matches) or None


def collect_doctor_report() -> dict[str, Any]:
    cgroup_v2 = Path("/sys/fs/cgroup/cgroup.controllers").exists()
    os_release = _read_os_release()
    report: dict[str, Any] = {
        "system": {
            "platform": platform.platform(),
            "distribution": os_release.get("PRETTY_NAME") or os_release.get("NAME"),
            "distribution_id": os_release.get("ID"),
            "distribution_version": os_release.get("VERSION_ID"),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
            "kernel": platform.release(),
            "cpu_count": os.cpu_count(),
            "memory_total_bytes": _memory_total_bytes(),
            "uid": os.getuid(),
            "gid": os.getgid(),
            "wayland_display": bool(os.getenv("WAYLAND_DISPLAY")),
            "wayland_socket": os.getenv("WAYLAND_DISPLAY"),
            "desktop": os.getenv("XDG_CURRENT_DESKTOP"),
            "session_type": os.getenv("XDG_SESSION_TYPE"),
            "session_id": os.getenv("XDG_SESSION_ID"),
            "cgroup_v2": cgroup_v2,
            "subuid": _current_subid("/etc/subuid"),
            "subgid": _current_subid("/etc/subgid"),
        },
        "tools": {
            "git": _command(["git", "--version"]),
            "uv": _command(["uv", "--version"]),
            "node": _command(["node", "--version"]),
            "npm": _command(["npm", "--version"]),
            "podman": _command(["podman", "info", "--format", "json"], timeout=8),
            "docker": _command(["docker", "info"], timeout=8),
            "systemctl_user": _command(["systemctl", "--user", "is-system-running"], timeout=5),
            "nvidia_smi": _command(
                [
                    "nvidia-smi",
                    "--query-gpu=index,name,memory.total,driver_version,pci.bus_id",
                    "--format=csv,noheader",
                ],
                timeout=8,
            ),
            "nvidia_ctk": _command(["nvidia-ctk", "--version"]),
            "ollama": _command(["ollama", "--version"]),
            "hyprctl_monitors": _command(["hyprctl", "monitors", "-j"], timeout=5),
            "wlr_randr": _command(["wlr-randr"], timeout=5),
            "xrandr": _command(["xrandr", "--current"], timeout=5),
            "getenforce": _command(["getenforce"]),
        },
        "ports": {
            str(port): {"available": _port_available(port)}
            for port in (8000, 5432, 4222, 8222, 11434, 8001)
        },
        "paths": {
            "cwd": str(Path.cwd()),
            "home": str(Path.home()),
            "workspace_writable": os.access(Path.cwd(), os.W_OK),
            "free_bytes": shutil.disk_usage(Path.cwd()).free,
        },
    }
    # The sandbox probe starts real containers, so it runs only when the operator has
    # actually asked for the sandboxed executor. Reporting it here means `doctor` can
    # diagnose a host before the control plane tries to start on it and refuses.
    if env_flag("PUNTY_PODMAN_EXECUTOR_ENABLED", False):
        from punty.system.sandbox_probe import probe_sandbox

        report["sandbox"] = probe_sandbox(
            os.getenv("PUNTY_PODMAN_IMAGE", "localhost/punty-worker:dev"),
            os.getenv("PUNTY_PODMAN_USER", "10001:10001"),
        ).as_dict()
    else:
        report["sandbox"] = {"probed": False, "reason": "PUNTY_PODMAN_EXECUTOR_ENABLED is false"}

    required_ok = report["tools"]["git"].get("available", False)
    report["summary"] = {
        "required_ok": bool(required_ok),
        "container_runtime_available": bool(
            report["tools"]["podman"].get("available") or report["tools"]["docker"].get("available")
        ),
        "nvidia_available": bool(
            report["tools"]["nvidia_smi"].get("available")
            and report["tools"]["nvidia_smi"].get("returncode") == 0
        ),
        "recommended_next": [
            "Run scripts/collect-system-info.sh and commit only the redacted report under local/system-info/.",
            "Use Claude Code with local/CLAUDE_LOCAL_FINISH_PROMPT.md.",
            "Do not enable the Podman executor until its security checks pass.",
        ],
    }
    return report


def format_doctor_report(report: dict[str, Any]) -> str:
    lines = ["Punty doctor", "=" * 40]
    system = report["system"]
    lines.extend(
        [
            f"Platform: {system['platform']}",
            f"Python: {system['python']}",
            f"Wayland: {system['wayland_display']} ({system['desktop'] or 'unknown'})",
            f"cgroup v2: {system['cgroup_v2']}",
            "",
            "Tools:",
        ]
    )
    for name, result in report["tools"].items():
        available = "yes" if result.get("available") else "no"
        detail = (
            result.get("stdout", "").splitlines()[0]
            if result.get("stdout")
            else result.get("error", "")
        )
        lines.append(f"  {name:16} {available:3} {detail[:100]}")
    lines.append("")
    lines.append("Ports:")
    for port, value in report["ports"].items():
        lines.append(f"  {port:5} {'available' if value['available'] else 'in use'}")
    lines.append("")
    lines.append(f"Required baseline: {'OK' if report['summary']['required_ok'] else 'INCOMPLETE'}")
    lines.append(
        f"Container runtime: {'detected' if report['summary']['container_runtime_available'] else 'not detected'}"
    )
    lines.append(
        f"NVIDIA GPU: {'detected' if report['summary']['nvidia_available'] else 'not detected'}"
    )
    return "\n".join(lines)
