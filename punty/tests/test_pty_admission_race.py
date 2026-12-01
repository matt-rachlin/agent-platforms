"""The PTY concurrency ceilings must bind against concurrent handshakes.

``PtySessionManager.open`` counted ``self._sessions``, decided the session was
admissible, and only registered it several ``await``s later. Commit 2c81f49 put
two of those awaits there (``offload(self.store.get_run, ...)`` and
``offload(self.store.get_agent_instance, ...)``), so between the count and the
registration the coroutine yields the event loop. Two WebSocket handshakes that
arrive together therefore both count the same empty dictionary, both pass, and
both go on to plan and start a rootless container -- each carrying its own
``memory_mb`` / ``pids`` / ``cpu`` budget. The number ``limits_view()`` reports
to the UI and ``health()`` reports to the operator stops being a bound.

**How the interleaving is made deterministic.** Not by sleeping and hoping. The
store read that ``open`` offloads is a plain synchronous function, so the test
replaces ``get_run`` with one that blocks on a ``threading.Event``. The first
``open`` then parks *inside* the offloaded call -- which is exactly the yield
point the defect depends on -- and stays parked until the test releases it. The
second ``open`` is started only once the first is known to be parked, so it runs
against precisely the state the race produces. There is no timing assumption in
either direction.

**What is real and what is stubbed.** The manager, its admission logic, the
authority read and the envelope construction are the shipped code. The container
backend is a ``PodmanExecutor(enabled=False)``, whose ``plan_container`` refuses
with ``EnvelopeRejected`` before touching the host -- the same stand-in
``test_disabled_backend_refuses_before_touching_the_host`` already uses. That
refusal is *downstream* of admission, so counting how many times the backend was
asked to plan a container measures exactly how many callers admission let
through.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from punty.execution.backends.podman import PodmanExecutor
from punty.execution.pty import PtyError, PtyLimits, PtySessionManager

#: Long enough that a genuine deadlock fails the test instead of hanging CI, short
#: enough to notice. Nothing in the test *waits out* this budget on the happy path.
GATE_TIMEOUT_S = 30.0


@pytest.fixture()
def pty_state(harness_env: Path):
    from punty.api.app import build_state

    return build_state()


class CountingBackend(PodmanExecutor):
    """A disabled Podman backend that records how often it was asked to plan."""

    def __init__(self) -> None:
        super().__init__(enabled=False, image="localhost/punty-worker:dev")
        self.plans = 0

    def plan_container(self, envelope, *, tty: bool = False):  # type: ignore[no-untyped-def]
        self.plans += 1
        return super().plan_container(envelope, tty=tty)


def _manager(state, backend: CountingBackend, **limits) -> PtySessionManager:
    return PtySessionManager(
        store=state.store,
        journal=state.journal,
        backend=backend,
        authorize_workspace_root=state.workspace.authorize_workspace_root,
        limits=PtyLimits(**limits),
    )


def _workspace(state, name: str):
    root = state.settings.workspace_root / name
    root.mkdir(parents=True, exist_ok=True)
    return state.store.create_workspace(name=name, root_path=str(root))


class _ParkedRead:
    """Replaces ``store.get_run`` so the first caller parks inside the offload."""

    def __init__(self, original) -> None:  # type: ignore[no-untyped-def]
        self._original = original
        self.entered = threading.Event()
        self.release = threading.Event()
        self._first = True

    def __call__(self, run_id: str):  # type: ignore[no-untyped-def]
        if self._first:
            self._first = False
            self.entered.set()
            if not self.release.wait(GATE_TIMEOUT_S):  # pragma: no cover - deadlock guard
                raise AssertionError("the parked store read was never released")
        return self._original(run_id)


async def _await_flag(flag: threading.Event) -> None:
    """Wait for a threading.Event from the loop without blocking it."""

    if not await asyncio.to_thread(flag.wait, GATE_TIMEOUT_S):  # pragma: no cover
        raise AssertionError("the first open never reached its offloaded store read")


def test_global_session_ceiling_binds_against_a_concurrent_open(pty_state) -> None:
    backend = CountingBackend()
    manager = _manager(pty_state, backend, max_sessions=1, max_sessions_per_workspace=8)
    workspace = _workspace(pty_state, "pty-race-global")
    run = pty_state.store.create_run(workspace.id, "race", "root", "balanced", 1.0)
    parked = _ParkedRead(pty_state.store.get_run)
    pty_state.store.get_run = parked  # type: ignore[method-assign]

    async def scenario() -> BaseException | None:
        first = asyncio.create_task(manager.open(workspace_id=workspace.id, run_id=run.id))
        # The first caller is now inside the offloaded read, i.e. past admission and
        # not yet registered -- the exact window the defect lives in.
        await _await_flag(parked.entered)
        second = asyncio.create_task(manager.open(workspace_id=workspace.id, run_id=run.id))
        # Let the second caller run to its own first suspension before releasing the
        # first, so it decides admission against the windowed state.
        for _ in range(20):
            await asyncio.sleep(0)
        parked.release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        return results[1] if isinstance(results[1], BaseException) else None

    outcome = asyncio.run(scenario())

    assert isinstance(outcome, PtyError)
    assert outcome.code == "session_limit_reached"
    # Admission let exactly one caller reach the container planner. Before the fix
    # this is 2: both callers passed the ceiling and both planned a container.
    assert backend.plans == 1


def test_per_workspace_ceiling_binds_against_a_concurrent_open(pty_state) -> None:
    backend = CountingBackend()
    manager = _manager(pty_state, backend, max_sessions=8, max_sessions_per_workspace=1)
    workspace = _workspace(pty_state, "pty-race-workspace")
    run = pty_state.store.create_run(workspace.id, "race", "root", "balanced", 1.0)
    parked = _ParkedRead(pty_state.store.get_run)
    pty_state.store.get_run = parked  # type: ignore[method-assign]

    async def scenario() -> BaseException | None:
        first = asyncio.create_task(manager.open(workspace_id=workspace.id, run_id=run.id))
        await _await_flag(parked.entered)
        second = asyncio.create_task(manager.open(workspace_id=workspace.id, run_id=run.id))
        for _ in range(20):
            await asyncio.sleep(0)
        parked.release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        return results[1] if isinstance(results[1], BaseException) else None

    outcome = asyncio.run(scenario())

    assert isinstance(outcome, PtyError)
    assert outcome.code == "workspace_session_limit_reached"
    assert backend.plans == 1


def test_a_refused_open_hands_its_slot_back(pty_state) -> None:
    """A reserved slot that never became a session must not leak.

    Reserving before the awaited work is only safe if every failure path releases
    it. ``plan_container`` refusing is the failure the disabled backend produces;
    if the slot leaked, the ceiling would ratchet down to zero after
    ``max_sessions`` refusals and the manager would refuse every later session.
    """

    backend = CountingBackend()
    manager = _manager(pty_state, backend, max_sessions=1, max_sessions_per_workspace=1)
    workspace = _workspace(pty_state, "pty-race-release")

    async def scenario() -> list[str]:
        codes: list[str] = []
        for _ in range(3):
            with pytest.raises(PtyError) as error:
                await manager.open(workspace_id=workspace.id)
            codes.append(error.value.code)
        return codes

    codes = asyncio.run(scenario())

    # Every attempt reached (and was refused by) the backend. A leaked reservation
    # would turn attempts 2 and 3 into "session_limit_reached" instead.
    assert codes == ["backend_disabled"] * 3
    assert backend.plans == 3


def test_open_is_still_refused_when_sessions_are_disabled(pty_state) -> None:
    """The cheap refusals stay ahead of any slot being taken."""

    backend = CountingBackend()
    manager = _manager(pty_state, backend, max_sessions=0)
    workspace = _workspace(pty_state, "pty-race-disabled")

    async def scenario() -> str:
        with pytest.raises(PtyError) as error:
            await manager.open(workspace_id=workspace.id)
        return error.value.code

    assert asyncio.run(scenario()) == "pty_disabled"
    assert backend.plans == 0
    assert manager._reservations == {}


def test_a_reserved_slot_is_visible_to_health_only_as_a_session(pty_state) -> None:
    """``_reservations`` is admission bookkeeping, not an operator-facing count.

    ``health()`` reports live sessions. A reservation that leaked into that number
    would show phantom sessions to the operator; one that leaked into
    ``_sessions`` would show a session with no container behind it.
    """

    backend = CountingBackend()
    manager = _manager(pty_state, backend, max_sessions=1)
    workspace = _workspace(pty_state, "pty-race-health")

    async def scenario() -> dict:
        with pytest.raises(PtyError):
            await manager.open(workspace_id=workspace.id)
        return await manager.health()

    report = asyncio.run(scenario())
    assert report["active_sessions"] == 0
    assert manager._reservations == {}
    assert manager.list() == []
