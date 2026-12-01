from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import perf_counter
from typing import Any

from punty.config import env_flag
from punty.execution.backends.base import OneShotProcessBackend, ProcessLifecycle
from punty.execution.models import (
    ExecutionEnvelope,
    ExecutionResult,
    ExecutionState,
    FileChange,
)
from punty.time import iso_now

# Mount targets that would shadow the container's own system tree. A workspace mount is
# a bind mount from the host; letting an envelope aim it at /etc or /usr would let a tool
# call replace the sandbox's own binaries and configuration.
FORBIDDEN_MOUNT_TARGETS: tuple[str, ...] = (
    "/",
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/home",
    "/lib",
    "/lib64",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/srv",
    "/sys",
    "/tmp",
    "/usr",
    "/var",
)

# Attestation that the adversarial suite was run and recorded *for the deployment this
# source is shipped into*, not merely that it passes somewhere. It is a source-level
# constant so that flipping it is a reviewable diff rather than an environment variable.
#
# Status on the l4-sandbox development host (Fedora 44, kernel 7.1.6, SELinux enforcing,
# rootless podman 5.8.4): the suite is green -
#   PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_podman_sandbox.py  -> 43 passed
# Target-host attestation recorded 2026-08-09 in docs/implementation/IMPLEMENTATION_LOG.md.
# Health additionally requires the configured image to use an immutable digest.
PROFILE_VALIDATED = True
PROFILE_EVIDENCE = "tests/test_podman_sandbox.py"


@dataclass(frozen=True, slots=True)
class _WorkspaceScan:
    files: dict[str, tuple[str | None, int]]
    entries_scanned: int
    truncated: bool


class _OutputLimitExceeded(RuntimeError):
    pass


class EnvelopeRejected(Exception):
    """An envelope failed a containment guard before any container was created.

    Carries the machine-readable ``code``/``detail`` pair that
    :meth:`PodmanExecutor._error` records, so a caller that is not producing an
    ``ExecutionResult`` (the interactive PTY session manager) reports exactly the same
    refusal as the one-shot path instead of inventing a second vocabulary.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ContainerPlan:
    """A fully validated rootless-Podman invocation.

    Produced by :meth:`PodmanExecutor.plan_container` and by nothing else. Every
    containment control asserted in ``tests/test_podman_sandbox.py`` is baked into
    ``command`` here, so an alternative front end (one-shot capture or an interactive
    PTY) cannot accidentally assemble a weaker argv: it either uses this plan or it
    does not run a container at all.
    """

    command: list[str]
    name: str
    source: Path
    target: str
    access: str
    image: str


class PodmanExecutor(OneShotProcessBackend):
    """Rootless Podman execution backend.

    Enforced posture (each item is asserted by ``tests/test_podman_sandbox.py`` against a
    real container, not by inspection of this argv):

    * non-root in-container UID/GID, ``--user``;
    * read-only root filesystem, writable ``/workspace`` bind mount only;
    * ``/tmp`` and ``/run`` as ``nosuid,nodev,noexec`` tmpfs;
    * every Linux capability dropped, ``no-new-privileges`` set, seccomp filter active;
    * ``--network=none`` and refusal of any network profile other than ``deny``;
    * cgroup v2 CPU / memory / swap / PID limits, plus a workspace-growth watchdog that
      supplies the disk ceiling rootless Podman cannot express as a quota;
    * SELinux ``:Z`` relabel of the workspace, restricted to harness-owned roots;
    * wall-clock timeout with a Podman-side backstop, and teardown that verifies removal.

    Domain/IP egress policy is *not* implemented. It requires an audited proxy or a
    network plugin and must not be approximated with unrestricted slirp networking, so
    any non-``deny`` profile is refused rather than silently downgraded.

    User-namespace mapping: rootless Podman maps the harness UID to container UID 0 by
    default, which makes a harness-owned workspace directory unwritable by the in-container
    non-root user. ``--userns=keep-id:uid=<u>,gid=<g>`` maps the harness UID onto the
    in-container agent UID instead, so the mount is read/write for the agent and the
    resulting files stay readable by the control plane for artifact capture. The trade-off
    is that the container process is the harness UID on the host rather than a subuid;
    containment against host files then rests on the mount namespace, the dropped
    capabilities, seccomp and the SELinux MCS category pair, which is why those are tested
    individually. Set ``userns=""`` to fall back to plain subuid mapping (stronger host-UID
    separation, workspace effectively read-only for the agent).
    """

    name = "podman"

    def __init__(
        self,
        enabled: bool = False,
        image: str = "localhost/punty-worker:dev",
        user: str = "10001:10001",
        allowed_mount_roots: Sequence[str | Path] | None = None,
        userns: str | None = None,
        seccomp_profile: str | Path | None = None,
        capture_workspace: bool = True,
        max_captured_files: int = 4096,
        max_scanned_entries: int = 32_768,
        max_hashed_bytes: int = 64 * 1024 * 1024,
        max_stream_output_bytes: int = 2_000_000,
        allow_unpinned_image: bool | None = None,
    ) -> None:
        self.enabled = enabled
        self.image = image
        # The sandbox's integrity reduces to the integrity of this reference. A tag is
        # mutable, so an unpinned image means "run whatever currently answers to that
        # name" — which is not a trust boundary. Refusing is the default; a deployment
        # that genuinely needs a tag (local iteration) must say so explicitly, and
        # health() still reports the weakened posture either way.
        self.allow_unpinned_image = (
            env_flag("PUNTY_ALLOW_UNPINNED_SANDBOX_IMAGE", False)
            if allow_unpinned_image is None
            else allow_unpinned_image
        )
        self.user = user
        self.binary = shutil.which("podman")
        # None keeps Podman's default seccomp profile, which is active (verified as
        # Seccomp: 2 in tests). Supplying a path lets a deployment additionally block
        # syscalls such as unshare(CLONE_NEWUSER); see health() for the residual risk.
        self.seccomp_profile = str(seccomp_profile) if seccomp_profile else None
        self.capture_workspace = capture_workspace
        self.max_captured_files = max_captured_files
        self.max_scanned_entries = max(max_scanned_entries, max_captured_files)
        self.max_hashed_bytes = max_hashed_bytes
        self.max_stream_output_bytes = max(1, max_stream_output_bytes)
        if enabled:
            self.allowed_mount_roots = tuple(self._normalize_roots(allowed_mount_roots))
        else:
            # Container deployments deliberately disable this backend because the API
            # image has neither Podman nor a host socket. Their managed volumes are
            # commonly mounted at top-level paths such as /workspaces. Do not make an
            # unavailable backend prevent the API from starting, and do not retain
            # those broad paths: changing ``enabled`` later still leaves an empty,
            # fail-closed mount allowlist.
            try:
                self.allowed_mount_roots = tuple(self._normalize_roots(allowed_mount_roots))
            except ValueError:
                self.allowed_mount_roots = ()
        self.userns = self._default_userns() if userns is None else userns
        self._image_id: str | None = None

    # ------------------------------------------------------------------ setup helpers

    def _default_userns(self) -> str:
        uid, _, gid = self.user.partition(":")
        if not uid.isdigit() or not gid.isdigit():
            return ""
        return f"keep-id:uid={uid},gid={gid}"

    @staticmethod
    def _normalize_roots(roots: Sequence[str | Path] | None) -> Iterable[Path]:
        if roots is None:
            from punty.config import get_settings

            settings = get_settings()
            roots = [
                settings.workspace_root,
                settings.artifact_root,
                settings.git_worktree_root,
            ]
        seen: list[Path] = []
        for entry in roots:
            resolved = Path(entry).expanduser().resolve()
            if resolved == Path("/") or len(resolved.parts) <= 2:
                # Refuse "/" and top-level directories: a ":Z" relabel under such a root
                # would be indistinguishable from relabelling the host.
                raise ValueError(f"refusing an over-broad workspace mount root: {resolved}")
            if resolved not in seen:
                seen.append(resolved)
        return seen

    def _check_mount_source(self, raw_source: str) -> tuple[Path | None, str]:
        """Resolve and contain the bind-mount source.

        ``:Z`` recursively relabels the source to the container's SELinux MCS category.
        Applied to an operator directory that would rewrite the labels of files the
        harness does not own, so the source must resolve inside a harness-owned root
        *before* the directory is created or relabelled.
        """
        if not raw_source:
            return None, "workspace_mount.source is empty."
        candidate = Path(raw_source).expanduser()
        if not candidate.is_absolute():
            return None, "workspace_mount.source must be an absolute path."
        # resolve() collapses symlinks, so a symlinked source cannot smuggle the relabel
        # outside the allowed roots.
        resolved = candidate.resolve()
        for root in self.allowed_mount_roots:
            if resolved == root or root in resolved.parents:
                return resolved, ""
        allowed = ", ".join(str(root) for root in self.allowed_mount_roots)
        return None, (
            f"workspace_mount.source {resolved} resolves outside the harness-owned "
            f"roots [{allowed}]; refusing to bind-mount or SELinux-relabel it."
        )

    def _verified_mount_source(self, source: Path) -> Path:
        """Re-establish the mount source's identity immediately before use.

        ``_check_mount_source`` resolves and contains the path, but resolution is a
        *check* and the bind mount is a later *use*: podman is handed a path string,
        so a component swapped in between — a directory replaced by a symlink
        pointing outside the harness roots — would be followed by the mount and by
        the ``:Z`` relabel that rewrites SELinux labels on whatever it finds.

        Opening the directory with ``O_NOFOLLOW`` pins one inode, and
        ``/proc/self/fd/<n>`` reports where that inode actually lives regardless of
        what the original path now resolves to. The mount is then built from *that*
        path, so what was validated is what is mounted. A swap is no longer silently
        followed; it is a refusal.
        """

        try:
            descriptor = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            raise EnvelopeRejected(
                "mount_source_invalid",
                f"{source} could not be opened as a directory: {error}",
            ) from error
        try:
            info = os.fstat(descriptor)
            actual = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        except OSError as error:  # pragma: no cover - procfs is always present on Linux
            raise EnvelopeRejected(
                "mount_source_invalid",
                f"{source} identity could not be confirmed: {error}",
            ) from error
        finally:
            os.close(descriptor)

        if not stat.S_ISDIR(info.st_mode):
            raise EnvelopeRejected("mount_source_invalid", f"{source} is not a directory.")
        contained = any(
            actual == root or root in actual.parents for root in self.allowed_mount_roots
        )
        if not contained:
            allowed = ", ".join(str(root) for root in self.allowed_mount_roots)
            raise EnvelopeRejected(
                "mount_source_denied",
                f"workspace_mount.source now resolves to {actual}, outside the "
                f"harness-owned roots [{allowed}]; the path changed between "
                "validation and use.",
            )
        return actual

    @staticmethod
    def _git_metadata_mask(source: Path, target: str) -> list[str]:
        """Hide repository-control metadata behind a mask of the *same node type*.

        A linked worktree carries a ``.git`` pointer *file*; a primary repository (the
        root a project Hook is pinned against) carries a ``.git`` *directory*. Binding
        ``/dev/null`` over a directory makes the OCI runtime refuse the whole container
        with ``Not a directory`` and podman exit code 126, so every workspace-root
        sandbox — including the Hook runner — failed before its process started. Git
        mutations remain native authority operations either way: the sandbox never needs
        repository-control metadata.

        ``notmpcopyup`` is what makes the directory mask a mask. Podman defaults every
        ``--tmpfs`` to ``tmpcopyup``, which copies the *underlying* directory into the new
        filesystem: ``.git`` was faithfully reproduced inside the container, so
        ``.git/config``, the ref store, and the object store all stayed readable and the
        mask did nothing. Mount order is not the lever — podman sorts mounts by
        destination, so the bind at ``{target}`` is always applied before the mask under
        it — but the mask is emitted after the bind here so the source reads in the order
        the kernel applies it.
        """

        if (source / ".git").is_dir():
            return [
                "--tmpfs",
                f"{target}/.git:ro,nosuid,nodev,noexec,size=1m,notmpcopyup",
            ]
        return [
            "--mount",
            f"type=bind,source=/dev/null,destination={target}/.git,ro",
        ]

    @staticmethod
    def _check_mount_target(raw_target: str) -> tuple[str, str]:
        target = raw_target or "/workspace"
        if not target.startswith("/"):
            return "", "workspace_mount.target must be an absolute path."
        normalized = str(PurePosixPath(target))
        if ".." in PurePosixPath(normalized).parts:
            return "", "workspace_mount.target must not contain '..'."
        for forbidden in FORBIDDEN_MOUNT_TARGETS:
            if forbidden == "/":
                if normalized == "/":
                    return "", "workspace_mount.target / would shadow the sandbox system tree."
                continue
            if normalized == forbidden or normalized.startswith(forbidden + "/"):
                return (
                    "",
                    f"workspace_mount.target {normalized} would shadow the sandbox system tree.",
                )
        return normalized, ""

    # ----------------------------------------------------------------- container plan

    @staticmethod
    def container_name(execution_id: str) -> str:
        return f"ah-{execution_id.replace('_', '-')[:48]}"

    def plan_container(
        self,
        envelope: ExecutionEnvelope,
        *,
        tty: bool = False,
    ) -> ContainerPlan:
        """Validate an envelope and return the exact rootless-Podman argv for it.

        Raises :class:`EnvelopeRejected` for every refusal. Order matters and is part of
        the contract: envelope validation (network profile, argv, mount source, mount
        target) runs *before* any host check, so rejecting an unauthorized or malformed
        envelope is a policy outcome that does not depend on whether podman happens to
        be installed.

        ``tty=True`` adds only ``-i -t`` and a ``TERM`` value. It relaxes nothing: the
        same user, read-only rootfs, dropped capabilities, no-new-privileges, seccomp,
        ``--network=none``, cgroup limits, timeout backstop, SELinux relabel and ``.git``
        mask apply to an interactive session exactly as they do to a one-shot run.
        """

        if not self.enabled:
            raise EnvelopeRejected(
                "backend_disabled",
                "Podman executor is disabled pending local validation.",
            )
        if envelope.network_profile != "deny":
            raise EnvelopeRejected(
                "network_profile_unsupported",
                "This backend only enforces the deny network profile. Configure an audited egress proxy before enabling networked jobs.",
            )
        if not self.image_pinned_by_digest and not self.allow_unpinned_image:
            raise EnvelopeRejected(
                "image_not_pinned_by_digest",
                f"Refusing to execute against the mutable image reference {self.image!r}. "
                "The sandbox boundary is only as trustworthy as the image behind it; "
                "pin it by digest (name@sha256:...) or set "
                "PUNTY_ALLOW_UNPINNED_SANDBOX_IMAGE=1 to accept the weakened posture.",
            )
        argv = envelope.arguments.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(part, str) for part in argv)
        ):
            raise EnvelopeRejected(
                "invalid_arguments",
                "argv must be a non-empty string array.",
            )
        source, source_error = self._check_mount_source(envelope.workspace_mount.source)
        if source is None:
            raise EnvelopeRejected("mount_source_denied", source_error)
        target, target_error = self._check_mount_target(envelope.workspace_mount.target)
        if not target:
            raise EnvelopeRejected("mount_target_denied", target_error)
        if self.binary is None:
            raise EnvelopeRejected("podman_missing", "podman was not found on PATH.")
        source.mkdir(parents=True, exist_ok=True)
        # Identity is re-established here, after creation and immediately before the
        # plan is built, so the path that is mounted is the one that was validated.
        source = self._verified_mount_source(source)
        access = "ro" if envelope.workspace_mount.access == "read_only" else "rw"

        limits = envelope.resources
        name = self.container_name(envelope.execution_id)
        volume = f"{source}:{target}:Z,{access}"
        command = [
            self.binary,
            "run",
            "--rm",
            "--name",
            name,
            "--pull=never",
            "--read-only",
            "--user",
            self.user,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--network=none",
            "--pids-limit",
            str(limits.pids),
            "--memory",
            f"{limits.memory_mb}m",
            "--memory-swap",
            f"{limits.memory_mb}m",
            "--cpus",
            str(limits.cpu),
            # Podman-side backstop: if this process dies the container still stops.
            "--timeout",
            str(limits.timeout_seconds + 5),
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=256m",
            "--tmpfs",
            "/run:rw,nosuid,nodev,noexec,size=32m",
            "--volume",
            volume,
            # After the workspace bind: the mask covers a path *inside* it.
            *self._git_metadata_mask(source, target),
            "--workdir",
            target,
            "--env",
            f"PUNTY_EXECUTION_ID={envelope.execution_id}",
        ]
        if tty:
            command[2:2] = ["-i", "-t"]
            command.extend(["--env", "TERM=xterm-256color"])
        if self.userns:
            command.extend(["--userns", self.userns])
        if self.seccomp_profile:
            command.extend(["--security-opt", f"seccomp={self.seccomp_profile}"])
        command.extend([self.image, *argv])
        return ContainerPlan(
            command=command,
            name=name,
            source=source,
            target=target,
            access=access,
            image=self.image,
        )

    # ------------------------------------------------------------------------ execute

    async def execute_one_shot(
        self,
        envelope: ExecutionEnvelope,
        lifecycle: ProcessLifecycle,
    ) -> ExecutionResult:
        started_at = iso_now()
        started = perf_counter()
        try:
            plan = self.plan_container(envelope)
        except EnvelopeRejected as rejected:
            return self._error(envelope, started_at, started, rejected.code, rejected.detail)
        source = plan.source
        target = plan.target
        access = plan.access
        name = plan.name
        command = plan.command
        limits = envelope.resources
        timeout = limits.timeout_seconds

        image_id = await self._resolve_image_id()
        before = await self._scan(source)
        usage: dict[str, Any] = {
            "backend": self.name,
            "container": name,
            "image": self.image,
            "image_id": image_id,
            "network": "none",
            "userns": self.userns or "subuid",
            "mount": {"source": str(source), "target": target, "access": access, "selinux": "Z"},
            "limits": {
                "cpu": limits.cpu,
                "memory_mb": limits.memory_mb,
                "pids": limits.pids,
                "timeout_seconds": timeout,
                "disk_mb": limits.disk_mb,
            },
        }

        # The rootfs is read-only and both tmpfs mounts are size-capped, so the only
        # unbounded write target is the workspace bind mount, which sits on a host
        # filesystem with no per-container quota under rootless Podman. A watchdog gives
        # an enforced (rather than merely declared) disk ceiling: growth relative to the
        # pre-run baseline, checked once per second, torn down on breach.
        baseline_bytes, baseline_entries, baseline_entries_exceeded = await asyncio.to_thread(
            self._directory_usage, source
        )
        usage["workspace_baseline_bytes"] = baseline_bytes
        usage["workspace_baseline_entries"] = baseline_entries
        if baseline_entries_exceeded:
            return self._error(
                envelope,
                started_at,
                started,
                "workspace_entry_limit_exceeded",
                f"Workspace already exceeds the {self.max_scanned_entries} entry safety limit.",
                usage=usage,
            )
        overflow: dict[str, int] = {}

        process: asyncio.subprocess.Process | None = None
        watchdog: asyncio.Task[None] | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": os.environ.get("HOME", "/tmp"),
                    "LANG": "C.UTF-8",
                },
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await lifecycle.after_spawn()
            if access == "rw" and limits.disk_mb > 0:
                watchdog = asyncio.create_task(
                    self._watch_disk(
                        source, baseline_bytes, limits.disk_mb, name, process, overflow
                    )
                )
            stdout, stderr = await asyncio.wait_for(
                self._communicate_bounded(process, name),
                timeout=timeout,
            )
            await lifecycle.on_exit(return_code=process.returncode)
            await self._stop_watchdog(watchdog)
            # Collect before teardown: the container is gone (--rm) but the workspace has
            # not been reclaimed yet, and the result envelope must carry changed files.
            changes = await self._diff(source, before, usage)
            if overflow:
                usage["teardown"] = await self._teardown(None, name)
                if "entries" in overflow:
                    usage["workspace_entries"] = overflow["entries"]
                    return self._error(
                        envelope,
                        started_at,
                        started,
                        "workspace_entry_limit_exceeded",
                        f"Workspace exceeded the {self.max_scanned_entries} entry safety limit; "
                        "the container was torn down.",
                        usage=usage,
                        file_changes=changes,
                    )
                usage["workspace_bytes"] = overflow["bytes"]
                return self._error(
                    envelope,
                    started_at,
                    started,
                    "disk_limit_exceeded",
                    f"Workspace grew by {overflow['bytes'] - baseline_bytes} bytes, exceeding the "
                    f"{limits.disk_mb} MiB budget; the container was torn down.",
                    usage=usage,
                    file_changes=changes,
                )
            status = ExecutionState.SUCCEEDED if process.returncode == 0 else ExecutionState.FAILED
            stdout_text = stdout.decode("utf-8", "replace")[-2_000_000:]
            structured_value: Any = None
            prefix = envelope.metadata.get("structured_stdout_prefix")
            if status is ExecutionState.SUCCEEDED and isinstance(prefix, str):
                for line in reversed(stdout_text.splitlines()):
                    if line.startswith(prefix):
                        try:
                            structured_value = json.loads(line.removeprefix(prefix))
                        except json.JSONDecodeError:
                            structured_value = None
                        break
            return ExecutionResult(
                execution_id=envelope.execution_id,
                tool_call_id=envelope.tool_call_id,
                status=status,
                exit_code=process.returncode,
                stdout=stdout_text,
                stderr=stderr.decode("utf-8", "replace")[-2_000_000:],
                trust="untrusted",
                structured_value=structured_value,
                file_changes=changes,
                started_at=started_at,
                completed_at=iso_now(),
                duration_ms=int((perf_counter() - started) * 1000),
                resource_usage=usage,
            )
        except TimeoutError:
            await self._stop_watchdog(watchdog)
            removed = await self._teardown(process, name)
            if process is not None and process.returncode is not None:
                await lifecycle.on_exit(return_code=process.returncode)
            changes = await self._diff(source, before, usage)
            usage["teardown"] = removed
            return self._error(
                envelope,
                started_at,
                started,
                "timeout",
                f"Execution exceeded {timeout} seconds.",
                ExecutionState.TIMED_OUT,
                usage=usage,
                file_changes=changes,
            )
        except _OutputLimitExceeded:
            await self._stop_watchdog(watchdog)
            removed = await self._teardown(process, name)
            if process is not None and process.returncode is not None:
                await lifecycle.on_exit(return_code=process.returncode)
            changes = await self._diff(source, before, usage)
            usage["teardown"] = removed
            usage["max_stream_output_bytes"] = self.max_stream_output_bytes
            return self._error(
                envelope,
                started_at,
                started,
                "output_limit_exceeded",
                "Execution exceeded the bounded stdout/stderr capture limit.",
                usage=usage,
                file_changes=changes,
            )
        except asyncio.CancelledError:
            if watchdog is not None:
                watchdog.cancel()
            # Teardown kills the container before its client (see _kill_execution); doing
            # the client first here would recreate exactly the orphan this ordering fixes.
            # shield so the container is still removed even though this task is dying; if
            # the shield itself is cancelled the removal keeps running in the background.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(self._teardown(process, name))
            if process is not None and process.returncode is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(lifecycle.on_exit(return_code=process.returncode))
            raise
        except Exception as exc:
            await self._stop_watchdog(watchdog)
            await self._teardown(process, name)
            if process is not None and process.returncode is not None:
                await lifecycle.on_exit(return_code=process.returncode)
            return self._error(
                envelope, started_at, started, type(exc).__name__, str(exc), usage=usage
            )

    # ------------------------------------------------------------------ disk watchdog

    async def _communicate_bounded(
        self,
        process: asyncio.subprocess.Process,
        name: str,
    ) -> tuple[bytes, bytes]:
        """Drain both pipes concurrently and terminate on the first byte overflow."""

        async def read_stream(stream: asyncio.StreamReader | None) -> bytes:
            if stream is None:
                return b""
            captured = bytearray()
            while True:
                chunk = await stream.read(64 * 1024)
                if not chunk:
                    return bytes(captured)
                if len(captured) + len(chunk) > self.max_stream_output_bytes:
                    await self._kill_execution(process, name)
                    raise _OutputLimitExceeded("sandbox output limit exceeded")
                captured.extend(chunk)

        tasks = [
            asyncio.create_task(read_stream(process.stdout)),
            asyncio.create_task(read_stream(process.stderr)),
            asyncio.create_task(process.wait()),
        ]
        try:
            stdout, stderr, _ = await asyncio.gather(*tasks)
            assert isinstance(stdout, bytes)
            assert isinstance(stderr, bytes)
            return stdout, stderr
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _stop_watchdog(watchdog: asyncio.Task[None] | None) -> None:
        if watchdog is None or watchdog.done():
            return
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog

    def _directory_usage(self, root: Path) -> tuple[int, int, bool]:
        total = 0
        entry_count = 0
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                iterator = os.scandir(current)
            except OSError:
                continue
            with iterator:
                for entry in iterator:
                    entry_count += 1
                    if entry_count > self.max_scanned_entries:
                        return total, entry_count, True
                    try:
                        metadata = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(metadata.st_mode):
                        continue
                    if stat.S_ISDIR(metadata.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(metadata.st_mode):
                        total += metadata.st_size
        return total, entry_count, False

    async def _watch_disk(
        self,
        source: Path,
        baseline: int,
        disk_mb: int,
        name: str,
        process: asyncio.subprocess.Process,
        overflow: dict[str, int],
    ) -> None:
        ceiling = baseline + disk_mb * 1024 * 1024
        interval = 0.1
        previous = baseline
        while True:
            await asyncio.sleep(interval)
            started = perf_counter()
            size, entries, entries_exceeded = await asyncio.to_thread(self._directory_usage, source)
            if entries_exceeded:
                overflow["entries"] = entries
                await self._kill_execution(process, name)
                await self._run_quiet(self.binary or "podman", "rm", "-f", "-t", "0", name)
                return
            if size > ceiling:
                overflow["bytes"] = size
                await self._kill_execution(process, name)
                await self._run_quiet(self.binary or "podman", "rm", "-f", "-t", "0", name)
                return
            # Sample more often as the workspace approaches the ceiling, so the overshoot
            # is bounded by the headroom rather than by a fixed one-second window.
            elapsed = max(perf_counter() - started + interval, 1e-3)
            rate = max((size - previous) / elapsed, 1024 * 1024.0)
            previous = size
            interval = min(max((ceiling - size) / rate, 0.05), 1.0)

    # ----------------------------------------------------------------------- teardown

    @staticmethod
    def _kill_client(process: asyncio.subprocess.Process | None) -> None:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()

    async def _kill_container(self, name: str) -> None:
        """SIGKILL the container itself, by name.

        ``podman run`` is only a *client*: rootless, the payload and its conmon
        supervisor are reparented and outlive it. Killing the client alone left the
        payload writing into a pipe that no longer had a reader, and the container sat in
        ``Stopping`` — measured at 8.5 minutes on the deployment host, and reproducible
        here in the ``output_limit_exceeded`` path — while ``rm -f`` retried against a
        container the runtime was still trying to stop. Signalling the container first
        makes every later ``rm`` operate on a dead container.
        """

        if self.binary is None:
            return
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(
                self._run_quiet(self.binary, "kill", "--signal", "KILL", name),
                timeout=15,
            )

    async def _kill_execution(self, process: asyncio.subprocess.Process | None, name: str) -> None:
        """Terminate one execution: the container first, then its local client."""

        await self._kill_container(name)
        self._kill_client(process)

    async def _teardown(self, process: asyncio.subprocess.Process | None, name: str) -> bool:
        """Kill the container and its client, force-remove it, and confirm it is gone.

        Removal is retried because a container can still be appearing when a cancellation
        or timeout arrives; a single ``rm -f`` would then race and leave an orphan.
        """
        await self._kill_execution(process, name)
        if process is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(process.wait(), timeout=5)
        if self.binary is None:
            return False
        for attempt in range(10):
            await self._run_quiet(self.binary, "rm", "-f", "-t", "0", name)
            if not await self._container_exists(name):
                return True
            await asyncio.sleep(0.2 * (attempt + 1))
        return not await self._container_exists(name)

    async def teardown_container(
        self,
        process: asyncio.subprocess.Process | None,
        name: str,
    ) -> bool:
        """Public teardown for a container this backend planned.

        The interactive PTY manager owns its own client process but must not reimplement
        removal: the kill-container-before-client ordering documented on
        :meth:`_kill_container` is the fix for the orphaned-container bug and has to hold
        for every front end.
        """

        return await self._teardown(process, name)

    async def container_exists(self, name: str) -> bool:
        return await self._container_exists(name)

    async def _container_exists(self, name: str) -> bool:
        if self.binary is None:
            return False
        return await self._run_quiet(self.binary, "container", "exists", name) == 0

    @staticmethod
    async def _run_quiet(*argv: str) -> int:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return await proc.wait()

    async def resolve_image_id(self) -> str | None:
        """Public form of :meth:`_resolve_image_id` for non-one-shot front ends."""

        return await self._resolve_image_id()

    def directory_usage(self, root: Path) -> tuple[int, int, bool]:
        """Public form of :meth:`_directory_usage` for the interactive disk watchdog."""

        return self._directory_usage(root)

    async def _resolve_image_id(self) -> str | None:
        """Record the resolved image ID so a result is traceable to actual image bytes.

        The image reference is still a tag, not a digest; pinning by digest is a
        deployment concern recorded in health().
        """
        if self._image_id is not None or self.binary is None:
            return self._image_id
        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary,
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                self.image,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        except Exception:
            return None
        if proc.returncode == 0:
            self._image_id = out.decode().strip() or None
        return self._image_id

    # --------------------------------------------------------------- workspace capture

    async def _scan(self, root: Path) -> _WorkspaceScan:
        if not self.capture_workspace:
            return _WorkspaceScan(files={}, entries_scanned=0, truncated=False)
        return await asyncio.to_thread(self._scan_sync, root)

    def _scan_sync(self, root: Path) -> _WorkspaceScan:
        found: dict[str, tuple[str | None, int]] = {}
        pending = [root]
        entries_scanned = 0
        truncated = False
        while pending and len(found) < self.max_captured_files:
            directory = pending.pop()
            try:
                iterator = os.scandir(directory)
            except OSError:
                continue
            with iterator:
                for entry in iterator:
                    entries_scanned += 1
                    if entries_scanned > self.max_scanned_entries:
                        truncated = True
                        pending.clear()
                        break
                    try:
                        metadata = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(metadata.st_mode):
                        continue
                    path = Path(entry.path)
                    if stat.S_ISDIR(metadata.st_mode):
                        pending.append(path)
                        continue
                    if not stat.S_ISREG(metadata.st_mode):
                        continue
                    relative = str(path.relative_to(root))
                    if metadata.st_size > self.max_hashed_bytes:
                        found[relative] = (None, metadata.st_size)
                    else:
                        digest = hashlib.sha256()
                        flags = (
                            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
                        )
                        try:
                            descriptor = os.open(path, flags)
                            current = os.fstat(descriptor)
                            if not stat.S_ISREG(current.st_mode) or (
                                current.st_dev,
                                current.st_ino,
                            ) != (metadata.st_dev, metadata.st_ino):
                                os.close(descriptor)
                                continue
                            hashed_bytes = 0
                            hash_exceeded = False
                            with os.fdopen(descriptor, "rb") as handle:
                                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                                    hashed_bytes += len(chunk)
                                    if hashed_bytes > self.max_hashed_bytes:
                                        hash_exceeded = True
                                        break
                                    digest.update(chunk)
                        except OSError:
                            continue
                        found[relative] = (
                            None if hash_exceeded else digest.hexdigest(),
                            max(current.st_size, hashed_bytes),
                        )
                    if len(found) >= self.max_captured_files:
                        truncated = True
                        break
        return _WorkspaceScan(
            files=found,
            entries_scanned=entries_scanned,
            truncated=truncated,
        )

    async def _diff(
        self,
        root: Path,
        before: _WorkspaceScan,
        usage: dict[str, Any],
    ) -> list[FileChange]:
        if not self.capture_workspace:
            return []
        after = await self._scan(root)
        before_files = before.files
        after_files = after.files
        changes: list[FileChange] = []
        for path in sorted(set(before_files) | set(after_files)):
            old = before_files.get(path)
            new = after_files.get(path)
            if old == new:
                continue
            if old is None and new is not None:
                changes.append(
                    FileChange(path=path, change="created", sha256=new[0], size_bytes=new[1])
                )
            elif new is None and old is not None:
                changes.append(
                    FileChange(path=path, change="deleted", sha256=old[0], size_bytes=old[1])
                )
            elif new is not None:
                changes.append(
                    FileChange(path=path, change="modified", sha256=new[0], size_bytes=new[1])
                )
        usage["workspace_capture"] = {
            "files_before": len(before_files),
            "files_after": len(after_files),
            "entries_scanned_before": before.entries_scanned,
            "entries_scanned_after": after.entries_scanned,
            "changed": len(changes),
            "truncated": before.truncated or after.truncated,
        }
        return changes

    # -------------------------------------------------------------------------- result

    def _error(
        self,
        envelope: ExecutionEnvelope,
        started_at: str,
        started: float,
        code: str,
        detail: str,
        status: ExecutionState = ExecutionState.FAILED,
        usage: dict[str, Any] | None = None,
        file_changes: list[FileChange] | None = None,
    ) -> ExecutionResult:
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=status,
            started_at=started_at,
            completed_at=iso_now(),
            duration_ms=int((perf_counter() - started) * 1000),
            error={"code": code, "detail": detail},
            file_changes=file_changes or [],
            resource_usage=usage or {"backend": self.name, "image": self.image},
        )

    @property
    def image_pinned_by_digest(self) -> bool:
        """True when the image reference is immutable.

        A tag can be repointed at different bytes without the reference changing,
        so only a digest identifies *what will actually run*.
        """

        return "@sha256:" in self.image or self.image.startswith("sha256:")

    async def health(self) -> dict[str, Any]:
        configured = self.enabled and self.binary is not None
        pinned = self.image_pinned_by_digest
        # production_safe is the conjunction of a validated code path and a deployment
        # that satisfies the remaining requirements of specification 06 section 7. Each
        # unmet condition is named so the flag is actionable instead of a bare False.
        blockers: list[str] = []
        if not configured:
            blockers.append("backend_disabled_or_podman_missing")
        if not PROFILE_VALIDATED:
            blockers.append("adversarial_suite_not_attested_for_this_deployment")
        if not pinned:
            blockers.append("image_not_pinned_by_digest")
        if not pinned and self.allow_unpinned_image:
            # The refusal was explicitly waived. Name it, so "production_safe: false"
            # is attributable to a deployment decision rather than looking like drift.
            blockers.append("unpinned_image_execution_explicitly_allowed")
        return {
            "backend": self.name,
            "healthy": configured,
            "configured": configured,
            "binary": self.binary,
            "image": self.image,
            "image_pinned_by_digest": pinned,
            "unpinned_image_execution_allowed": self.allow_unpinned_image,
            "network_profiles": ["deny"],
            "userns": self.userns or "subuid",
            "seccomp_profile": self.seccomp_profile or "podman-default",
            "allowed_mount_roots": [str(root) for root in self.allowed_mount_roots],
            "production_safe": not blockers,
            "production_safe_blockers": blockers,
            "evidence": PROFILE_EVIDENCE,
            "note": (
                "Sandbox posture (non-root UID, read-only rootfs, all capabilities dropped, "
                "no-new-privileges, egress denied, PID/memory/CPU limits, timeout, cancellation "
                f"teardown, SELinux relabel containment, symlink escape) is asserted by {PROFILE_EVIDENCE} "
                "against real containers on this host. The configured image is immutable when "
                "image_pinned_by_digest is true. No audited egress proxy exists, so every non-deny "
                "network profile is refused; "
                "keep-id maps the harness UID into the container, so host-UID separation relies on the "
                "namespace, capability, seccomp and SELinux controls rather than a distinct subuid; "
                "Podman's default seccomp profile still permits unshare(CLONE_NEWUSER), so a tool can "
                "create a nested user namespace (proven unable to reach host state, but it widens kernel "
                "attack surface) - supply seccomp_profile= to block it; the disk ceiling is a "
                "headroom-adaptive polling watchdog on workspace growth (50 ms - 1 s), not a filesystem "
                "quota, so a burst overshoots resources.disk_mb by about one sampling interval of write "
                "throughput - measured at ~62 MiB against a 16 MiB budget on tmpfs - before teardown."
            ),
        }
