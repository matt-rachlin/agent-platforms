"""A stalled workspace stream must back off, not settle into a 20 Hz poll.

``workspace_event_stream`` withholds a page whenever an event above its cursor is
visible but a lower ``global_sequence`` might still commit -- the anti-gap rule in
``punty.store.visibility``. It then re-polls. Two immediate retries are right,
because settling a high-water mark usually needs one further snapshot. What
followed was a flat 50 ms wait *forever*: twenty polls a second, per stalled
stream, each one two round trips (refresh the horizon, then read) through a store
executor sized to the connection pool -- ten threads.

The stall is not per-client either. A writer holding a transaction open stalls
every stream watching that workspace simultaneously, so a handful of open browser
tabs is enough to spend the whole pool re-asking a question whose answer cannot
change until that writer commits, starving every other request on the service.

The delays are asserted through the generator itself: the reader is stubbed (it is
not what is under test and has its own suite), ``asyncio.sleep`` is replaced by a
recorder, and the resulting schedule is compared against the contract.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from punty.api import sse
from punty.store.visibility import SettledPage


class _Request:
    async def is_disconnected(self) -> bool:
        return False


class _Hub:
    async def wait_workspace(self, workspace_id: str, cursor: int, timeout: float) -> bool:
        return False


class _AppState:
    def __init__(self) -> None:
        self.store = object()
        self.journal = object()
        self.hub = _Hub()


class _Reader:
    """Yields a fixed script of pages, then refuses to be asked again."""

    def __init__(self, pages: list[SettledPage]) -> None:
        self._pages = list(pages)
        self.cursor = 0
        self.polls = 0

    def next_page(self, limit: int) -> SettledPage:
        self.polls += 1
        if not self._pages:
            raise _StreamExhausted
        return self._pages.pop(0)


class _StreamExhausted(RuntimeError):
    """Ends the generator once its scripted pages have been consumed."""


async def _delays_for(
    monkeypatch: pytest.MonkeyPatch, pages: list[SettledPage]
) -> tuple[list[float], _Reader]:
    reader = _Reader(pages)
    monkeypatch.setattr(sse, "SettledEventReader", lambda *a, **k: reader)

    recorded: list[float] = []
    real_sleep = asyncio.sleep

    async def record(delay: float, *args: Any, **kwargs: Any) -> Any:
        recorded.append(delay)
        return await real_sleep(0)

    monkeypatch.setattr(sse.asyncio, "sleep", record)

    stream = sse.workspace_event_stream(
        _Request(),  # type: ignore[arg-type]
        _AppState(),  # type: ignore[arg-type]
        "ws_1",
        0,
        None,
    )
    with pytest.raises(_StreamExhausted):
        async for _ in stream:
            pass
    return recorded, reader


def _withheld(count: int) -> list[SettledPage]:
    return [SettledPage(events=[], withheld=True) for _ in range(count)]


@pytest.mark.asyncio
async def test_a_persistent_stall_backs_off_to_a_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two immediate retries, then doubling, then a hard ceiling -- never 20 Hz."""

    delays, _ = await _delays_for(monkeypatch, _withheld(12))

    assert delays[:2] == [0.0, 0.0], "the cheap retries that settle an ordinary mark are gone"
    assert delays[2:8] == [0.05, 0.1, 0.2, 0.4, 0.8, 1.0]
    assert all(delay == sse._WITHHELD_RETRY_CEILING_SECONDS for delay in delays[7:])
    assert max(delays) <= sse._WITHHELD_RETRY_CEILING_SECONDS


@pytest.mark.asyncio
async def test_a_long_stall_costs_one_poll_per_second_not_twenty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The property that matters, stated as a rate rather than as a schedule.

    Counted over the same wall-clock span the old flat 50 ms would have covered:
    each poll is two database round trips, so this is a 20x reduction in load from
    a single stalled stream.
    """

    delays, reader = await _delays_for(monkeypatch, _withheld(40))

    span = sum(delays)
    assert span > 30.0, "the scripted stall is too short to describe a steady state"
    assert reader.polls / span < 2.0, (
        f"{reader.polls} polls over {span:.1f}s is still a hot loop on the store"
    )


@pytest.mark.asyncio
async def test_a_page_that_settles_resets_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later, unrelated stall must not inherit a wait earned by an earlier one.

    Otherwise one slow writer permanently degrades the stream's latency for every
    event after it.
    """

    pages = [
        *_withheld(6),
        SettledPage(events=[], withheld=False),  # the horizon caught up
        *_withheld(3),
    ]
    delays, _ = await _delays_for(monkeypatch, pages)

    assert delays[:6] == [0.0, 0.0, 0.05, 0.1, 0.2, 0.4]
    # Index 6 is the `await asyncio.sleep(0)` at the tail of the idle branch.
    assert delays[6] == 0.0
    assert delays[7:] == [0.0, 0.0, 0.05], "the second stall started already backed off"
