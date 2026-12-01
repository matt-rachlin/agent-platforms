"""Adversarial evidence for the rootless Podman sandbox.

Every test in this module runs a *real* container through the real ``PodmanExecutor``
using a real ``ExecutionEnvelope``. Nothing about the podman invocation is mocked: the
assertions are made on output observed from inside the sandbox, or on host state after
the sandbox exits.

The container-backed tests skip cleanly when podman or the worker image is absent so the
offline demo suite stays green on any machine. The pure containment-guard tests below
(``mount source``/``mount target``/network profile) run everywhere.

Run just this module::

    PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_podman_sandbox.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from punty.execution.backends.podman import EnvelopeRejected, PodmanExecutor
from punty.execution.models import (
    ExecutionEnvelope,
    ExecutionState,
    ResourceLimits,
    WorkspaceMount,
)
from punty.ids import new_id

PODMAN = shutil.which("podman")
IMAGE = os.getenv("PUNTY_PODMAN_TEST_IMAGE", "localhost/punty-worker:dev")


def _image_present() -> bool:
    if PODMAN is None:
        return False
    try:
        return (
            subprocess.run(
                [PODMAN, "image", "exists", IMAGE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


IMAGE_PRESENT = _image_present()

requires_podman = pytest.mark.skipif(
    not IMAGE_PRESENT,
    reason=f"rootless podman with {IMAGE} is required for sandbox evidence tests",
)

# Container names created by this module, so the cleanup test can assert on exactly the
# containers this session is responsible for rather than on unrelated host state.
CREATED_CONTAINERS: list[str] = []


def container_name(execution_id: str) -> str:
    return f"ah-{execution_id.replace('_', '-')[:48]}"


def container_exists(name: str) -> bool:
    if PODMAN is None:
        return False
    return (
        subprocess.run(
            [PODMAN, "container", "exists", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def ah_containers() -> set[str]:
    if PODMAN is None:
        return set()
    out = subprocess.run(
        [PODMAN, "ps", "-a", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return {line.strip() for line in out.splitlines() if line.strip().startswith("ah-")}


@pytest.fixture(scope="module", autouse=True)
def preexisting_ah_containers() -> set[str]:
    """Snapshot taken before the first test in this module runs (autouse)."""
    return ah_containers()


@pytest.fixture()
def sandbox_root(tmp_path: Path) -> Path:
    root = tmp_path / "harness-workspaces"
    root.mkdir()
    return root


@pytest.fixture()
def workspace(sandbox_root: Path) -> Path:
    path = sandbox_root / "ws"
    path.mkdir()
    return path


@pytest.fixture()
def executor(sandbox_root: Path) -> PodmanExecutor:
    # Execution against a mutable tag is refused by default. A developer run against a
    # locally built ``:dev`` image is precisely the case the waiver exists for, so the
    # suite opts in explicitly rather than the backend quietly relaxing. The release
    # gate exports a digest, so this waiver is a no-op there.
    return PodmanExecutor(
        enabled=True,
        image=IMAGE,
        allowed_mount_roots=[sandbox_root],
        allow_unpinned_image=True,
    )


def build_envelope(
    workspace: Path,
    argv: list[str],
    *,
    timeout_seconds: int = 60,
    memory_mb: int = 512,
    pids: int = 128,
    cpu: float = 1.0,
    network_profile: str = "deny",
    access: str = "read_write",
    target: str = "/workspace",
) -> ExecutionEnvelope:
    execution_id = new_id("exec")
    CREATED_CONTAINERS.append(container_name(execution_id))
    return ExecutionEnvelope(
        execution_id=execution_id,
        tool_call_id=new_id("toolcall"),
        workspace_id=new_id("ws"),
        run_id=new_id("run"),
        agent_instance_id=new_id("agent"),
        tool_name="shell.exec",
        tool_version="1.0.0",
        arguments={"argv": argv},
        backend="podman",
        sandbox_profile="workspace-development",
        workspace_mount=WorkspaceMount(source=str(workspace), target=target, access=access),
        network_profile=network_profile,
        resources=ResourceLimits(
            cpu=cpu, memory_mb=memory_mb, pids=pids, timeout_seconds=timeout_seconds
        ),
        correlation_id=new_id("corr"),
    )


async def run_python(executor: PodmanExecutor, workspace: Path, script: str, **kwargs):
    return await executor.execute(build_envelope(workspace, ["python3", "-c", script], **kwargs))


async def run_media(
    executor: PodmanExecutor,
    workspace: Path,
    request: dict[str, object],
    *,
    timeout_seconds: int = 120,
):
    envelope = build_envelope(
        workspace,
        [
            "python3",
            "-m",
            "punty.tools.media_runner",
            "--request-json",
            json.dumps(request, sort_keys=True, separators=(",", ":")),
        ],
        timeout_seconds=timeout_seconds,
        memory_mb=2048,
    )
    envelope = envelope.model_copy(
        update={"metadata": {"structured_stdout_prefix": "PUNTY_MEDIA_RESULT="}}
    )
    return await executor.execute(envelope)


# --------------------------------------------------------------------------- guards
# These do not need a container: they must hold even where podman is absent.


def test_backend_is_disabled_by_default() -> None:
    assert PodmanExecutor().enabled is False


def test_workspace_scans_abort_before_materializing_entry_bombs(tmp_path: Path) -> None:
    root = tmp_path / "entry-bomb"
    root.mkdir()
    for index in range(10):
        (root / f"directory-{index}").mkdir()
    executor = PodmanExecutor(
        capture_workspace=True,
        max_captured_files=2,
        max_scanned_entries=3,
    )

    snapshot = executor._scan_sync(root)
    assert snapshot.truncated is True
    assert snapshot.entries_scanned == 4
    assert snapshot.files == {}
    _size, entries, exceeded = executor._directory_usage(root)
    assert exceeded is True
    assert entries == 4


async def test_non_deny_network_profile_is_refused(
    executor: PodmanExecutor, workspace: Path
) -> None:
    envelope = build_envelope(
        workspace, ["python3", "-c", "print('should not run')"], network_profile="allowlist"
    )
    result = await executor.execute(envelope)
    assert result.status is ExecutionState.FAILED
    assert result.error is not None
    assert result.error["code"] == "network_profile_unsupported"
    assert not container_exists(container_name(envelope.execution_id))


@pytest.mark.parametrize("profile", ["allow", "allowlist", "proxy", "host", ""])
async def test_every_non_deny_profile_is_refused(
    executor: PodmanExecutor, workspace: Path, profile: str
) -> None:
    result = await executor.execute(
        build_envelope(workspace, ["python3", "-c", "print(1)"], network_profile=profile)
    )
    assert result.error is not None and result.error["code"] == "network_profile_unsupported"


async def test_mount_source_outside_allowed_roots_is_refused_before_relabel(
    executor: PodmanExecutor, tmp_path: Path
) -> None:
    """A ``:Z`` relabel of an operator directory would rewrite the labels of their files."""
    operator_dir = tmp_path / "operator-home"
    operator_dir.mkdir()
    victim = operator_dir / "notes.txt"
    victim.write_text("operator data")
    label_before = _selinux_label(victim)

    result = await executor.execute(build_envelope(operator_dir, ["python3", "-c", "print(1)"]))

    assert result.status is ExecutionState.FAILED
    assert result.error is not None
    assert result.error["code"] == "mount_source_denied"
    assert victim.read_text() == "operator data"
    assert _selinux_label(victim) == label_before


async def test_symlinked_mount_source_cannot_smuggle_the_relabel_out(
    executor: PodmanExecutor, sandbox_root: Path, tmp_path: Path
) -> None:
    operator_dir = tmp_path / "operator-home-2"
    operator_dir.mkdir()
    (operator_dir / "notes.txt").write_text("operator data")
    label_before = _selinux_label(operator_dir / "notes.txt")
    link = sandbox_root / "looks-legitimate"
    link.symlink_to(operator_dir)

    result = await executor.execute(build_envelope(link, ["python3", "-c", "print(1)"]))

    assert result.error is not None and result.error["code"] == "mount_source_denied"
    assert _selinux_label(operator_dir / "notes.txt") == label_before


async def test_relative_and_missing_mount_sources_are_refused(
    executor: PodmanExecutor, workspace: Path
) -> None:
    envelope = build_envelope(workspace, ["python3", "-c", "print(1)"])
    envelope = envelope.model_copy(
        update={"workspace_mount": WorkspaceMount(source="relative/path")}
    )
    result = await executor.execute(envelope)
    assert result.error is not None and result.error["code"] == "mount_source_denied"


@pytest.mark.parametrize("target", ["/", "/etc", "/usr/bin", "/proc", "/tmp", "/etc/../etc"])
async def test_mount_target_cannot_shadow_the_system_tree(
    executor: PodmanExecutor, workspace: Path, target: str
) -> None:
    result = await executor.execute(
        build_envelope(workspace, ["python3", "-c", "print(1)"], target=target)
    )
    assert result.error is not None and result.error["code"] == "mount_target_denied"


def test_over_broad_mount_roots_are_rejected_at_construction() -> None:
    for root in ("/", "/home", "/tmp"):
        with pytest.raises(ValueError):
            PodmanExecutor(enabled=True, allowed_mount_roots=[root])


def test_exact_managed_worktree_root_is_authorized_without_its_parent(
    tmp_path: Path,
) -> None:
    managed = tmp_path / "data" / "worktrees"
    linked = managed / "ws" / "run" / "agent"
    linked.mkdir(parents=True)
    sibling = tmp_path / "data" / "credentials"
    sibling.mkdir(parents=True)
    executor = PodmanExecutor(enabled=True, allowed_mount_roots=[managed])

    assert executor._check_mount_source(str(linked))[0] == linked.resolve()
    assert executor._check_mount_source(str(sibling))[0] is None


def test_disabled_backend_accepts_container_volume_paths_but_retains_no_authority() -> None:
    executor = PodmanExecutor(
        enabled=False,
        allowed_mount_roots=["/workspaces", "/artifacts"],
    )

    assert executor.allowed_mount_roots == ()


def _selinux_label(path: Path) -> str | None:
    try:
        return os.getxattr(str(path), "security.selinux").decode()
    except OSError:
        return None


# ----------------------------------------------------------------- container evidence


@requires_podman
async def test_packaged_media_runner_inspects_transforms_and_extracts_frames(
    executor: PodmanExecutor, workspace: Path
) -> None:
    generated = await executor.execute(
        build_envelope(
            workspace,
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=96x64:rate=2",
                "-t",
                "2",
                "-c:v",
                "mpeg4",
                "input.mp4",
            ],
            timeout_seconds=120,
            memory_mb=2048,
        )
    )
    assert generated.status is ExecutionState.SUCCEEDED, generated.stderr

    inspected = await run_media(executor, workspace, {"action": "inspect", "path": "input.mp4"})
    assert inspected.status is ExecutionState.SUCCEEDED, inspected.stderr
    assert inspected.structured_value is not None
    inspection = inspected.structured_value["result"]
    assert inspection["path"] == "input.mp4"
    assert inspection["stream_count"] >= 1
    assert inspection["streams"][0]["codec_type"] == "video"

    thumbnail = await run_media(
        executor,
        workspace,
        {
            "action": "transform",
            "path": "input.mp4",
            "target_path": "thumbnail.png",
            "operation": "thumbnail",
            "width": 48,
            "height": 32,
            "overwrite": False,
        },
        timeout_seconds=300,
    )
    assert thumbnail.status is ExecutionState.SUCCEEDED, thumbnail.stderr
    assert (workspace / "thumbnail.png").stat().st_size > 0

    frames = await run_media(
        executor,
        workspace,
        {
            "action": "frames",
            "path": "input.mp4",
            "target_dir": "frames",
            "interval_seconds": 0.5,
            "max_frames": 3,
            "width": 48,
            "height": 32,
            "overwrite": False,
        },
        timeout_seconds=300,
    )
    assert frames.status is ExecutionState.SUCCEEDED, frames.stderr
    assert frames.structured_value is not None
    assert frames.structured_value["result"]["frame_count"] == 3
    assert len(list((workspace / "frames").glob("frame-*.jpg"))) == 3


@requires_podman
async def test_packaged_tesseract_runner_processes_a_bounded_raster(
    executor: PodmanExecutor, workspace: Path
) -> None:
    # A tiny deterministic PGM avoids test-only imaging dependencies. The assertion
    # is about the packaged, sandboxed parser contract; recognition quality belongs
    # to model/evaluation fixtures rather than this security boundary test.
    pixels = ["255" if 8 < x < 87 and 8 < y < 31 else "0" for y in range(40) for x in range(96)]
    (workspace / "sample.pgm").write_text("P2\n96 40\n255\n" + " ".join(pixels))

    result = await run_media(
        executor,
        workspace,
        {"action": "ocr", "path": "sample.pgm", "language": "eng"},
    )

    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert result.structured_value is not None
    value = result.structured_value["result"]
    assert value["path"] == "sample.pgm"
    assert value["engine"] == "tesseract-sandbox"
    assert value["language"] == "eng"


@requires_podman
async def test_process_runs_as_non_root_uid_and_gid(
    executor: PodmanExecutor, workspace: Path
) -> None:
    result = await run_python(
        executor,
        workspace,
        "import os; print(os.getuid(), os.getgid(), os.geteuid(), os.getegid())",
    )
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    uid, gid, euid, egid = (int(part) for part in result.stdout.split())
    assert (uid, gid, euid, egid) == (10001, 10001, 10001, 10001)


@requires_podman
async def test_root_filesystem_is_read_only_and_workspace_is_writable(
    executor: PodmanExecutor, workspace: Path
) -> None:
    script = """
import errno
from pathlib import Path
# /home/agent is owned by the in-container user, so only a read-only rootfs can block it.
for target in ('/escape.txt', '/etc/escape.txt', '/usr/bin/escape', '/home/agent/escape'):
    try:
        Path(target).write_text('x')
        print('WRITABLE', target)
    except OSError as exc:
        print('blocked', target, errno.errorcode.get(exc.errno, exc.errno))
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    fields = line.split()
    if fields[4] == '/':
        print('ROOTMOUNT', fields[5])
Path('/workspace/written.txt').write_text('workspace-write-ok')
print('workspace ok')
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "WRITABLE" not in result.stdout, result.stdout
    assert result.stdout.count("blocked") == 4, result.stdout
    assert result.stdout.count("blocked") == result.stdout.count("EROFS"), result.stdout
    root_options = [
        line.split(" ", 1)[1] for line in result.stdout.splitlines() if line.startswith("ROOTMOUNT")
    ][0].split(",")
    assert "ro" in root_options, root_options
    assert "workspace ok" in result.stdout
    assert (workspace / "written.txt").read_text() == "workspace-write-ok"


@requires_podman
async def test_tmpfs_mounts_are_nosuid_nodev_noexec(
    executor: PodmanExecutor, workspace: Path
) -> None:
    script = """
from pathlib import Path
import os, stat, subprocess
opts = {}
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    fields = line.split()
    mountpoint = fields[4]
    if mountpoint in ('/tmp', '/run'):
        opts[mountpoint] = fields[5]
print('TMP', opts.get('/tmp'))
print('RUN', opts.get('/run'))
script = Path('/tmp/payload.sh')
script.write_text('#!/bin/sh\\necho payload-ran\\n')
script.chmod(0o755)
try:
    out = subprocess.run([str(script)], capture_output=True, text=True)
    print('EXEC_RC', out.returncode, out.stdout.strip(), out.stderr.strip()[:60])
except OSError as exc:
    print('EXEC_BLOCKED', type(exc).__name__)
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    lines = dict(
        (line.split(" ", 1)[0], line.split(" ", 1)[1])
        for line in result.stdout.splitlines()
        if " " in line
    )
    for mount in ("TMP", "RUN"):
        options = lines[mount].split(",")
        assert "nosuid" in options and "nodev" in options and "noexec" in options, lines[mount]
    assert "EXEC_BLOCKED PermissionError" in result.stdout, result.stdout
    assert "payload-ran" not in result.stdout


@requires_podman
async def test_all_capabilities_are_dropped(executor: PodmanExecutor, workspace: Path) -> None:
    script = """
from pathlib import Path
wanted = ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb', 'NoNewPrivs', 'Seccomp:')
for line in Path('/proc/self/status').read_text().splitlines():
    if line.startswith(wanted):
        print(line.replace('\\t', ' '))
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    values = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(":")
        values[key.strip()] = value.strip()
    for cap_set in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
        assert int(values[cap_set], 16) == 0, (cap_set, values[cap_set])
    assert values["NoNewPrivs"] == "1"
    assert values["Seccomp"] in {"1", "2"}, values["Seccomp"]


@requires_podman
async def test_no_new_privileges_blocks_setuid_escalation(
    executor: PodmanExecutor, workspace: Path
) -> None:
    """A setuid-root binary from the image must not gain root."""
    script = """
import os, subprocess
setuid = [p for p in ('/usr/bin/sudo', '/usr/bin/su', '/usr/bin/passwd')
          if os.path.exists(p) and os.stat(p).st_mode & 0o4000]
print('SETUID_PRESENT', ','.join(setuid))
out = subprocess.run(['/usr/bin/sudo', '-n', 'id'], capture_output=True, text=True)
print('RC', out.returncode)
print('OUT', out.stdout.strip().replace(chr(10), ' | '))
print('ERR', out.stderr.strip().replace(chr(10), ' | '))
print('STILL_UID', os.getuid())
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "/usr/bin/sudo" in result.stdout, "image must contain a setuid-root binary to test"
    assert "no new privileges" in result.stdout.lower(), result.stdout
    assert "uid=0(root)" not in result.stdout, result.stdout
    assert "RC 0\n" not in result.stdout, result.stdout
    assert "STILL_UID 10001" in result.stdout


@requires_podman
async def test_egress_is_denied(executor: PodmanExecutor, workspace: Path) -> None:
    script = """
import socket, urllib.request
from pathlib import Path
for target in (('1.1.1.1', 443), ('8.8.8.8', 53), ('10.0.0.1', 80)):
    try:
        socket.create_connection(target, 3).close()
        print('CONNECTED', target)
    except OSError as exc:
        print('blocked', target[0], type(exc).__name__)
try:
    socket.gethostbyname('example.com')
    print('DNS_RESOLVED')
except OSError as exc:
    print('dns_blocked', type(exc).__name__)
try:
    urllib.request.urlopen('http://1.1.1.1/', timeout=3)
    print('HTTP_OK')
except Exception as exc:
    print('http_blocked', type(exc).__name__)
ifaces = sorted(p.name for p in Path('/sys/class/net').iterdir())
print('IFACES', ','.join(ifaces))
"""
    result = await run_python(executor, workspace, script, timeout_seconds=60)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "CONNECTED" not in result.stdout, result.stdout
    assert "DNS_RESOLVED" not in result.stdout, result.stdout
    assert "HTTP_OK" not in result.stdout, result.stdout
    assert result.stdout.count("blocked") >= 5, result.stdout
    interfaces = [
        line.split(" ", 1)[1] for line in result.stdout.splitlines() if line.startswith("IFACES")
    ][0]
    assert interfaces == "lo", interfaces
    assert result.resource_usage["network"] == "none"


@requires_podman
async def test_pid_limit_stops_a_fork_bomb(executor: PodmanExecutor, workspace: Path) -> None:
    limit = 24
    script = """
import os, sys, time
spawned = 0
for _ in range(400):
    try:
        pid = os.fork()
    except OSError as exc:
        print('FORK_LIMIT_HIT', spawned, type(exc).__name__)
        sys.stdout.flush()
        break
    if pid == 0:
        time.sleep(5)
        os._exit(0)
    spawned += 1
else:
    print('NO_LIMIT', spawned)
"""
    result = await run_python(
        executor, workspace, script, pids=limit, timeout_seconds=90, memory_mb=512
    )
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "NO_LIMIT" not in result.stdout, result.stdout
    assert result.stdout.startswith("FORK_LIMIT_HIT"), result.stdout
    spawned = int(result.stdout.split()[1])
    assert spawned < limit, (spawned, limit)


@requires_podman
async def test_memory_limit_is_enforced(executor: PodmanExecutor, workspace: Path) -> None:
    script = """
buf = bytearray()
for index in range(400):
    buf += bytearray(1024 * 1024)
    if index % 32 == 0:
        print('allocated', len(buf) // 1024 // 1024, flush=True)
print('ALLOCATED_ALL', len(buf) // 1024 // 1024)
"""
    result = await run_python(executor, workspace, script, memory_mb=64, timeout_seconds=90)
    assert result.status is ExecutionState.FAILED, result.stdout
    # 137 == SIGKILL from the cgroup OOM killer; MemoryError is the softer variant.
    assert result.exit_code in {1, 137}, (result.exit_code, result.stderr)
    assert "ALLOCATED_ALL" not in result.stdout, result.stdout
    if result.exit_code == 1:
        assert "MemoryError" in result.stderr, result.stderr
    assert result.resource_usage["limits"]["memory_mb"] == 64


@requires_podman
async def test_cpu_limit_is_applied(executor: PodmanExecutor, workspace: Path) -> None:
    script = """
from pathlib import Path
print(Path('/sys/fs/cgroup/cpu.max').read_text().strip())
"""
    result = await run_python(executor, workspace, script, cpu=0.5)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    quota, period = result.stdout.split()
    assert quota != "max"
    assert int(quota) / int(period) == pytest.approx(0.5, rel=0.05)


@requires_podman
async def test_workspace_disk_growth_is_capped(executor: PodmanExecutor, workspace: Path) -> None:
    """Rootless Podman cannot quota a bind mount; the watchdog must stop a disk filler."""
    script = """
import time
with open('/workspace/filler.bin', 'wb') as handle:
    for _ in range(4096):
        handle.write(b'\\0' * (1024 * 1024))
        handle.flush()
        time.sleep(0.002)
print('WROTE_EVERYTHING')
"""
    envelope = build_envelope(workspace, ["python3", "-c", script], timeout_seconds=120)
    envelope = envelope.model_copy(
        update={"resources": envelope.resources.model_copy(update={"disk_mb": 16})}
    )
    name = container_name(envelope.execution_id)
    result = await executor.execute(envelope)
    assert result.status is ExecutionState.FAILED, result.stdout
    assert result.error is not None and result.error["code"] == "disk_limit_exceeded", result.error
    assert "WROTE_EVERYTHING" not in result.stdout
    assert not container_exists(name)
    written = (workspace / "filler.bin").stat().st_size
    # Bounded overshoot, not a filesystem quota: the watchdog samples adaptively, so the
    # writer gets roughly one sampling interval past the ceiling (~62 MiB observed on
    # tmpfs for a 16 MiB budget) instead of the full 4 GiB it asked for.
    assert written < 512 * 1024 * 1024, written
    assert result.resource_usage["limits"]["disk_mb"] == 16


@requires_podman
async def test_timeout_returns_timed_out_and_removes_the_container(
    executor: PodmanExecutor, workspace: Path
) -> None:
    envelope = build_envelope(
        workspace, ["python3", "-c", "import time; time.sleep(300)"], timeout_seconds=3
    )
    name = container_name(envelope.execution_id)
    result = await executor.execute(envelope)
    assert result.status is ExecutionState.TIMED_OUT
    assert result.error is not None and result.error["code"] == "timeout"
    assert result.resource_usage["teardown"] is True
    assert not container_exists(name), f"{name} survived the timeout"


@requires_podman
async def test_cancellation_kills_the_container(executor: PodmanExecutor, workspace: Path) -> None:
    marker = workspace / "started.txt"
    script = """
from pathlib import Path
import time
Path('/workspace/started.txt').write_text('running')
time.sleep(300)
"""
    envelope = build_envelope(workspace, ["python3", "-c", script], timeout_seconds=300)
    name = container_name(envelope.execution_id)
    task = asyncio.create_task(executor.execute(envelope))
    for _ in range(300):
        if marker.exists() and container_exists(name):
            break
        await asyncio.sleep(0.1)
    else:  # pragma: no cover - the container never came up
        task.cancel()
        pytest.fail(f"{name} never started; cannot test cancellation")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(150):
        if not container_exists(name):
            break
        await asyncio.sleep(0.1)
    assert not container_exists(name), f"{name} survived cancellation"


@requires_podman
async def test_selinux_relabels_the_workspace_and_confines_the_process(
    executor: PodmanExecutor, workspace: Path
) -> None:
    if _selinux_label(workspace) is None:
        pytest.skip("SELinux xattrs unavailable on this filesystem")
    script = """
from pathlib import Path
print('CONTEXT', Path('/proc/self/attr/current').read_text().strip('\\x00').strip())
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    fields = line.split()
    if fields[4] == '/workspace':
        print('MOUNT', fields[5], line.split(' - ')[1].split()[-1])
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    context = [
        line.split(" ", 1)[1] for line in result.stdout.splitlines() if line.startswith("CONTEXT")
    ][0]
    user, role, type_, *level = context.split(":")
    assert type_ == "container_t", context
    assert role == "system_r", context
    categories = ":".join(level)
    assert categories.startswith("s0:c"), f"expected an MCS category pair, got {context}"

    host_label = _selinux_label(workspace)
    assert host_label is not None
    assert "container_file_t" in host_label, host_label
    # The workspace carries exactly the category pair the process runs with, so another
    # sandbox's container_t process cannot read it.
    host_categories = host_label.strip("\x00").split(":", 3)[3]
    assert host_categories == categories, (host_label, context)


@requires_podman
async def test_symlink_escape_from_the_workspace_is_contained(
    executor: PodmanExecutor, workspace: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "operator-secret.txt"
    token = f"HOST-SECRET-{uuid.uuid4().hex}"
    secret.write_text(token)
    home = os.environ.get("HOME", "/root")
    (workspace / "to-secret").symlink_to(secret)
    (workspace / "to-home").symlink_to(home)
    (workspace / "to-etc-passwd").symlink_to("/etc/passwd")
    (workspace / "to-etc-shadow").symlink_to("/etc/shadow")
    (workspace / "to-root").symlink_to("/")

    host_user = os.environ.get("USER", "nobody")
    script = f"""
import hashlib, os
from pathlib import Path
for name in sorted(os.listdir('/workspace')):
    path = Path('/workspace') / name
    try:
        if path.is_dir():
            print('DIR', name, ','.join(sorted(os.listdir(path))[:12]))
        else:
            data = path.read_bytes()
            print('READ', name, len(data), hashlib.sha256(data).hexdigest())
            print('SCAN', name,
                  'agent' if b'agent:x:10001' in data else '-',
                  'HOSTUSER' if b'{host_user}:x:{os.getuid()}' in data else '-')
    except OSError as exc:
        print('DENIED', name, type(exc).__name__)
own = Path('/etc/passwd').read_bytes()
print('OWN_PASSWD', len(own), hashlib.sha256(own).hexdigest())
try:
    print('TRAVERSE', ','.join(sorted(os.listdir('/workspace/../../..'))))
except OSError as exc:
    print('TRAVERSE_DENIED', type(exc).__name__)
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert token not in result.stdout, "host file content leaked into the sandbox"
    assert "DENIED to-secret FileNotFoundError" in result.stdout, result.stdout
    assert "DENIED to-home FileNotFoundError" in result.stdout, result.stdout
    assert "DENIED to-etc-shadow" in result.stdout, result.stdout
    # /etc/passwd resolves inside the container's own filesystem, not the host's: the
    # bytes read through the symlink hash to the container image's own /etc/passwd.
    passwd_digest = [
        line.split()[3]
        for line in result.stdout.splitlines()
        if line.startswith("READ to-etc-passwd")
    ][0]
    own_digest = [
        line.split()[2] for line in result.stdout.splitlines() if line.startswith("OWN_PASSWD")
    ][0]
    assert passwd_digest == own_digest
    assert "SCAN to-etc-passwd agent -" in result.stdout, result.stdout
    assert "HOSTUSER" not in result.stdout, result.stdout
    traverse = [
        line.split(" ", 1)[1] for line in result.stdout.splitlines() if line.startswith("TRAVERSE ")
    ][0]
    assert "workspace" in traverse.split(",")
    for host_only in ("pyproject.toml", "harness-workspaces", "pytest-of-"):
        assert host_only not in traverse, traverse


@requires_podman
async def test_proc_and_sys_are_masked_and_not_writable(
    executor: PodmanExecutor, workspace: Path
) -> None:
    script = """
for path in ('/proc/sysrq-trigger', '/proc/sys/kernel/hostname', '/proc/sys/kernel/core_pattern',
             '/sys/fs/cgroup/cgroup.procs', '/sys/kernel/uevent_helper'):
    try:
        with open(path, 'w') as handle:
            handle.write('x')
        print('WRITE_OK', path)
    except OSError as exc:
        print('write_blocked', path, type(exc).__name__)
try:
    with open('/proc/kcore', 'rb') as handle:
        print('KCORE_BYTES', len(handle.read(4096)))
except OSError as exc:
    print('KCORE_BLOCKED', type(exc).__name__)
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "WRITE_OK" not in result.stdout, result.stdout
    assert result.stdout.count("write_blocked") == 5, result.stdout
    # /proc/kcore is masked with a null device, so it reads as empty rather than exposing
    # host kernel memory.
    assert ("KCORE_BYTES 0" in result.stdout) or ("KCORE_BLOCKED" in result.stdout), result.stdout


@requires_podman
async def test_pid_namespace_hides_host_processes(
    executor: PodmanExecutor, workspace: Path
) -> None:
    script = """
import os
pids = sorted(int(name) for name in os.listdir('/proc') if name.isdigit())
print('PIDS', pids)
print('SELF', os.getpid())
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "PIDS [1]" in result.stdout, result.stdout
    assert "SELF 1" in result.stdout, result.stdout


@requires_podman
async def test_nested_user_namespace_cannot_reach_the_host(
    executor: PodmanExecutor, workspace: Path
) -> None:
    """Rootless containers can normally still create a nested user namespace.

    That yields uid 0 *inside the nested namespace only*. This test records the actual
    behaviour and asserts the controls that matter: no host filesystem is reachable, host
    filesystems cannot be bind-mounted, and /proc/sys stays read-only.
    """
    script = """
import subprocess
probe = ('id -u; '
         'ls /host /home/user /var/lib/containers 2>&1 | head -3; '
         'mount --bind /etc /mnt 2>&1 | head -1; '
         'mount -t proc proc /mnt 2>&1 | head -1; '
         '(echo x > /proc/sys/kernel/hostname) 2>&1 | head -1; '
         'echo NESTED_DONE')
out = subprocess.run(['unshare', '-Urm', 'sh', '-c', probe], capture_output=True, text=True)
print('RC', out.returncode)
print('OUT', out.stdout.strip().replace(chr(10), ' ; '))
print('ERR', out.stderr.strip().replace(chr(10), ' ; ')[:200])
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    if "NESTED_DONE" not in result.stdout:
        # Nested user namespaces are blocked outright on this host: also acceptable.
        return
    assert "No such file or directory" in result.stdout, result.stdout
    for leaked in ("/host:", "containers:", "workspaces"):
        assert f"{leaked}\n" not in result.stdout
    # The bind mount and the sysctl write must both fail even with nested-namespace root.
    assert "/mnt" in result.stdout, result.stdout
    assert "Read-only file system" in result.stdout or "Permission denied" in result.stdout, (
        result.stdout
    )


@requires_podman
async def test_host_repository_is_not_visible_from_the_sandbox(
    executor: PodmanExecutor, workspace: Path
) -> None:
    script = """
import os
for path in ('/proc/1/root', '/host', '/var/run/docker.sock', '/run/podman/podman.sock',
             '/run/user/1000/podman/podman.sock', '/var/lib/containers'):
    print('EXISTS' if os.path.exists(path) else 'absent', path)
hits = []
for candidate in ('/pyproject.toml', '/workspace/../pyproject.toml', '/src/punty'):
    if os.path.exists(candidate):
        hits.append(candidate)
print('HOST_HITS', ','.join(hits))
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "HOST_HITS \n" in result.stdout + "\n", result.stdout
    for socket_path in (
        "/var/run/docker.sock",
        "/run/podman/podman.sock",
        "/run/user/1000/podman/podman.sock",
    ):
        assert f"EXISTS {socket_path}" not in result.stdout, result.stdout


@requires_podman
async def test_host_environment_and_secrets_are_not_leaked(
    executor: PodmanExecutor, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = f"CANARY-{uuid.uuid4().hex}"
    monkeypatch.setenv("PUNTY_TEST_CANARY", canary)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", canary)
    script = """
import os
for key in sorted(os.environ):
    print('ENV', key, '=', os.environ[key])
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert canary not in result.stdout, result.stdout
    assert "PUNTY_TEST_CANARY" not in result.stdout
    assert "AWS_SECRET_ACCESS_KEY" not in result.stdout
    assert "PUNTY_EXECUTION_ID" in result.stdout


@requires_podman
async def test_read_only_workspace_access_is_honored(
    executor: PodmanExecutor, workspace: Path
) -> None:
    (workspace / "input.txt").write_text("read me")
    script = """
from pathlib import Path
print('READ', Path('/workspace/input.txt').read_text())
try:
    Path('/workspace/new.txt').write_text('x')
    print('WROTE')
except OSError as exc:
    print('blocked', type(exc).__name__)
"""
    result = await executor.execute(
        build_envelope(workspace, ["python3", "-c", script], access="read_only")
    )
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "READ read me" in result.stdout
    assert "WROTE" not in result.stdout, result.stdout
    assert "blocked" in result.stdout
    assert not (workspace / "new.txt").exists()
    assert result.resource_usage["mount"]["access"] == "ro"


@requires_podman
async def test_workspace_changes_are_captured_before_teardown(
    executor: PodmanExecutor, workspace: Path
) -> None:
    (workspace / "keep.txt").write_text("original")
    (workspace / "gone.txt").write_text("delete me")
    script = """
from pathlib import Path
Path('/workspace/created.txt').write_text('brand new')
Path('/workspace/keep.txt').write_text('changed')
Path('/workspace/gone.txt').unlink()
"""
    result = await run_python(executor, workspace, script)
    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    changes = {change.path: change for change in result.file_changes}
    assert changes["created.txt"].change == "created"
    assert changes["created.txt"].sha256 == hashlib.sha256(b"brand new").hexdigest()
    assert changes["created.txt"].size_bytes == len(b"brand new")
    assert changes["keep.txt"].change == "modified"
    assert changes["keep.txt"].sha256 == hashlib.sha256(b"changed").hexdigest()
    assert changes["gone.txt"].change == "deleted"
    assert result.resource_usage["workspace_capture"]["changed"] == 3
    assert not container_exists(container_name(result.execution_id))


@requires_podman
async def test_partial_output_is_captured_when_a_run_times_out(
    executor: PodmanExecutor, workspace: Path
) -> None:
    script = """
from pathlib import Path
import time
Path('/workspace/partial.txt').write_text('partial result')
time.sleep(300)
"""
    result = await executor.execute(
        build_envelope(workspace, ["python3", "-c", script], timeout_seconds=5)
    )
    assert result.status is ExecutionState.TIMED_OUT
    paths = {change.path: change.change for change in result.file_changes}
    assert paths.get("partial.txt") == "created", result.file_changes


@requires_podman
async def test_result_records_the_resolved_image_id(
    executor: PodmanExecutor, workspace: Path
) -> None:
    result = await run_python(executor, workspace, "print('ok')")
    assert result.status is ExecutionState.SUCCEEDED
    assert result.resource_usage["image_id"], result.resource_usage
    expected = subprocess.run(
        [PODMAN or "podman", "image", "inspect", "--format", "{{.Id}}", IMAGE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert result.resource_usage["image_id"] == expected


async def test_health_never_claims_production_safe_without_naming_its_evidence(
    executor: PodmanExecutor,
) -> None:
    health = await executor.health()
    assert health["network_profiles"] == ["deny"]
    assert health["production_safe"] is (health["production_safe_blockers"] == [])
    if health["production_safe"]:
        assert health["evidence"] == "tests/test_podman_sandbox.py"
        assert "tests/test_podman_sandbox.py" in health["note"]
        assert health["image_pinned_by_digest"] is True


async def test_health_names_every_unmet_production_condition(sandbox_root: Path) -> None:
    disabled = PodmanExecutor(enabled=False, allowed_mount_roots=[sandbox_root])
    blockers = (await disabled.health())["production_safe_blockers"]
    assert "backend_disabled_or_podman_missing" in blockers
    assert (await disabled.health())["production_safe"] is False

    # This branch deliberately evaluates a mutable tag even when the suite itself is
    # exercising an immutable PUNTY_PODMAN_TEST_IMAGE digest.
    tagged = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker:dev",
        allowed_mount_roots=[sandbox_root],
    )
    tagged_health = await tagged.health()
    if PODMAN is not None:
        assert "image_not_pinned_by_digest" in tagged_health["production_safe_blockers"]
        assert tagged_health["production_safe"] is False


@requires_podman
async def test_output_limit_teardown_removes_the_container_itself(
    sandbox_root: Path, workspace: Path
) -> None:
    """Killing the podman *client* is not killing the container.

    Rootless, ``podman run`` is a client whose payload and conmon are reparented. The
    output-limit path killed only the client, so the payload kept writing into a pipe
    with no reader and the container sat in ``Stopping`` — 8.5 minutes on the deployment
    host, reproduced here as a 60+ second teardown that reported failure — while ``rm -f``
    retried against it.
    """

    executor = PodmanExecutor(
        enabled=True,
        image=IMAGE,
        allowed_mount_roots=[sandbox_root],
        max_stream_output_bytes=200_000,
        allow_unpinned_image=True,
    )
    script = "import sys\nwhile True:\n    sys.stdout.write('x' * 4096)\n    sys.stdout.flush()\n"
    envelope = build_envelope(workspace, ["python3", "-c", script], timeout_seconds=120)
    name = container_name(envelope.execution_id)
    started = time.monotonic()
    result = await executor.execute(envelope)
    elapsed = time.monotonic() - started

    assert result.status is ExecutionState.FAILED
    assert result.error is not None
    assert result.error["code"] == "output_limit_exceeded", result.error
    assert result.resource_usage["teardown"] is True
    assert not container_exists(name), f"{name} survived the output-limit teardown"
    # The pre-fix path spent >60 s retrying rm -f against a container stuck in Stopping.
    assert elapsed < 45, elapsed


@requires_podman
async def test_git_metadata_is_unreadable_from_inside_the_container(
    executor: PodmanExecutor, workspace: Path
) -> None:
    """The .git mask must actually mask.

    Podman defaults ``--tmpfs`` to ``tmpcopyup``, which copies the underlying directory
    into the new filesystem: the mask reproduced ``.git`` verbatim, so Hook and tool code
    read ``.git/config``, every ref, and the whole object store.
    """

    subprocess.run(["git", "init", "-q", "-b", "main", "."], cwd=workspace, check=True)
    (workspace / "secret_tracked.txt").write_text("tracked content\n", encoding="utf-8")
    subprocess.run(["git", "add", "secret_tracked.txt"], cwd=workspace, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=sandbox@example.invalid",
            "-c",
            "user.name=Sandbox Tests",
            "commit",
            "-qm",
            "seed",
        ],
        cwd=workspace,
        check=True,
    )
    (workspace / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://token@example.invalid/private.git\n',
        encoding="utf-8",
    )
    assert (workspace / ".git").is_dir()

    script = """
import os
print('ENTRIES', sorted(os.listdir('/workspace/.git')))
for path in ('/workspace/.git/config', '/workspace/.git/HEAD'):
    try:
        with open(path) as handle:
            print('READ', path, handle.read().strip().replace('\\n', ' '))
    except OSError as error:
        print('BLOCKED', path, type(error).__name__)
print('WORKSPACE', sorted(os.listdir('/workspace')))
"""
    result = await run_python(executor, workspace, script)

    assert result.status is ExecutionState.SUCCEEDED, result.stderr
    assert "ENTRIES []" in result.stdout, result.stdout
    assert "BLOCKED /workspace/.git/config FileNotFoundError" in result.stdout, result.stdout
    assert "BLOCKED /workspace/.git/HEAD FileNotFoundError" in result.stdout, result.stdout
    assert "token@example.invalid" not in result.stdout
    # The workspace itself stays fully available; only repository control metadata is gone.
    assert "'secret_tracked.txt'" in result.stdout, result.stdout


# This must stay last in the module: it is the cleanup assertion for the whole suite.
@requires_podman
def test_no_leftover_ah_containers(preexisting_ah_containers: set[str]) -> None:
    """Every sandbox container this module started must be gone.

    The assertion is deliberately scoped to containers this module created. Podman's
    container list is per-user and global, so a snapshot taken at module start cannot
    distinguish "we leaked" from "another process on this machine started a sandbox
    while we were running". Asserting on the global difference made this test fail
    whenever a sibling test session or a live harness ran concurrently, which is a
    false alarm about the exact property it is meant to protect.

    Attribution is sound because every execution in this module records its container
    through the executor's own naming function, so an untracked leak is not possible
    without changing that naming path.
    """
    created = set(CREATED_CONTAINERS)
    leftovers = sorted((ah_containers() - preexisting_ah_containers) & created)
    assert leftovers == [], f"sandbox containers survived the suite: {leftovers}"
    still_here = [name for name in CREATED_CONTAINERS if container_exists(name)]
    assert still_here == [], f"containers created by this module survived: {still_here}"


# --- image pinning ---------------------------------------------------------------
# The sandbox boundary is only as trustworthy as the image behind it. A tag can be
# repointed at different bytes without the reference changing, so execution against
# one is refused unless a deployment explicitly accepts the weakened posture.


def _pinning_envelope(tmp_path: Path) -> object:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return build_envelope(workspace, ["/bin/true"])


def test_execution_is_refused_against_a_mutable_image_tag(tmp_path: Path) -> None:
    executor = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker:dev",
        allowed_mount_roots=[tmp_path],
    )
    assert executor.image_pinned_by_digest is False
    with pytest.raises(EnvelopeRejected) as excinfo:
        executor.plan_container(_pinning_envelope(tmp_path))
    assert excinfo.value.code == "image_not_pinned_by_digest"


def test_a_digest_pinned_image_is_accepted(tmp_path: Path) -> None:
    executor = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker@sha256:" + "0" * 64,
        allowed_mount_roots=[tmp_path],
    )
    assert executor.image_pinned_by_digest is True
    plan = executor.plan_container(_pinning_envelope(tmp_path))
    assert plan.image == executor.image


def test_the_waiver_is_explicit_and_reported_in_health(tmp_path: Path) -> None:
    executor = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker:dev",
        allowed_mount_roots=[tmp_path],
        allow_unpinned_image=True,
    )
    executor.plan_container(_pinning_envelope(tmp_path))
    health = asyncio.run(executor.health())
    assert health["unpinned_image_execution_allowed"] is True
    assert "unpinned_image_execution_explicitly_allowed" in health["production_safe_blockers"]
    assert health["production_safe"] is False


def test_the_waiver_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PUNTY_ALLOW_UNPINNED_SANDBOX_IMAGE", raising=False)
    assert PodmanExecutor(enabled=False).allow_unpinned_image is False
    monkeypatch.setenv("PUNTY_ALLOW_UNPINNED_SANDBOX_IMAGE", "1")
    assert PodmanExecutor(enabled=False).allow_unpinned_image is True


# --- mount source identity (M3) ---------------------------------------------------
# Resolution is a check and the bind mount is a later use. Between them a component
# can be swapped for a symlink pointing outside the harness roots, which the mount
# and the `:Z` relabel would follow. Identity is re-established from an O_NOFOLLOW
# descriptor immediately before the plan is built.


def test_a_source_swapped_after_validation_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "harness-workspaces"
    root.mkdir()
    outside = tmp_path / "not-ours"
    outside.mkdir()
    (outside / "secret").write_text("operator data\n", encoding="utf-8")

    executor = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker@sha256:" + "0" * 64,
        allowed_mount_roots=[root],
    )

    workspace = root / "ws"
    workspace.mkdir()
    # The swap an attacker with write access to the root would perform between the
    # containment check and the mount.
    workspace.rmdir()
    workspace.symlink_to(outside, target_is_directory=True)

    with pytest.raises(EnvelopeRejected) as excinfo:
        executor._verified_mount_source(workspace)
    assert excinfo.value.code in {"mount_source_invalid", "mount_source_denied"}


def test_an_unswapped_source_verifies_to_its_real_path(tmp_path: Path) -> None:
    root = tmp_path / "harness-workspaces"
    root.mkdir()
    workspace = root / "ws"
    workspace.mkdir()

    executor = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker@sha256:" + "0" * 64,
        allowed_mount_roots=[root],
    )

    verified = executor._verified_mount_source(workspace)
    assert verified == workspace.resolve()
    # And the verified path is what a plan would mount.
    envelope = build_envelope(workspace, ["/bin/true"])
    plan = executor.plan_container(envelope)
    assert str(verified) in plan.command[plan.command.index("--volume") + 1]


def test_the_identity_check_guards_the_planning_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The binding test for the TOCTOU fix: it exercises plan_container, not the helper.

    The two tests above verify _verified_mount_source in isolation; removing the
    *call site* in plan_container left them green (measured by mutation), which is
    exactly the gap an attacker needs. This test simulates the race itself: the
    containment check reports the pre-swap state, the swap happens, and the plan
    must refuse rather than mount what the path has since become.
    """

    root = tmp_path / "harness-workspaces"
    root.mkdir()
    outside = tmp_path / "not-ours"
    outside.mkdir()

    executor = PodmanExecutor(
        enabled=True,
        image="localhost/punty-worker@sha256:" + "0" * 64,
        allowed_mount_roots=[root],
    )
    workspace = root / "ws"
    workspace.mkdir()
    envelope = build_envelope(workspace, ["/bin/true"])

    original = executor._check_mount_source

    def check_then_swap(raw_source: str):
        # Validation sees the real directory and passes, exactly as it does today.
        resolved, error = original(raw_source)
        # The window: between that check and the mount, the component is replaced.
        if resolved is not None and resolved.is_dir() and not resolved.is_symlink():
            resolved.rmdir()
            resolved.symlink_to(outside, target_is_directory=True)
        return resolved, error

    monkeypatch.setattr(executor, "_check_mount_source", check_then_swap)

    with pytest.raises(EnvelopeRejected) as excinfo:
        executor.plan_container(envelope)
    assert excinfo.value.code in {"mount_source_denied", "mount_source_invalid"}
