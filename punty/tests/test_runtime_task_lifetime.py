"""Run work must survive garbage collection and be drained at shutdown.

asyncio keeps only a weak reference to a running task. Before these guarantees
existed, ``submit_message`` and ``submit_approval_result`` discarded the task they
created, so a run could be collected mid-execution — leaving it ``running`` in the
journal with no terminal event — and shutdown abandoned whatever was still live.
"""

from __future__ import annotations

import asyncio
import gc

import pytest

from punty.runtime.demo import DemoRuntime
from punty.runtime.graph_runtime import LangGraphRuntime as GraphRuntime


class _Recorder:
    """Minimal stand-in for the parts of a runtime the registry touches."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.finished = False

    async def work(self, hold: asyncio.Event) -> None:
        self.started.set()
        await hold.wait()
        self.finished = True


class _Checkpoints:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _bare(cls: type) -> object:
    """Build only the task-registry surface, without the full dependency graph."""

    runtime = object.__new__(cls)
    runtime._inflight = set()
    runtime._closing = False
    if cls is GraphRuntime:
        # close() legitimately flushes checkpoints after draining; the drain must
        # not be able to skip that, so the stub records it.
        runtime.checkpoints = _Checkpoints()
    return runtime


@pytest.mark.parametrize("cls", [GraphRuntime, DemoRuntime])
def test_spawned_run_work_survives_garbage_collection(cls: type) -> None:
    async def scenario() -> None:
        runtime = _bare(cls)
        recorder = _Recorder()
        hold = asyncio.Event()

        cls._spawn(runtime, recorder.work(hold), name="run-under-gc")
        await recorder.started.wait()

        # The caller keeps no reference of its own. An unreferenced task is exactly
        # what CPython is free to collect here.
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)

        assert runtime._inflight, "in-flight run work was dropped by the registry"
        hold.set()
        await asyncio.gather(*tuple(runtime._inflight))
        assert recorder.finished is True

    asyncio.run(scenario())


@pytest.mark.parametrize("cls", [GraphRuntime, DemoRuntime])
def test_close_cancels_work_that_outlives_the_drain(cls: type) -> None:
    async def scenario() -> None:
        runtime = _bare(cls)
        recorder = _Recorder()
        never = asyncio.Event()

        cls._spawn(runtime, recorder.work(never), name="run-that-hangs")
        await recorder.started.wait()

        await cls.close(runtime, drain_timeout_seconds=0.05)

        assert not runtime._inflight, "close() left run work in flight"
        assert recorder.finished is False, "hung work reported completion"
        if cls is GraphRuntime:
            assert runtime.checkpoints.closed is True, "drain skipped the checkpoint flush"

    asyncio.run(scenario())


@pytest.mark.parametrize("cls", [GraphRuntime, DemoRuntime])
def test_close_refuses_new_work(cls: type) -> None:
    async def scenario() -> None:
        runtime = _bare(cls)
        await cls.close(runtime, drain_timeout_seconds=0.0)
        coroutine = _Recorder().work(asyncio.Event())
        with pytest.raises(RuntimeError, match="shutting down"):
            cls._spawn(runtime, coroutine, name="after-close")
        coroutine.close()

    asyncio.run(scenario())


def test_graph_runtime_releases_per_run_state() -> None:
    """Per-run maps are keyed by unbounded input and must not grow forever."""

    runtime = object.__new__(GraphRuntime)
    runtime._locks = {"run-1": asyncio.Lock()}
    runtime._tokens = {"run-1": object()}
    runtime._plan_cache = {"run-1": [{"step": 1}]}
    runtime._approval_cache = {"run-1": object()}
    runtime._reasoning_cache = {"run-1": None}

    GraphRuntime._release_run_state(runtime, "run-1")

    assert runtime._locks == {}
    assert runtime._tokens == {}
    assert runtime._plan_cache == {}
    assert runtime._approval_cache == {}
    assert runtime._reasoning_cache == {}


def test_turn_event_id_cache_is_bounded() -> None:
    runtime = object.__new__(GraphRuntime)
    runtime._turn_event_ids = {}

    overflow = GraphRuntime._MAX_TURN_EVENT_IDS + 250
    for index in range(overflow):
        GraphRuntime._remember_turn_event_id(runtime, f"turn-{index}", f"evt-{index}")

    assert len(runtime._turn_event_ids) == GraphRuntime._MAX_TURN_EVENT_IDS
    # The newest write always survives; the journal backfills anything evicted.
    assert runtime._turn_event_ids[f"turn-{overflow - 1}"] == f"evt-{overflow - 1}"
