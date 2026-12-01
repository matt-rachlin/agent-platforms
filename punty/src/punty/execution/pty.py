"""Interactive managed shells: a PTY inside the hardened rootless Podman sandbox.

The design rule for this module is that an interactive session is *the same execution
boundary* as a one-shot tool call, not a second, weaker one. Every container is planned
by :meth:`PodmanExecutor.plan_container` from a real
:class:`~punty.execution.models.ExecutionEnvelope`, so the session inherits the
posture that ``tests/test_podman_sandbox.py`` proves against real containers: a non-root
in-container UID, a read-only root filesystem, every Linux capability dropped,
``no-new-privileges``, an active seccomp filter, ``--network=none``, cgroup
memory/PID/CPU limits, a Podman-side timeout backstop, SELinux ``:Z`` relabel containment
restricted to harness-owned roots, and a ``.git`` mask with ``notmpcopyup``. The only
difference an interactive session introduces is ``-i -t`` and a ``TERM`` value.

The host ``process.*`` tool family is deliberately not involved. That family executes on
the API host through the development executor, which is documented as *not* an isolation
boundary; building managed shells on it would put an operator shell on the control plane.

Content discipline: terminal traffic is whatever the operator typed, which routinely
includes credentials. Nothing in this module logs, journals, or persists PTY bytes.
Canonical events carry structural facts only — byte counts, frame counts, resize counts,
exit codes, reasons — mirroring how ``execution.completed`` already records
``stdout_sha256`` instead of the bytes. There is no regex over terminal traffic on any
path, hot or otherwise.

Teardown: the container is killed *by name* before its ``podman run`` client, which is
the ordering documented on :meth:`PodmanExecutor._kill_container`. Reversing it is what
previously left containers wedged in ``Stopping`` for minutes.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import pty
import signal
import struct
import termios
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Literal

from punty.domain import WorkspaceView
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.execution.backends.podman import (
    EnvelopeRejected,
    PodmanExecutor,
)
from punty.execution.models import (
    ExecutionEnvelope,
    ResourceLimits,
    WorkspaceMount,
    execution_envelope_projection,
)
from punty.ids import new_id
from punty.store.base import SqlStore
from punty.store.executor import offload
from punty.time import iso_now
from punty.workspace.authority import require_active_trusted_workspace

#: Wire protocol identifier. A client offers it as a WebSocket subprotocol and the
#: server echoes it back, so an incompatible client fails the handshake rather than
#: misinterpreting frames.
PTY_PROTOCOL = "harness.pty.v1"

#: Interactive commands an operator may select, by name. The operator never supplies an
#: argv: an arbitrary argv here would turn the session endpoint into a general
#: "run anything in the sandbox" API whose arguments bypass tool-manifest validation.
#: These are shells inside the worker image, resolved by absolute path.
SHELL_COMMANDS: dict[str, tuple[str, ...]] = {
    "bash": ("/bin/bash", "-i"),
    "sh": ("/bin/sh", "-i"),
}
DEFAULT_SHELL = "bash"

#: Terminal reasons. Each maps to exactly one canonical closing event kind below.
PtyExitReason = Literal[
    "exited",
    "operator_closed",
    "client_disconnect",
    "idle_timeout",
    "session_timeout",
    "output_limit_exceeded",
    "input_limit_exceeded",
    "input_stalled",
    "disk_limit_exceeded",
    "server_shutdown",
    "start_failed",
]

#: Reason -> closing event kind, using the CLOSED vocabulary at schema_version 3. No new
#: event kind is introduced by this feature; see the module docstring in
#: ``tests/test_pty_sessions.py`` for the mapping rationale.
_CLOSING_EVENT_KIND: dict[str, str] = {
    "operator_closed": "execution.cancelled",
    "client_disconnect": "execution.cancelled",
    "server_shutdown": "execution.cancelled",
    "idle_timeout": "execution.expired",
    "session_timeout": "execution.expired",
    "output_limit_exceeded": "execution.failed",
    "input_limit_exceeded": "execution.failed",
    "input_stalled": "execution.failed",
    "disk_limit_exceeded": "execution.failed",
    "start_failed": "execution.failed",
}


def _int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


@dataclass(frozen=True, slots=True)
class PtyLimits:
    """Every bound an interactive session is subject to.

    These are ceilings, not suggestions: each one is enforced by code in this module and
    asserted by ``tests/test_pty_sessions.py``. Defaults are deliberately conservative
    for a single-operator local deployment and are overridable only through the
    environment at process start, never per request.
    """

    max_sessions: int = 4
    max_sessions_per_workspace: int = 2
    idle_timeout_seconds: int = 900
    max_session_seconds: int = 3600
    max_output_bytes: int = 8 * 1024 * 1024
    max_output_bytes_per_second: int = 512 * 1024
    max_output_burst_bytes: int = 1024 * 1024
    max_input_bytes: int = 1024 * 1024
    max_input_frame_bytes: int = 4096
    max_cols: int = 500
    max_rows: int = 200
    memory_mb: int = 512
    pids: int = 128
    cpu: float = 1.0
    #: Workspace growth ceiling. Rootless Podman cannot express a per-container disk
    #: quota, and the workspace bind mount is the one unbounded write target left once
    #: the rootfs is read-only and both tmpfs mounts are size-capped, so an interactive
    #: shell gets the same polling growth watchdog the one-shot backend uses.
    max_workspace_growth_mb: int = 2048
    read_chunk_bytes: int = 32 * 1024
    queue_chunks: int = 64
    progress_interval_seconds: float = 5.0
    write_timeout_seconds: float = 5.0
    disk_poll_seconds: float = 1.0

    @classmethod
    def from_env(cls) -> PtyLimits:
        return cls(
            max_sessions=_int_env("PUNTY_PTY_MAX_SESSIONS", 4, minimum=0, maximum=64),
            max_sessions_per_workspace=_int_env(
                "PUNTY_PTY_MAX_SESSIONS_PER_WORKSPACE", 2, minimum=0, maximum=64
            ),
            idle_timeout_seconds=_int_env(
                "PUNTY_PTY_IDLE_TIMEOUT_SECONDS", 900, minimum=10, maximum=86_400
            ),
            max_session_seconds=_int_env(
                "PUNTY_PTY_MAX_SESSION_SECONDS", 3600, minimum=10, maximum=86_400
            ),
            max_output_bytes=_int_env(
                "PUNTY_PTY_MAX_OUTPUT_BYTES",
                8 * 1024 * 1024,
                minimum=64 * 1024,
                maximum=512 * 1024 * 1024,
            ),
            max_output_bytes_per_second=_int_env(
                "PUNTY_PTY_MAX_OUTPUT_BYTES_PER_SECOND",
                512 * 1024,
                minimum=4 * 1024,
                maximum=64 * 1024 * 1024,
            ),
            memory_mb=_int_env("PUNTY_PTY_MEMORY_MB", 512, minimum=64, maximum=16_384),
            pids=_int_env("PUNTY_PTY_PIDS", 128, minimum=8, maximum=4096),
            max_workspace_growth_mb=_int_env(
                "PUNTY_PTY_MAX_WORKSPACE_GROWTH_MB", 2048, minimum=1, maximum=1_048_576
            ),
        )


class PtyError(Exception):
    """A refusal carrying a stable machine-readable code for the wire protocol."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class PtySessionClosed(PtyError):
    def __init__(self, detail: str = "the PTY session is closed") -> None:
        super().__init__("session_closed", detail)


@dataclass(slots=True)
class PtySessionView:
    """Structural session state. Contains no terminal content by construction."""

    session_id: str
    execution_id: str
    workspace_id: str
    run_id: str | None
    agent_instance_id: str | None
    container: str
    image: str
    image_id: str | None
    shell: str
    access: str
    cols: int
    rows: int
    state: str
    reason: str | None
    exit_code: int | None
    bytes_in: int
    bytes_out: int
    input_frames: int
    output_frames: int
    resizes: int
    opened_at: str
    closed_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "execution_id": self.execution_id,
            "workspace_id": self.workspace_id,
            "run_id": self.run_id,
            "agent_instance_id": self.agent_instance_id,
            "container": self.container,
            "image": self.image,
            "image_id": self.image_id,
            "shell": self.shell,
            "access": self.access,
            "cols": self.cols,
            "rows": self.rows,
            "state": self.state,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "input_frames": self.input_frames,
            "output_frames": self.output_frames,
            "resizes": self.resizes,
            "opened_at": self.opened_at,
            "closed_at": self.closed_at,
        }


@dataclass(slots=True)
class _Identity:
    workspace_id: str
    run_id: str | None
    agent_instance_id: str | None
    correlation_id: str
    actor_id: str


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class PtySession:
    """One interactive container session.

    Owns the host PTY, the ``podman run`` client process, the bounded output pump, the
    idle/wall-clock watchdog and its own teardown. Closing is idempotent and safe to
    call from any of those tasks.
    """

    def __init__(
        self,
        *,
        session_id: str,
        envelope: ExecutionEnvelope,
        plan_command: list[str],
        container: str,
        image: str,
        access: str,
        mount_source: Path,
        shell: str,
        cols: int,
        rows: int,
        backend: PodmanExecutor,
        journal: EventJournal,
        identity: _Identity,
        limits: PtyLimits,
        on_closed: Callable[[PtySession], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self.envelope = envelope
        self.container = container
        self.image = image
        self.image_id: str | None = None
        self.access = access
        self.shell = shell
        self.cols = cols
        self.rows = rows
        self.limits = limits
        self.state: str = "opening"
        self.reason: str | None = None
        self.exit_code: int | None = None
        self.bytes_in = 0
        self.bytes_out = 0
        self.input_frames = 0
        self.output_frames = 0
        self.resizes = 0
        self.opened_at = iso_now()
        self.closed_at: str | None = None

        self._command = plan_command
        self._mount_source = mount_source
        self._backend = backend
        self._journal = journal
        self._identity = identity
        self._on_closed = on_closed
        self._master: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=limits.queue_chunks)
        self._readable = asyncio.Event()
        self._writable = asyncio.Event()
        self._pump_task: asyncio.Task[None] | None = None
        self._supervise_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._disk_task: asyncio.Task[None] | None = None
        self._close_lock = asyncio.Lock()
        self._closed_event = asyncio.Event()
        self._last_activity = monotonic()
        self._started_monotonic = monotonic()
        self._last_progress = monotonic()
        self._progress_dirty = False
        self._eof = False
        self._close_started = False
        self._workspace_baseline_bytes = 0

    # -------------------------------------------------------------------- properties

    @property
    def closed(self) -> bool:
        return self.state == "closed"

    @property
    def workspace_id(self) -> str:
        return self._identity.workspace_id

    def _tasks(self) -> tuple[asyncio.Task[None] | None, ...]:
        return (
            self._pump_task,
            self._supervise_task,
            self._watchdog_task,
            self._disk_task,
        )

    def view(self) -> PtySessionView:
        return PtySessionView(
            session_id=self.session_id,
            execution_id=self.envelope.execution_id,
            workspace_id=self._identity.workspace_id,
            run_id=self._identity.run_id,
            agent_instance_id=self._identity.agent_instance_id,
            container=self.container,
            image=self.image,
            image_id=self.image_id,
            shell=self.shell,
            access=self.access,
            cols=self.cols,
            rows=self.rows,
            state=self.state,
            reason=self.reason,
            exit_code=self.exit_code,
            bytes_in=self.bytes_in,
            bytes_out=self.bytes_out,
            input_frames=self.input_frames,
            output_frames=self.output_frames,
            resizes=self.resizes,
            opened_at=self.opened_at,
            closed_at=self.closed_at,
        )

    # ------------------------------------------------------------------------- start

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._workspace_baseline_bytes, _, _ = await asyncio.to_thread(
            self._backend.directory_usage, self._mount_source
        )
        master, slave = pty.openpty()
        try:
            _set_winsize(master, self.rows, self.cols)
            self.image_id = await self._backend.resolve_image_id()
            process = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": os.environ.get("HOME", "/tmp"),
                    "LANG": "C.UTF-8",
                    "TERM": "xterm-256color",
                },
                # A separate session keeps the harness's own terminal signals away from
                # the client, and keeps the client off the harness controlling terminal.
                start_new_session=True,
            )
        except BaseException:
            os.close(master)
            os.close(slave)
            raise
        os.close(slave)
        self._master = master
        self._process = process
        os.set_blocking(master, False)
        loop.add_reader(master, self._readable.set)
        self.state = "running"
        self._started_monotonic = monotonic()
        self._last_activity = monotonic()
        self._pump_task = asyncio.create_task(self._pump(), name=f"pty-pump-{self.session_id}")
        self._supervise_task = asyncio.create_task(
            self._supervise(), name=f"pty-supervise-{self.session_id}"
        )
        self._watchdog_task = asyncio.create_task(
            self._watchdog(), name=f"pty-watchdog-{self.session_id}"
        )
        if self.access == "rw" and self.limits.max_workspace_growth_mb > 0:
            self._disk_task = asyncio.create_task(
                self._watch_disk(), name=f"pty-disk-{self.session_id}"
            )
        await self._emit(
            "sandbox.created",
            actor=Actor(type="worker", id=self._backend.name),
            payload={
                "session_id": self.session_id,
                "container": self.container,
                "image": self.image,
                "image_id": self.image_id,
                "interactive": True,
                "network": "none",
                "workspace_access": self.access,
                "shell": self.shell,
            },
        )
        await self._emit(
            "execution.started",
            actor=Actor(type="worker", id=self._backend.name),
            payload={
                "backend": self._backend.name,
                "sandbox_profile": self.envelope.sandbox_profile,
                "session_id": self.session_id,
                "interactive": True,
                "cols": self.cols,
                "rows": self.rows,
            },
        )

    # ------------------------------------------------------------------------ output

    async def output(self) -> AsyncIterator[bytes]:
        """Yield terminal output chunks until the PTY reaches EOF or the session ends.

        The loop polls rather than blocking forever on the queue so that a session torn
        down while the queue is full — where the EOF sentinel has nowhere to go — still
        ends this iterator instead of stranding the transport task.
        """

        while True:
            try:
                chunk = await asyncio.wait_for(self._queue.get(), timeout=0.2)
            except TimeoutError:
                if self._eof and self._queue.empty():
                    return
                continue
            if chunk is None:
                return
            self.output_frames += 1
            yield chunk

    async def _read_chunk(self) -> bytes | None:
        master = self._master
        if master is None:
            return None
        while True:
            try:
                data = os.read(master, self.limits.read_chunk_bytes)
            except BlockingIOError:
                self._readable.clear()
                await self._readable.wait()
                continue
            except (OSError, ValueError):
                # EIO on Linux once every slave descriptor is closed: normal PTY EOF.
                return None
            return data or None

    async def _pump(self) -> None:
        rate = float(self.limits.max_output_bytes_per_second)
        burst = float(self.limits.max_output_burst_bytes)
        tokens = burst
        last = monotonic()
        overflow = False
        try:
            while True:
                chunk = await self._read_chunk()
                if chunk is None:
                    break
                now = monotonic()
                tokens = min(burst, tokens + (now - last) * rate)
                last = now
                if len(chunk) > tokens:
                    # Throttle rather than kill: back-pressure bounds the resource cost
                    # of a noisy command without destroying an operator's session over a
                    # burst of legitimate output. The absolute byte ceiling below is what
                    # actually terminates a runaway.
                    await asyncio.sleep((len(chunk) - tokens) / rate)
                    tokens = 0.0
                    last = monotonic()
                else:
                    tokens -= len(chunk)
                if self.bytes_out + len(chunk) > self.limits.max_output_bytes:
                    overflow = True
                    break
                self.bytes_out += len(chunk)
                self._last_activity = monotonic()
                self._progress_dirty = True
                # A full queue blocks here, which stops draining the PTY and applies real
                # back-pressure to the container instead of buffering without bound.
                await self._queue.put(chunk)
        except asyncio.CancelledError:
            self._signal_eof()
            raise
        self._signal_eof()
        if overflow:
            await self.close("output_limit_exceeded")

    def _signal_eof(self) -> None:
        if self._eof:
            return
        self._eof = True
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)

    # ------------------------------------------------------------------------- input

    async def write(self, data: bytes) -> None:
        if self.state != "running":
            raise PtySessionClosed()
        if not data:
            return
        if len(data) > self.limits.max_input_frame_bytes:
            raise PtyError(
                "input_frame_too_large",
                f"an input frame may carry at most {self.limits.max_input_frame_bytes} bytes",
            )
        if self.bytes_in + len(data) > self.limits.max_input_bytes:
            await self.close("input_limit_exceeded")
            raise PtyError(
                "input_limit_exceeded",
                f"the session input ceiling of {self.limits.max_input_bytes} bytes was reached",
            )
        self.bytes_in += len(data)
        self.input_frames += 1
        self._last_activity = monotonic()
        self._progress_dirty = True
        await self._write_all(data)

    async def _write_all(self, data: bytes) -> None:
        master = self._master
        if master is None:
            raise PtySessionClosed()
        loop = asyncio.get_running_loop()
        view = memoryview(data)
        while view:
            try:
                written = os.write(master, view)
            except BlockingIOError:
                self._writable.clear()
                loop.add_writer(master, self._writable.set)
                try:
                    await asyncio.wait_for(
                        self._writable.wait(), timeout=self.limits.write_timeout_seconds
                    )
                except TimeoutError as exc:
                    # A container that never drains its own terminal input must not wedge
                    # the socket handler; the session is torn down instead.
                    await self.close("input_stalled")
                    raise PtyError(
                        "input_stalled", "the sandbox stopped reading terminal input"
                    ) from exc
                finally:
                    with contextlib.suppress(ValueError, OSError):
                        loop.remove_writer(master)
                continue
            except (OSError, ValueError) as exc:
                raise PtySessionClosed() from exc
            view = view[written:]

    async def resize(self, cols: int, rows: int) -> None:
        if self.state != "running":
            raise PtySessionClosed()
        if not (1 <= cols <= self.limits.max_cols and 1 <= rows <= self.limits.max_rows):
            raise PtyError(
                "invalid_resize",
                f"cols must be 1..{self.limits.max_cols} and rows 1..{self.limits.max_rows}",
            )
        master = self._master
        process = self._process
        if master is None or process is None:
            raise PtySessionClosed()
        self.cols = cols
        self.rows = rows
        self.resizes += 1
        self._last_activity = monotonic()
        self._progress_dirty = True
        try:
            _set_winsize(master, rows, cols)
        except (OSError, ValueError) as exc:
            raise PtySessionClosed() from exc
        # The podman client reads the new size from its own terminal on SIGWINCH and
        # propagates it to the container's TTY; without the signal the ioctl is invisible
        # to the process inside the sandbox. The liveness check is not cosmetic: once the
        # supervisor has reaped the client, its PID may already belong to something else.
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.kill(process.pid, signal.SIGWINCH)

    # ---------------------------------------------------------------------- watchdogs

    async def _supervise(self) -> None:
        process = self._process
        if process is None:
            return
        code = await process.wait()
        self.exit_code = code
        # Let the pump reach PTY EOF so buffered output is delivered before the exit
        # frame, but never wait on it without a bound. CancelledError is deliberately
        # *not* suppressed: when another task is already closing the session it cancels
        # this one, and swallowing that cancellation would send this task on to wait for
        # the very close that is waiting for it.
        pump = self._pump_task
        if pump is not None and not pump.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pump), timeout=2.0)
        await self.close("exited")

    async def _watchdog(self) -> None:
        deadline = self._started_monotonic + self.limits.max_session_seconds
        while True:
            await asyncio.sleep(1.0)
            now = monotonic()
            if now >= deadline:
                await self.close("session_timeout")
                return
            if now - self._last_activity >= self.limits.idle_timeout_seconds:
                await self.close("idle_timeout")
                return
            if (
                self._progress_dirty
                and now - self._last_progress >= self.limits.progress_interval_seconds
            ):
                self._last_progress = now
                self._progress_dirty = False
                await self._emit_progress()

    async def _watch_disk(self) -> None:
        """Enforce the workspace growth ceiling an interactive shell would otherwise lack.

        Rootless Podman has no per-container disk quota, so this is a polling watchdog on
        growth relative to the pre-session baseline, exactly like the one-shot backend's.
        A burst therefore overshoots by up to one poll interval of write throughput
        before teardown; it is a ceiling, not a filesystem quota.
        """

        ceiling = self._workspace_baseline_bytes + self.limits.max_workspace_growth_mb * 1024 * 1024
        while True:
            await asyncio.sleep(self.limits.disk_poll_seconds)
            size, _, entries_exceeded = await asyncio.to_thread(
                self._backend.directory_usage, self._mount_source
            )
            if entries_exceeded or size > ceiling:
                await self.close("disk_limit_exceeded")
                return

    async def _emit_progress(self) -> None:
        """Aggregated structural I/O counters.

        Deliberately *not* one event per keystroke: a per-keystroke event would both
        flood the journal and record the operator's typing cadence, which is a timing
        side channel over content the harness has promised never to observe.
        """

        await self._emit(
            "execution.progress",
            actor=Actor(type="worker", id=self._backend.name),
            payload={
                "session_id": self.session_id,
                "interactive": True,
                "input_bytes": self.bytes_in,
                "input_frames": self.input_frames,
                "output_bytes": self.bytes_out,
                "output_frames": self.output_frames,
                "resizes": self.resizes,
                "cols": self.cols,
                "rows": self.rows,
            },
        )

    # ------------------------------------------------------------------------- close

    async def close(self, reason: PtyExitReason | str) -> None:
        """Tear the session down exactly once, from whichever task notices first.

        Several tasks can race here — the output pump on overflow, the watchdogs on a
        timeout, the process supervisor on exit, and the transport on client disconnect.
        Only the first caller performs teardown; the rest wait for it. A late caller that
        the first one is cancelling is interrupted by that cancellation rather than
        deadlocking on the completion event.
        """

        async with self._close_lock:
            already = self._close_started
            if not already:
                self._close_started = True
                self.reason = reason
                self.state = "closing"
        if already:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._closed_event.wait(), timeout=60)
            return
        try:
            await self._teardown(reason)
        finally:
            # Whatever happened above — including this task being cancelled — the session
            # must end up marked closed and every waiter released. Leaving
            # ``_closed_event`` unset would strand a concurrent closer for a full minute.
            self.state = "closed"
            if self.closed_at is None:
                self.closed_at = iso_now()
            self._signal_eof()
            self._readable.set()
            self._writable.set()
            self._closed_event.set()
            if self._on_closed is not None:
                self._on_closed(self)

    async def _teardown(self, reason: PtyExitReason | str) -> None:
        process = self._process
        # Container first, then the client: reversing this is what left containers wedged
        # in ``Stopping`` while ``rm -f`` retried against a container still being stopped.
        removed = await self._backend.teardown_container(process, self.container)
        if process is not None and self.exit_code is None:
            self.exit_code = process.returncode

        current = asyncio.current_task()
        pump = self._pump_task
        if pump is not None and pump is not current and not pump.done():
            # The container is already dead, so the PTY is about to EOF. A short bounded
            # wait lets the pump deliver the last of the output before the exit frame.
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(pump), timeout=1.0)
        for task in self._tasks():
            if task is None or task is current or task.done():
                continue
            task.cancel()
        pending = [task for task in self._tasks() if task is not None and task is not current]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        master = self._master
        if master is not None:
            loop = asyncio.get_running_loop()
            with contextlib.suppress(ValueError, OSError):
                loop.remove_reader(master)
            with contextlib.suppress(ValueError, OSError):
                loop.remove_writer(master)
            with contextlib.suppress(OSError):
                os.close(master)
            self._master = None
        self._signal_eof()
        self._readable.set()
        self._writable.set()
        self.closed_at = iso_now()
        final_reason = str(self.reason or reason)
        if final_reason == "exited":
            kind = "execution.completed" if self.exit_code == 0 else "execution.failed"
        else:
            kind = _CLOSING_EVENT_KIND.get(final_reason, "execution.failed")
        await self._emit(
            kind,
            actor=Actor(type="worker", id=self._backend.name),
            payload={
                "session_id": self.session_id,
                "interactive": True,
                "status": "succeeded" if kind == "execution.completed" else final_reason,
                "reason": final_reason,
                "exit_code": self.exit_code,
                "input_bytes": self.bytes_in,
                "input_frames": self.input_frames,
                "output_bytes": self.bytes_out,
                "output_frames": self.output_frames,
                "resizes": self.resizes,
                "duration_ms": int((monotonic() - self._started_monotonic) * 1000),
                "output_persisted": False,
            },
        )
        await self._emit(
            "sandbox.destroyed",
            actor=Actor(type="worker", id=self._backend.name),
            payload={
                "session_id": self.session_id,
                "container": self.container,
                "removed": removed,
                "reason": final_reason,
            },
        )

    async def wait_closed(self) -> None:
        await self._closed_event.wait()

    # ------------------------------------------------------------------------ events

    async def _emit(
        self,
        kind: str,
        *,
        actor: Actor,
        payload: dict[str, Any],
    ) -> None:
        await self._journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=self._identity.workspace_id,
                run_id=self._identity.run_id,
                agent_instance_id=self._identity.agent_instance_id,
                aggregate=AggregateRef(type="execution", id=self.envelope.execution_id),
                actor=actor,
                payload=payload,
                correlation_id=self._identity.correlation_id,
            )
        )


class PtySessionManager:
    """Admission control, lifecycle, and canonical events for interactive sessions."""

    def __init__(
        self,
        *,
        store: SqlStore,
        journal: EventJournal,
        backend: PodmanExecutor,
        authorize_workspace_root: Callable[[Path], Path],
        limits: PtyLimits | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.backend = backend
        self.limits = limits or PtyLimits()
        self._authorize_root = authorize_workspace_root
        self._sessions: dict[str, PtySession] = {}
        #: Slots claimed by an ``open`` that has passed admission but has not yet
        #: registered its session. Admission counts these alongside live sessions,
        #: which is what makes the two ceilings binding rather than advisory: see
        #: :meth:`_admit`.
        self._reservations: dict[str, str] = {}

    # -------------------------------------------------------------------- inspection

    def get(self, session_id: str) -> PtySession | None:
        return self._sessions.get(session_id)

    def list(self, workspace_id: str | None = None) -> list[PtySessionView]:
        return [
            session.view()
            for session in self._sessions.values()
            if workspace_id is None or session.workspace_id == workspace_id
        ]

    def limits_view(self) -> dict[str, Any]:
        return {
            "max_sessions": self.limits.max_sessions,
            "max_sessions_per_workspace": self.limits.max_sessions_per_workspace,
            "idle_timeout_seconds": self.limits.idle_timeout_seconds,
            "max_session_seconds": self.limits.max_session_seconds,
            "max_output_bytes": self.limits.max_output_bytes,
            "max_output_bytes_per_second": self.limits.max_output_bytes_per_second,
            "max_input_bytes": self.limits.max_input_bytes,
            "max_input_frame_bytes": self.limits.max_input_frame_bytes,
            "max_cols": self.limits.max_cols,
            "max_rows": self.limits.max_rows,
            "memory_mb": self.limits.memory_mb,
            "pids": self.limits.pids,
            "cpu": self.limits.cpu,
            "shells": sorted(SHELL_COMMANDS),
            "protocol": PTY_PROTOCOL,
        }

    async def health(self) -> dict[str, Any]:
        backend = await self.backend.health()
        available = bool(backend.get("configured")) and self.limits.max_sessions > 0
        blockers: list[str] = []
        if not backend.get("configured"):
            blockers.append("podman_backend_unavailable")
        if self.limits.max_sessions <= 0:
            blockers.append("pty_sessions_disabled")
        return {
            "available": available,
            "blockers": blockers,
            "active_sessions": len(self._sessions),
            "backend": backend,
            "limits": self.limits_view(),
            "content_persisted": False,
        }

    # --------------------------------------------------------------------- admission

    def _admitted(self, workspace_id: str) -> tuple[int, int]:
        """How many session slots are taken globally, and for one workspace.

        Reservations count. Counting only live sessions was the defect: ``open``
        checked the ceilings and then awaited twice (the run and agent-instance
        authority reads) before registering anything in :attr:`_sessions`, so two
        handshakes arriving together both counted the same empty dictionary, both
        passed, and both went on to start a container. The declared ceiling became
        advisory -- with ``max_sessions=1`` two rootless containers ran, each with
        its own memory, pid and CPU budget.
        """

        total = len(self._sessions) + len(self._reservations)
        for_workspace = sum(
            1 for session in self._sessions.values() if session.workspace_id == workspace_id
        ) + sum(1 for reserved in self._reservations.values() if reserved == workspace_id)
        return total, for_workspace

    def _reserve(self, workspace_id: str) -> str:
        """Hold a slot for an ``open`` that has passed admission but not yet started.

        Correctness rests on *where* this is called, not on what it does: there is
        no ``await`` between the counts that authorised the session and this insert,
        so no other coroutine can observe the pre-reservation state. The slot is
        handed to the session at registration and released by :meth:`_release` on
        every failure path.
        """

        reservation = new_id("ptyslot")
        self._reservations[reservation] = workspace_id
        return reservation

    def _release(self, reservation: str | None) -> None:
        if reservation is not None:
            self._reservations.pop(reservation, None)

    # -------------------------------------------------------------------------- open

    async def open(
        self,
        *,
        workspace_id: str,
        run_id: str | None = None,
        agent_instance_id: str | None = None,
        shell: str = DEFAULT_SHELL,
        cols: int = 80,
        rows: int = 24,
        read_only: bool = False,
        actor_id: str = "user_local",
    ) -> PtySession:
        if self.limits.max_sessions <= 0:
            raise PtyError("pty_disabled", "interactive sandbox sessions are disabled")
        if shell not in SHELL_COMMANDS:
            raise PtyError(
                "unknown_shell",
                f"shell must be one of {sorted(SHELL_COMMANDS)}",
            )
        if not (1 <= cols <= self.limits.max_cols and 1 <= rows <= self.limits.max_rows):
            raise PtyError(
                "invalid_resize",
                f"cols must be 1..{self.limits.max_cols} and rows 1..{self.limits.max_rows}",
            )
        # Everything from here to ``self._reserve`` runs without yielding: the counts,
        # the trust decision and the claim are one uninterrupted step, so a concurrent
        # ``open`` either sees the reservation or has not started. Keeping the trust
        # check between the two ceiling checks preserves the refusal precedence the
        # route already had.
        self._reap()
        total, _ = self._admitted(workspace_id)
        if total >= self.limits.max_sessions:
            raise PtyError(
                "session_limit_reached",
                f"at most {self.limits.max_sessions} interactive sessions may run at once",
            )
        # Live authority, re-read now: a run or an agent may outlive the trust decision
        # that allowed it, and an operator shell reads and writes workspace content.
        workspace = require_active_trusted_workspace(
            self.store, workspace_id, operation="interactive sandbox session"
        )
        _, per_workspace = self._admitted(workspace_id)
        if per_workspace >= self.limits.max_sessions_per_workspace:
            raise PtyError(
                "workspace_session_limit_reached",
                f"at most {self.limits.max_sessions_per_workspace} interactive sessions "
                "may run at once for one workspace",
            )
        reservation = self._reserve(workspace_id)
        try:
            return await self._open_reserved(
                workspace=workspace,
                workspace_id=workspace_id,
                run_id=run_id,
                agent_instance_id=agent_instance_id,
                shell=shell,
                cols=cols,
                rows=rows,
                read_only=read_only,
                actor_id=actor_id,
                reservation=reservation,
            )
        finally:
            # A no-op once ``_open_reserved`` has handed the slot to the session;
            # the release that matters is every failure path before that point.
            self._release(reservation)

    async def _open_reserved(
        self,
        *,
        workspace: WorkspaceView,
        workspace_id: str,
        run_id: str | None,
        agent_instance_id: str | None,
        shell: str,
        cols: int,
        rows: int,
        read_only: bool,
        actor_id: str,
        reservation: str,
    ) -> PtySession:
        """The awaited part of ``open``, run while a slot is already held."""

        if run_id is not None:
            run = await offload(self.store.get_run, run_id)
            if run.workspace_id != workspace_id:
                raise PtyError("run_mismatch", "the run belongs to a different workspace")
        if agent_instance_id is not None:
            instance = await offload(self.store.get_agent_instance, agent_instance_id)
            instance_run = getattr(instance, "run_id", None)
            if run_id is not None and instance_run is not None and instance_run != run_id:
                raise PtyError("agent_mismatch", "the agent instance belongs to a different run")
        root = self._authorize_root(Path(workspace.root_path))

        session_id = new_id("ptysession")
        execution_id = new_id("exec")
        envelope = ExecutionEnvelope(
            execution_id=execution_id,
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace_id,
            # No fake domain identity is minted for an operator session: the placeholders
            # follow the platform-workspace convention already used by
            # ``ExecutionManager.execute_workspace_service`` rather than inventing a run
            # or an agent that does not exist. Canonical events carry the real ids only.
            run_id=run_id or f"platform_workspace_{workspace_id}",
            agent_instance_id=agent_instance_id or "operator_pty",
            tool_name="sandbox.pty",
            tool_version="1.0.0",
            arguments={"argv": list(SHELL_COMMANDS[shell])},
            backend=self.backend.name,
            sandbox_profile="workspace-interactive",
            workspace_mount=WorkspaceMount(
                source=str(root),
                target="/workspace",
                access="read_only" if read_only else "read_write",
            ),
            network_profile="deny",
            resources=ResourceLimits(
                cpu=self.limits.cpu,
                memory_mb=self.limits.memory_mb,
                pids=self.limits.pids,
                # The ceiling this session's own growth watchdog enforces, so the
                # canonical envelope projection states the real limit rather than 0.
                disk_mb=self.limits.max_workspace_growth_mb,
                timeout_seconds=self.limits.max_session_seconds,
            ),
            correlation_id=new_id("corr"),
            # Terminal traffic never reaches an event payload or a durable row. The
            # policy is recorded on the envelope so the intent is visible in the
            # canonical projection, not only in this module.
            audit_output_policy="structural_only",
            metadata={"interactive": True, "shell": shell, "session_id": session_id},
        )
        try:
            plan = self.backend.plan_container(envelope, tty=True)
        except EnvelopeRejected as rejected:
            raise PtyError(rejected.code, rejected.detail) from rejected

        identity = _Identity(
            workspace_id=workspace_id,
            run_id=run_id,
            agent_instance_id=agent_instance_id,
            correlation_id=envelope.correlation_id,
            actor_id=actor_id,
        )
        session = PtySession(
            session_id=session_id,
            envelope=envelope,
            plan_command=plan.command,
            container=plan.name,
            image=plan.image,
            access=plan.access,
            mount_source=plan.source,
            shell=shell,
            cols=cols,
            rows=rows,
            backend=self.backend,
            journal=self.journal,
            identity=identity,
            limits=self.limits,
            on_closed=self._forget,
        )
        # Two synchronous statements with no yield between them: the slot moves from
        # the reservation to the session without the total ever dipping.
        self._sessions[session_id] = session
        self._release(reservation)
        await self.journal.append(
            EventAppend(
                event_kind="execution.queued",
                workspace_id=workspace_id,
                run_id=run_id,
                agent_instance_id=agent_instance_id,
                aggregate=AggregateRef(type="execution", id=execution_id),
                actor=Actor(type="operator", id=actor_id),
                payload={
                    **execution_envelope_projection(envelope),
                    "interactive": True,
                    "session_id": session_id,
                    "shell": shell,
                },
                correlation_id=envelope.correlation_id,
            )
        )
        try:
            await session.start()
        except BaseException as exc:
            self._sessions.pop(session_id, None)
            # ``start`` can fail after the container is up and its pump/watchdog tasks
            # are running — an event append is the usual candidate. Close the session
            # properly first so those tasks and the PTY descriptor go with it, then
            # remove the container again unconditionally in case close itself failed.
            with contextlib.suppress(Exception):
                await session.close("start_failed")
            with contextlib.suppress(Exception):
                await self.backend.teardown_container(None, plan.name)
            await self.journal.append(
                EventAppend(
                    event_kind="execution.failed",
                    workspace_id=workspace_id,
                    run_id=run_id,
                    agent_instance_id=agent_instance_id,
                    aggregate=AggregateRef(type="execution", id=execution_id),
                    actor=Actor(type="worker", id=self.backend.name),
                    payload={
                        "session_id": session_id,
                        "interactive": True,
                        "status": "start_failed",
                        "reason": "start_failed",
                        "error_type": type(exc).__name__,
                        "output_persisted": False,
                    },
                    correlation_id=envelope.correlation_id,
                )
            )
            raise PtyError("start_failed", "the interactive sandbox failed to start") from exc
        return session

    # ------------------------------------------------------------------------- close

    def _forget(self, session: PtySession) -> None:
        self._sessions.pop(session.session_id, None)

    def _reap(self) -> None:
        for session_id, session in list(self._sessions.items()):
            if session.closed:
                self._sessions.pop(session_id, None)

    async def close(self, session_id: str, reason: PtyExitReason | str) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        await session.close(reason)
        self._sessions.pop(session_id, None)

    async def close_all(self, reason: PtyExitReason | str = "server_shutdown") -> None:
        sessions = list(self._sessions.values())
        for session in sessions:
            with contextlib.suppress(Exception):
                await session.close(reason)
        self._sessions.clear()


__all__ = [
    "DEFAULT_SHELL",
    "PTY_PROTOCOL",
    "SHELL_COMMANDS",
    "PtyError",
    "PtyExitReason",
    "PtyLimits",
    "PtySession",
    "PtySessionClosed",
    "PtySessionManager",
    "PtySessionView",
]
