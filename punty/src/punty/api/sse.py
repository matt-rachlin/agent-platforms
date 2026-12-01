from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import Request

from punty.app_state import AppState
from punty.events.models import EventEnvelope
from punty.store.executor import offload
from punty.store.visibility import SettledEventReader

#: How long to wait before re-polling a stream that is holding a page back. The
#: first couple of re-polls are immediate: settling a high-water mark takes one
#: further snapshot, which in an uncontended database is already satisfied, so
#: yielding to the loop is enough. Only a genuinely long-running writer reaches
#: the sleep, and then a small delay is preferable to spinning on the database.
_WITHHELD_FAST_RETRIES = 2
_WITHHELD_RETRY_SECONDS = 0.05

#: ...and then back off, because a flat 50 ms is 20 polls per second *per stalled
#: stream*, each one two round trips (the horizon refresh, then the read) through
#: a store executor sized to the connection pool -- ten threads. A writer holding
#: a transaction open stalls every stream watching that workspace at once, so a
#: handful of open browser tabs is enough to spend the whole pool on re-asking a
#: question whose answer cannot change until that writer commits. The wait doubles
#: to a ceiling instead, which turns the steady state into one poll per second per
#: stream. The ceiling is what bounds the cost; the price is up to that much extra
#: latency on the held-back events, which the stream is already delaying anyway.
_WITHHELD_RETRY_CEILING_SECONDS = 1.0
_WITHHELD_BACKOFF_FACTOR = 2.0


def _withheld_delay(withheld_polls: int) -> float:
    """Seconds to wait before the ``withheld_polls``-th consecutive re-poll."""

    if withheld_polls <= _WITHHELD_FAST_RETRIES:
        return 0.0
    backoff = _WITHHELD_RETRY_SECONDS * (
        _WITHHELD_BACKOFF_FACTOR ** (withheld_polls - _WITHHELD_FAST_RETRIES - 1)
    )
    return min(backoff, _WITHHELD_RETRY_CEILING_SECONDS)


def encode_sse(
    *, data: dict[str, object], event: str | None = None, event_id: str | None = None
) -> bytes:
    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    if event:
        lines.append(f"event: {event}")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for line in payload.splitlines() or [""]:
        lines.append(f"data: {line}")
    lines.append("")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


async def run_event_stream(
    request: Request,
    app_state: AppState,
    run_id: str,
    after_sequence: int,
    kinds: set[str] | None,
) -> AsyncIterator[bytes]:
    # The per-run ``sequence`` needs no commit-order horizon: ``append_event``
    # holds ``pg_advisory_xact_lock`` on the chain from before it reads
    # ``MAX(sequence)`` until it commits, so a run's numbers are allocated and
    # published in the same order. ``global_sequence``, which the workspace
    # stream below uses, has no such lock — see punty.store.visibility.
    cursor = after_sequence
    while True:
        if await request.is_disconnected():
            return
        # Offloaded: this poll runs once per wake-up per connected stream, so on the
        # event loop it multiplied every client's query latency into every other
        # client's — and into every unrelated request sharing the loop.
        events = await offload(
            app_state.journal.list, run_id, after_sequence=cursor, kinds=kinds, limit=250
        )
        if events:
            for event in events:
                cursor = event.sequence
                yield encode_sse(data=event.model_dump(mode="json"), event_id=event.event_id)
            continue
        woke = await app_state.hub.wait(run_id, cursor, timeout=12.0)
        if not woke:
            yield b": heartbeat\n\n"
        await asyncio.sleep(0)


async def workspace_event_stream(
    request: Request,
    app_state: AppState,
    workspace_id: str,
    after_global_sequence: int,
    kinds: set[str] | None,
) -> AsyncIterator[bytes]:
    """Stream every workspace event, including runless subsystem lifecycle events.

    The cursor is deliberately *not* a high-water mark over ``global_sequence``.
    That number is allocated at INSERT and published at COMMIT, so two overlapping
    appends in one workspace can take 5 and 6 with 6 committing first; a cursor
    that jumped to 6 would never ask for 5 again and the client would lose a
    canonical event — an ``approval.requested`` the operator UI then never shows —
    with nothing logged and the journal's own chain still verifying.
    :class:`SettledEventReader` advances only over sequences that can no longer
    gain a predecessor, so a late commit is delivered late rather than never.
    """

    def read(after: int, limit: int) -> list[EventEnvelope]:
        return app_state.journal.list_workspace(
            workspace_id, after_global_sequence=after, kinds=kinds, limit=limit
        )

    def build_reader() -> SettledEventReader:
        # Offloaded because constructing the reader asks the adapter what
        # visibility guarantees it can give, and that question is a query.
        return SettledEventReader(
            app_state.store,
            read,
            start=after_global_sequence,
            label=f"workspace {workspace_id} event stream",
        )

    reader = await offload(build_reader)
    withheld_polls = 0
    while True:
        if await request.is_disconnected():
            return
        page = await offload(reader.next_page, 250)
        for event in page.events:
            yield encode_sse(
                data=event.model_dump(mode="json"),
                event_id=event.event_id,
            )
        if page.withheld:
            withheld_polls += 1
            await asyncio.sleep(_withheld_delay(withheld_polls))
            continue
        # Any page that is not withheld means the horizon caught up, so the next
        # stall starts from the fast retries again rather than inheriting a wait
        # earned by an unrelated writer.
        withheld_polls = 0
        if page.events:
            continue
        woke = await app_state.hub.wait_workspace(
            workspace_id,
            reader.cursor,
            timeout=12.0,
        )
        if not woke:
            yield b": heartbeat\n\n"
        await asyncio.sleep(0)
