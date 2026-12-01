"""Adversarial evidence for interactive managed shells.

Every container-backed test here drives a *real* rootless Podman container through the
real :class:`PtySessionManager`, over a real host PTY. Nothing about the podman
invocation is mocked: posture assertions are made on output observed from inside the
sandbox, and teardown assertions on host state after the session ends.

Event-kind mapping. The vocabulary in ``schemas/event-vocabulary.json`` is CLOSED at
``schema_version`` 3 and this feature adds nothing to it. Interactive sessions reuse the
existing ``tool_execution`` group exactly as one-shot execution does:

===========================  =====================================================
canonical kind               interactive meaning
===========================  =====================================================
``execution.queued``         session admitted; envelope projection recorded
``sandbox.created``          container started with a TTY attached
``execution.started``        PTY attached and running
``execution.progress``       aggregated structural I/O counters (never keystrokes)
``execution.completed``      shell exited 0
``execution.failed``         shell exited non-zero, or a limit terminated it
``execution.cancelled``      operator closed, client disconnected, server shutdown
``execution.expired``        idle timeout or wall-clock ceiling
``sandbox.destroyed``        container removed, with the removal actually verified
===========================  =====================================================

The container-backed tests skip cleanly when podman or the worker image is absent so the
offline suite stays green on any machine. The authority and admission guards below run
everywhere.

Run just this module::

    PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_pty_sessions.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from time import monotonic

import pytest

from punty.domain import WorkspaceState, WorkspaceTrustState
from punty.errors import PolicyDenied
from punty.execution.backends.podman import PodmanExecutor
from punty.execution.pty import (
    PtyError,
    PtyLimits,
    PtySession,
    PtySessionManager,
)
from tests.sandbox_helpers import pinned_image_reference

PODMAN = shutil.which("podman")
IMAGE = os.getenv("PUNTY_PODMAN_TEST_IMAGE", "localhost/punty-worker:dev")

#: A value typed into the terminal that must never reach an event, a row, or a log.
#: It stands in for the credentials an operator inevitably pastes into a shell.
TYPED_SECRET = "SUPERSECRET_TOKEN_ABC123"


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
    reason=f"rootless podman with {IMAGE} is required for interactive sandbox evidence",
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


@pytest.fixture(scope="module", autouse=True)
def preexisting_ah_containers() -> set[str]:
    return ah_containers()


@pytest.fixture()
def harness(harness_env: Path, monkeypatch: pytest.MonkeyPatch):
    from punty.api.app import build_state
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "true")
    # The preflight requires an immutable reference; resolve rather than relax it.
    monkeypatch.setenv("PUNTY_PODMAN_IMAGE", pinned_image_reference(IMAGE))
    get_settings.cache_clear()
    state = build_state()
    yield state
    get_settings.cache_clear()


def build_manager(state, **limit_overrides) -> PtySessionManager:
    settings = state.settings
    backend = PodmanExecutor(
        enabled=True,
        image=IMAGE,
        allowed_mount_roots=(
            settings.workspace_root,
            settings.artifact_root,
            settings.git_worktree_root,
        ),
        # Mutable-tag execution is refused by default; a locally built image is the
        # case the waiver exists for. See tests/test_podman_sandbox.py::executor.
        allow_unpinned_image=True,
    )
    return PtySessionManager(
        store=state.store,
        journal=state.journal,
        backend=backend,
        authorize_workspace_root=state.workspace.authorize_workspace_root,
        limits=PtyLimits(**limit_overrides),
    )


def make_workspace(state, name: str = "pty"):
    root = state.settings.workspace_root / name
    root.mkdir(parents=True, exist_ok=True)
    return state.store.create_workspace(name=name, root_path=str(root))


class Terminal:
    """Drain a session's output and wait for markers, without ever persisting it."""

    def __init__(self, session: PtySession) -> None:
        self.session = session
        self.buffer = bytearray()
        self.task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        async for chunk in self.session.output():
            self.buffer.extend(chunk)

    @property
    def text(self) -> str:
        return self.buffer.decode("utf-8", "replace")

    async def expect(self, marker: str, timeout: float = 30.0) -> str:
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if marker in self.text:
                return self.text
            await asyncio.sleep(0.05)
        raise AssertionError(f"never observed {marker!r} in terminal output:\n{self.text}")

    async def run(self, command: str, marker: str, timeout: float = 30.0) -> str:
        await self.session.write(command.encode() + b"\n")
        return await self.expect(marker, timeout=timeout)

    async def stop(self) -> None:
        if not self.task.done():
            self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task


async def open_terminal(
    manager: PtySessionManager, workspace_id: str, **kwargs
) -> tuple[PtySession, Terminal]:
    session = await manager.open(workspace_id=workspace_id, **kwargs)
    terminal = Terminal(session)
    # Every allowed shell prints an interactive prompt containing "$".
    await terminal.expect("$", timeout=60.0)
    return session, terminal


def workspace_events(state, workspace_id: str) -> list:
    return state.journal.list_workspace(workspace_id, after_global_sequence=0, limit=2000)


def event_kinds(state, workspace_id: str) -> list[str]:
    return [event.event_kind for event in workspace_events(state, workspace_id)]


# ------------------------------------------------------------------ admission guards
# These must hold whether or not podman is installed.


def test_untrusted_workspace_cannot_open_an_interactive_session(harness) -> None:
    manager = build_manager(harness)
    workspace = make_workspace(harness)
    harness.store.update_workspace_trust(
        workspace.id, WorkspaceTrustState.UNTRUSTED, {"source": "test"}
    )

    with pytest.raises(PolicyDenied, match="workspace trust"):
        asyncio.run(manager.open(workspace_id=workspace.id))


def test_archived_workspace_cannot_open_an_interactive_session(harness) -> None:
    manager = build_manager(harness)
    workspace = make_workspace(harness)
    harness.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)

    with pytest.raises(PolicyDenied, match="archived"):
        asyncio.run(manager.open(workspace_id=workspace.id))


def test_operator_cannot_choose_an_arbitrary_command(harness) -> None:
    """The endpoint selects a shell by name; it is not a general run-anything API."""

    manager = build_manager(harness)
    workspace = make_workspace(harness)

    with pytest.raises(PtyError) as error:
        asyncio.run(manager.open(workspace_id=workspace.id, shell="/bin/sh -c curl evil"))
    assert error.value.code == "unknown_shell"


def test_disabled_backend_refuses_before_touching_the_host(harness) -> None:
    manager = PtySessionManager(
        store=harness.store,
        journal=harness.journal,
        backend=PodmanExecutor(enabled=False, image=IMAGE),
        authorize_workspace_root=harness.workspace.authorize_workspace_root,
    )
    workspace = make_workspace(harness)

    with pytest.raises(PtyError) as error:
        asyncio.run(manager.open(workspace_id=workspace.id))
    assert error.value.code == "backend_disabled"


def test_sessions_can_be_disabled_entirely(harness) -> None:
    manager = build_manager(harness, max_sessions=0)
    workspace = make_workspace(harness)

    with pytest.raises(PtyError) as error:
        asyncio.run(manager.open(workspace_id=workspace.id))
    assert error.value.code == "pty_disabled"


def test_absurd_terminal_geometry_is_refused(harness) -> None:
    manager = build_manager(harness)
    workspace = make_workspace(harness)

    with pytest.raises(PtyError) as error:
        asyncio.run(manager.open(workspace_id=workspace.id, cols=100_000, rows=1))
    assert error.value.code == "invalid_resize"


def test_interactive_envelope_inherits_the_hardened_posture(harness) -> None:
    """The argv an interactive session would run, asserted without starting it.

    ``plan_container`` is the single place a container argv is built, so an interactive
    plan cannot drift away from the one-shot posture the sandbox suite proves.
    """

    from punty.execution.models import (
        ExecutionEnvelope,
        ResourceLimits,
        WorkspaceMount,
    )
    from punty.ids import new_id

    settings = harness.settings
    backend = PodmanExecutor(
        enabled=True,
        image=IMAGE,
        allowed_mount_roots=(settings.workspace_root,),
        allow_unpinned_image=True,
    )
    root = settings.workspace_root / "plan"
    root.mkdir(parents=True, exist_ok=True)
    envelope = ExecutionEnvelope(
        execution_id=new_id("exec"),
        tool_call_id=new_id("toolcall"),
        workspace_id=new_id("ws"),
        run_id=new_id("run"),
        agent_instance_id="operator_pty",
        tool_name="sandbox.pty",
        tool_version="1.0.0",
        arguments={"argv": ["/bin/bash", "-i"]},
        backend="podman",
        sandbox_profile="workspace-interactive",
        workspace_mount=WorkspaceMount(source=str(root), target="/workspace"),
        resources=ResourceLimits(timeout_seconds=60),
        correlation_id=new_id("corr"),
    )
    interactive = backend.plan_container(envelope, tty=True).command
    one_shot = backend.plan_container(envelope, tty=False).command

    for flag in (
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--network=none",
        "--pull=never",
    ):
        assert flag in interactive, flag
    assert "--user" in interactive and "10001:10001" in interactive
    assert "--pids-limit" in interactive and "--memory" in interactive
    assert "--cpus" in interactive and "--timeout" in interactive
    assert f"{root}:/workspace:Z,rw" in interactive
    assert "--privileged" not in interactive
    # No container socket, ever.
    assert not any("docker.sock" in part or "podman.sock" in part for part in interactive)
    # `-i -t` and a TERM value are the *only* differences from the one-shot invocation:
    # strip them and the two argv lists must be byte-for-byte identical.
    assert interactive[2:4] == ["-i", "-t"]
    stripped = interactive[:2] + interactive[4:]
    term = stripped.index("TERM=xterm-256color")
    assert stripped[term - 1] == "--env"
    assert stripped[: term - 1] + stripped[term + 1 :] == one_shot


def test_a_network_profile_other_than_deny_is_refused(harness) -> None:
    from punty.execution.backends.podman import EnvelopeRejected
    from punty.execution.models import (
        ExecutionEnvelope,
        WorkspaceMount,
    )
    from punty.ids import new_id

    settings = harness.settings
    backend = PodmanExecutor(
        enabled=True,
        image=IMAGE,
        allowed_mount_roots=(settings.workspace_root,),
        allow_unpinned_image=True,
    )
    envelope = ExecutionEnvelope(
        execution_id=new_id("exec"),
        tool_call_id=new_id("toolcall"),
        workspace_id=new_id("ws"),
        run_id=new_id("run"),
        agent_instance_id="operator_pty",
        tool_name="sandbox.pty",
        tool_version="1.0.0",
        arguments={"argv": ["/bin/bash", "-i"]},
        backend="podman",
        sandbox_profile="workspace-interactive",
        workspace_mount=WorkspaceMount(source=str(settings.workspace_root)),
        network_profile="allow",
        correlation_id=new_id("corr"),
    )
    with pytest.raises(EnvelopeRejected) as error:
        backend.plan_container(envelope, tty=True)
    assert error.value.code == "network_profile_unsupported"


def test_a_run_from_another_workspace_cannot_be_bound_to_a_session(harness) -> None:
    """Binding a session to a run must not cross a workspace boundary."""

    manager = build_manager(harness)
    first = make_workspace(harness, "pty-bind-a")
    second = make_workspace(harness, "pty-bind-b")
    run = harness.store.create_run(
        workspace_id=second.id,
        title="other",
        root_agent="root",
        model_profile="fake",
        budget_usd=1.0,
    )

    with pytest.raises(PtyError) as error:
        asyncio.run(manager.open(workspace_id=first.id, run_id=run.id))
    assert error.value.code == "run_mismatch"


def test_manager_health_never_claims_availability_without_a_backend(harness) -> None:
    manager = PtySessionManager(
        store=harness.store,
        journal=harness.journal,
        backend=PodmanExecutor(enabled=False, image=IMAGE),
        authorize_workspace_root=harness.workspace.authorize_workspace_root,
    )
    health = asyncio.run(manager.health())
    assert health["available"] is False
    assert "podman_backend_unavailable" in health["blockers"]
    assert health["content_persisted"] is False


# ------------------------------------------------------------------- real containers


@requires_podman
def test_session_echoes_input_resizes_and_exits_cleanly(harness) -> None:
    manager = build_manager(harness)
    workspace = make_workspace(harness)

    async def scenario() -> tuple[PtySession, str]:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            # Arithmetic expansion so the marker in the *result* differs from the
            # terminal echo of the command itself.
            await terminal.run("echo HELLO_FROM_PTY_$((6*7))", "HELLO_FROM_PTY_42")
            await terminal.run("test -t 0 && echo IS_A_TTY", "IS_A_TTY")

            await session.resize(132, 40)
            await terminal.run("stty size", "40 132")

            await session.write(b"exit\n")
            await asyncio.wait_for(session.wait_closed(), timeout=30)
        finally:
            await terminal.stop()
        return session, terminal.text

    session, text = asyncio.run(scenario())

    assert "HELLO_FROM_PTY_42" in text
    assert "IS_A_TTY" in text
    assert "40 132" in text
    assert session.reason == "exited"
    assert session.exit_code == 0
    assert session.resizes == 1
    assert session.bytes_out > 0
    assert not container_exists(session.container)
    assert manager.get(session.session_id) is None

    kinds = event_kinds(harness, workspace.id)
    assert kinds[:3] == ["execution.queued", "sandbox.created", "execution.started"]
    assert kinds[-2:] == ["execution.completed", "sandbox.destroyed"]
    destroyed = workspace_events(harness, workspace.id)[-1]
    assert destroyed.payload["removed"] is True
    assert destroyed.payload["container"] == session.container


@requires_podman
def test_terminal_content_never_reaches_an_event_or_a_row(harness) -> None:
    """The single most important property: typed secrets stay in memory only."""

    manager = build_manager(harness)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            await terminal.run(f"echo {TYPED_SECRET} && echo DONE_$((1+1))", "DONE_2")
            await session.write(b"exit\n")
            await asyncio.wait_for(session.wait_closed(), timeout=30)
            assert TYPED_SECRET in terminal.text
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())

    events = workspace_events(harness, workspace.id)
    assert events
    serialized = json.dumps([event.model_dump(mode="json") for event in events])
    assert TYPED_SECRET not in serialized
    # Nor any fragment of the command line, the prompt, or the shell banner.
    for fragment in ("echo ", "DONE_2", "bash-", "sh-5"):
        assert fragment not in serialized, fragment

    # Structural facts *are* recorded, so the audit trail is not merely empty.
    terminal_events = [
        event
        for event in events
        if event.payload.get("session_id") == session.session_id and "output_bytes" in event.payload
    ]
    assert terminal_events
    assert terminal_events[-1].payload["output_bytes"] > 0
    assert terminal_events[-1].payload["input_bytes"] > 0
    assert terminal_events[-1].payload["output_persisted"] is False

    # And no execution_jobs row was created: a PTY session is operator-scoped, not
    # agent/run-scoped, so it records canonical events rather than a fake job identity.
    jobs = harness.store.list_execution_jobs(f"platform_workspace_{workspace.id}")
    assert jobs == []


@requires_podman
def test_posture_holds_inside_the_running_interactive_container(harness) -> None:
    """Posture asserted from inside the sandbox, over the PTY itself."""

    manager = build_manager(harness)
    workspace = make_workspace(harness)
    root = Path(harness.store.get_workspace(workspace.id).root_path)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "config").write_text("[core]\n\tsecret = host-only\n", encoding="utf-8")

    async def scenario() -> dict[str, str]:
        session, terminal = await open_terminal(manager, workspace.id)
        observed: dict[str, str] = {}
        try:
            observed["uid"] = await terminal.run("echo UID=$(id -u)", "UID=")
            observed["gid"] = await terminal.run("echo GID=$(id -g)", "GID=")
            observed["caps"] = await terminal.run(
                "echo CAPS=$(grep ^CapEff /proc/self/status | tr -d '\\t' )", "CAPS="
            )
            observed["nnp"] = await terminal.run(
                "echo NNP=$(grep ^NoNewPrivs /proc/self/status | tr -d '\\t')", "NNP="
            )
            observed["seccomp"] = await terminal.run(
                "echo SECCOMP=$(grep ^Seccomp: /proc/self/status | tr -d '\\t')", "SECCOMP="
            )
            observed["rootfs"] = await terminal.run(
                "touch /etc/harness-escape 2>&1 | tail -1; echo ROFS_DONE", "ROFS_DONE"
            )
            observed["workspace"] = await terminal.run(
                "touch /workspace/written-by-pty && echo WS_WRITABLE", "WS_WRITABLE"
            )
            observed["git"] = await terminal.run(
                "cat /workspace/.git/config 2>&1 | tail -1; echo GIT_DONE", "GIT_DONE"
            )
            observed["net"] = await terminal.run(
                'python3 -c "import socket;s=socket.socket();s.settimeout(3);'
                "print('NET=%d' % s.connect_ex(('1.1.1.1',443)))\"",
                "NET=",
            )
            observed["selinux"] = await terminal.run(
                "echo SEC=$(cat /proc/self/attr/current 2>/dev/null | tr -d '\\0')", "SEC="
            )
            await session.write(b"exit\n")
            await asyncio.wait_for(session.wait_closed(), timeout=30)
        finally:
            await terminal.stop()
        observed["container"] = session.container
        observed["full"] = terminal.text
        return observed

    observed = asyncio.run(scenario())
    text = observed["full"]

    assert "UID=10001" in text, "the interactive process must not be root"
    assert "GID=10001" in text
    # Every capability dropped: the effective set is zero.
    assert "CAPS=CapEff:0000000000000000" in text.replace(" ", ""), text
    assert "NNP=NoNewPrivs:1" in text.replace(" ", ""), text
    # Seccomp mode 2 = filtered.
    assert "SECCOMP=Seccomp:2" in text.replace(" ", ""), text
    assert "Read-only file system" in text, "the root filesystem must be read-only"
    assert "WS_WRITABLE" in text, "the workspace bind mount must stay writable"
    # The .git mask must hide repository control metadata from the sandbox.
    assert "host-only" not in text, "repository metadata leaked into the sandbox"
    # Egress denied: connect_ex returns a non-zero errno rather than 0.
    assert "NET=0" not in text, "the interactive sandbox reached the network"
    assert "NET=" in text
    # SELinux confinement carries an MCS category pair (c<N>,c<M>) when enforcing.
    assert "SEC=" in text

    assert not container_exists(observed["container"])
    # The write the sandbox made is visible on the host, proving the mount was real.
    assert (Path(harness.store.get_workspace(workspace.id).root_path) / "written-by-pty").exists()


@requires_podman
def test_client_disconnect_tears_down_the_container(harness) -> None:
    """A vanished client must never leave a container behind."""

    manager = build_manager(harness)
    workspace = make_workspace(harness)

    async def scenario() -> str:
        session, terminal = await open_terminal(manager, workspace.id)
        assert container_exists(session.container)
        # Start something long-running, then drop the client mid-flight.
        await session.write(b"sleep 600\n")
        await asyncio.sleep(1.0)
        await terminal.stop()
        await manager.close(session.session_id, "client_disconnect")
        return session.container

    name = asyncio.run(scenario())

    assert not container_exists(name)
    kinds = event_kinds(harness, workspace.id)
    assert "execution.cancelled" in kinds
    assert kinds[-1] == "sandbox.destroyed"


@requires_podman
def test_output_byte_ceiling_terminates_the_session(harness) -> None:
    manager = build_manager(
        harness,
        max_output_bytes=256 * 1024,
        max_output_bytes_per_second=64 * 1024 * 1024,
        max_output_burst_bytes=64 * 1024 * 1024,
    )
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            await session.write(b"yes PUNTY_FLOOD\n")
            await asyncio.wait_for(session.wait_closed(), timeout=60)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())

    assert session.reason == "output_limit_exceeded"
    assert session.bytes_out <= 256 * 1024
    assert not container_exists(session.container)
    assert "execution.failed" in event_kinds(harness, workspace.id)


@requires_podman
def test_idle_timeout_expires_the_session(harness) -> None:
    manager = build_manager(harness, idle_timeout_seconds=3)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            await asyncio.wait_for(session.wait_closed(), timeout=60)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())

    assert session.reason == "idle_timeout"
    assert not container_exists(session.container)
    assert "execution.expired" in event_kinds(harness, workspace.id)


@requires_podman
def test_wall_clock_ceiling_expires_a_busy_session(harness) -> None:
    """A session that is never idle is still bounded."""

    manager = build_manager(harness, max_session_seconds=8, idle_timeout_seconds=3600)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            # Continuous output keeps the idle watchdog satisfied throughout.
            await session.write(b"while true; do echo BUSY; sleep 0.2; done\n")
            await asyncio.wait_for(session.wait_closed(), timeout=60)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())

    assert session.reason == "session_timeout"
    assert not container_exists(session.container)
    assert "execution.expired" in event_kinds(harness, workspace.id)


@requires_podman
def test_input_ceiling_terminates_the_session(harness) -> None:
    manager = build_manager(harness, max_input_bytes=2048, max_input_frame_bytes=512)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            with pytest.raises(PtyError) as oversize:
                await session.write(b"a" * 4096)
            assert oversize.value.code == "input_frame_too_large"

            with pytest.raises(PtyError) as exceeded:
                for _ in range(20):
                    await session.write(b"#" * 256)
            assert exceeded.value.code == "input_limit_exceeded"
            await asyncio.wait_for(session.wait_closed(), timeout=30)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())

    assert session.reason == "input_limit_exceeded"
    assert not container_exists(session.container)


@requires_podman
def test_workspace_growth_ceiling_terminates_the_session(harness) -> None:
    manager = build_manager(harness, max_workspace_growth_mb=8, disk_poll_seconds=0.2)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id)
        try:
            # Write in rate-limited 1 MiB steps rather than one 512 MiB burst. A burst
            # completes in roughly the 0.2s poll interval, so the writer could exit
            # before any poll observed the overage and the session closed as "exited"
            # — a ~13% flake. Stepping keeps the session alive well past the 8 MiB
            # ceiling, giving the poller many chances to see it. Bounded at 64 MiB so a
            # genuinely broken ceiling fails by timeout instead of filling the disk.
            await session.write(
                b"for i in $(seq 1 64); do "
                b"dd if=/dev/zero bs=1M count=1 >> /workspace/flood 2>/dev/null; "
                b"sleep 0.05; done\n"
            )
            await asyncio.wait_for(session.wait_closed(), timeout=90)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())

    assert session.reason == "disk_limit_exceeded"
    assert not container_exists(session.container)


@requires_podman
def test_per_workspace_session_limit_is_enforced(harness) -> None:
    manager = build_manager(harness, max_sessions=8, max_sessions_per_workspace=1)
    workspace = make_workspace(harness, "pty-one")

    async def scenario() -> str:
        session = await manager.open(workspace_id=workspace.id)
        try:
            with pytest.raises(PtyError) as error:
                await manager.open(workspace_id=workspace.id)
            assert error.value.code == "workspace_session_limit_reached"
        finally:
            await manager.close_all("server_shutdown")
        return session.container

    name = asyncio.run(scenario())
    assert not container_exists(name)


@requires_podman
def test_global_concurrent_session_limit_is_enforced(harness) -> None:
    manager = build_manager(harness, max_sessions=1, max_sessions_per_workspace=8)
    first_ws = make_workspace(harness, "pty-two")
    second_ws = make_workspace(harness, "pty-three")

    async def scenario() -> str:
        session = await manager.open(workspace_id=first_ws.id)
        try:
            with pytest.raises(PtyError) as error:
                await manager.open(workspace_id=second_ws.id)
            assert error.value.code == "session_limit_reached"
        finally:
            await manager.close_all("server_shutdown")
        return session.container

    name = asyncio.run(scenario())
    assert not container_exists(name)


@requires_podman
def test_read_only_sessions_cannot_write_the_workspace(harness) -> None:
    manager = build_manager(harness)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id, read_only=True)
        try:
            await terminal.run("touch /workspace/nope 2>&1 | tail -1; echo RO_DONE", "RO_DONE")
            assert "Read-only file system" in terminal.text
            await session.write(b"exit\n")
            await asyncio.wait_for(session.wait_closed(), timeout=30)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())
    assert session.access == "ro"
    assert not container_exists(session.container)


@requires_podman
def test_the_posix_shell_option_also_works(harness) -> None:
    """Both offered shells are exercised, so neither is shipped untested."""

    manager = build_manager(harness)
    workspace = make_workspace(harness)

    async def scenario() -> PtySession:
        session, terminal = await open_terminal(manager, workspace.id, shell="sh")
        try:
            await terminal.run("echo POSIX_OK_$((3*3))", "POSIX_OK_9")
            await session.write(b"exit\n")
            await asyncio.wait_for(session.wait_closed(), timeout=30)
        finally:
            await terminal.stop()
        return session

    session = asyncio.run(scenario())
    assert session.shell == "sh"
    assert session.exit_code == 0
    assert not container_exists(session.container)


@requires_podman
def test_close_all_is_safe_to_call_twice(harness) -> None:
    manager = build_manager(harness)
    workspace = make_workspace(harness)

    async def scenario() -> str:
        session = await manager.open(workspace_id=workspace.id)
        await manager.close_all("server_shutdown")
        await manager.close_all("server_shutdown")
        await manager.close(session.session_id, "operator_closed")
        return session.container

    name = asyncio.run(scenario())
    assert not container_exists(name)


def test_no_leftover_ah_containers(preexisting_ah_containers: set[str]) -> None:
    """Nothing this module started may survive it."""

    leaked = ah_containers() - preexisting_ah_containers
    assert leaked == set(), f"interactive sessions leaked containers: {sorted(leaked)}"
