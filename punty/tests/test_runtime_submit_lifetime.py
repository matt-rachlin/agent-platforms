"""Run work submitted through the control-plane entry points must be held.

C2: ``asyncio`` keeps only a weak reference to a running task, so background run
work that nobody holds can be collected mid-execution — for this runtime that
means a run stranded in ``running`` with no terminal event. The fix routes
``submit_message`` and ``submit_approval_result`` through ``_spawn``, which keeps
a strong reference and is also what makes shutdown able to drain.

The fix had tests, but they called ``cls._spawn(runtime, ...)`` and
``GraphRuntime._release_run_state(runtime, ...)`` directly on a bare
``object.__new__(cls)`` instance. That tests the mechanism, not the wiring: revert
either entry point to a bare ``asyncio.create_task(...)`` — the original defect,
verbatim — and every one of those tests stays green, because none of them calls
an entry point. That is the M3 shape: a correct helper that nothing calls.

So these drive the four real entry points and assert the consequences that only
routing through the registry can produce.
"""

from __future__ import annotations

import asyncio
import gc
from types import SimpleNamespace

import pytest

RUNTIMES = ["demo", "langgraph"]


def _build(kind: str, monkeypatch: pytest.MonkeyPatch):
    if kind == "langgraph":
        pytest.importorskip("langgraph", reason="requires the 'agents' optional dependency group")
    monkeypatch.setenv("PUNTY_RUNTIME", kind)
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    state = build_state()
    return state.runtime


class _Work:
    """A coroutine the test can hold open, then observe the fate of."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def run(self, *args: object, **kwargs: object) -> None:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def _submit_message(runtime, work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "process_message", work.run)
    runtime.submit_message("run_lifetime", "do the thing")


async def _submit_approval_result(runtime, work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        runtime.store,
        "get_approval",
        lambda approval_id: SimpleNamespace(id=approval_id, run_id="run_lifetime"),
    )
    monkeypatch.setattr(runtime, "resume_after_approval", work.run)
    runtime.submit_approval_result("appr_lifetime")


ENTRY_POINTS = {
    "submit_message": _submit_message,
    "submit_approval_result": _submit_approval_result,
}


@pytest.mark.parametrize("runtime_kind", RUNTIMES)
@pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
async def test_entry_points_register_their_run_work_for_shutdown(
    runtime_kind: str, entry_point: str, harness_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _build(runtime_kind, monkeypatch)
    work = _Work()
    assert not runtime._inflight, "the runtime started with work already registered"

    try:
        await ENTRY_POINTS[entry_point](runtime, work, monkeypatch)
        await asyncio.wait_for(work.started.wait(), 5.0)

        registered = set(runtime._inflight)
        assert registered, (
            f"{entry_point} started run work that the runtime does not hold. asyncio "
            "keeps only a weak reference to a running task, so this work can be "
            "collected mid-run — leaving the run in `running` with no terminal event "
            "— and shutdown cannot drain it"
        )

        # Nothing else in the process refers to it, which is precisely the condition
        # the collector acts on.
        gc.collect()
        assert set(runtime._inflight) == registered, "the run work was collected"

        # Shutdown reaches it: the drain expires, the task is cancelled, and the
        # coroutine observes the cancellation rather than being abandoned at exit.
        await asyncio.wait_for(runtime.close(drain_timeout_seconds=0.05), 30.0)
        assert work.cancelled, "shutdown did not reach the work it was supposed to drain"
        assert all(task.done() for task in registered)
    finally:
        work.release.set()


# The refusal is raised by _spawn, which runs after the entry point has already
# built the coroutine it was going to run — so Python reports that coroutine as
# never awaited. That is the correct outcome (the work must not start), not a leak.
@pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")
@pytest.mark.parametrize("runtime_kind", RUNTIMES)
@pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
async def test_entry_points_refuse_new_run_work_once_shutdown_has_started(
    runtime_kind: str, entry_point: str, harness_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal lives in ``_spawn``, so an entry point that bypasses it loses it.

    Work admitted after ``close`` has begun is work no drain will wait for.
    """

    runtime = _build(runtime_kind, monkeypatch)
    await runtime.close(drain_timeout_seconds=0.05)

    work = _Work()
    with pytest.raises(RuntimeError, match="shut(ting)? down"):
        await ENTRY_POINTS[entry_point](runtime, work, monkeypatch)
    assert not work.started.is_set(), "the run work started during shutdown"
