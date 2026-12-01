"""Cursors over ``events.global_sequence`` must respect commit order.

``global_sequence`` is allocated when a row is INSERTed and published when its
transaction COMMITs. On PostgreSQL those orders differ: two overlapping
transactions can take 5 and 6 with 6 committing first. Every consumer in here
used to treat "highest sequence I can see" as a high-water mark and never look
below it again, which silently and permanently drops 5.

These tests reproduce the real interleaving — a second thread holding a genuine
open transaction — rather than simulating it, and they drive the production
entry points (``workspace_event_stream``, ``ReadModelProjector.rebuild``) rather
than the helpers the fixes added.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from punty.api.sse import workspace_event_stream
from punty.events.hub import EventHub
from punty.events.journal import EventJournal
from punty.events.models import EventEnvelope
from punty.events.vocabulary import EventVocabulary
from punty.store.base import OUTBOX_CONSUMER_READ_MODELS, SqlStore
from punty.store.projector import ProjectorLeaseUnavailable, ReadModelProjector
from tests.store_helpers import VOCABULARY_PATH, append, seed_run


class _FakeRequest:
    """The only part of ``Request`` the SSE generators touch."""

    def __init__(self) -> None:
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return self.disconnected


class _StreamState:
    """The only three attributes ``workspace_event_stream`` reads off AppState."""

    def __init__(self, store: SqlStore, journal: EventJournal, hub: EventHub) -> None:
        self.store = store
        self.journal = journal
        self.hub = hub


def _journal_and_hub(store: SqlStore) -> tuple[EventJournal, EventHub]:
    hub = EventHub()
    return EventJournal(store, EventVocabulary(VOCABULARY_PATH), hub), hub


def _decode(chunk: bytes) -> dict[str, Any] | None:
    """Return the JSON payload of an SSE frame, or None for a heartbeat."""

    data = [
        line[len("data: ") :]
        for line in chunk.decode("utf-8").splitlines()
        if line.startswith("data: ")
    ]
    if not data:
        return None
    return dict(json.loads("\n".join(data)))


async def _collect(stream: Any, wanted: int, timeout: float) -> list[dict[str, Any]]:
    """Drain ``stream`` until it has yielded ``wanted`` events or time runs out."""

    collected: list[dict[str, Any]] = []

    async def pump() -> None:
        async for chunk in stream:
            payload = _decode(chunk)
            if payload is not None:
                collected.append(payload)
            if len(collected) >= wanted:
                return

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(pump(), timeout=timeout)
    return collected


class _HeldAppend:
    """Append an event on another thread and hold its transaction open.

    This is the whole point of the fixture: the event's ``global_sequence`` is
    allocated immediately and becomes visible only when ``release()`` is called,
    so a second, later append can commit ahead of it.
    """

    def __init__(self, store: SqlStore, journal: EventJournal, **append_kwargs: Any) -> None:
        self._store = store
        self._journal = journal
        self._kwargs = append_kwargs
        self._allocated = threading.Event()
        self._release = threading.Event()
        self._failure: list[BaseException] = []
        self.envelope: EventEnvelope | None = None
        self._thread = threading.Thread(target=self._run, name="held-append", daemon=True)

    def _run(self) -> None:
        try:
            with self._store.transaction():
                self.envelope = append(self._journal, **self._kwargs)
                self._allocated.set()
                self._release.wait(60)
        except BaseException as error:  # surfaced by the assertion in __exit__
            self._failure.append(error)
            self._allocated.set()

    def __enter__(self) -> _HeldAppend:
        self._thread.start()
        assert self._allocated.wait(30), "the held append never allocated its sequence"
        assert not self._failure, self._failure
        return self

    def release(self) -> None:
        self._release.set()
        self._thread.join(timeout=60)
        assert not self._thread.is_alive(), "the held append never committed"
        assert not self._failure, self._failure

    def __exit__(self, *exc: object) -> None:
        self._release.set()
        self._thread.join(timeout=60)


@pytest.fixture()
def two_runs(pg_store: Any) -> Iterator[tuple[SqlStore, str, str, str]]:
    """One workspace, two runs.

    Two runs matter: ``append_event`` serialises a single run's chain under
    ``pg_advisory_xact_lock``, so within one run allocation order already equals
    commit order. Only ``global_sequence``, which is a bare IDENTITY column with
    no chain lock, can be reordered.
    """

    store: SqlStore = pg_store
    workspace_id, run_a = seed_run(store)
    run_b = store.create_run(workspace_id, "second run", "root-architect", "logical/general", 5.0)
    yield store, workspace_id, run_a, run_b.id


# The invariant that bounds the blast radius --------------------------------------
def test_one_run_cannot_reorder_its_own_appends(
    two_runs: tuple[SqlStore, str, str, str],
) -> None:
    """Why only ``global_sequence`` needs a commit-order horizon.

    ``append_event`` takes ``pg_advisory_xact_lock`` on the chain before it reads
    ``MAX(sequence)`` and holds it until commit, so a second append to the same
    run cannot even begin until the first has committed. Within one run,
    allocation order *is* commit order — which is what makes it correct to leave
    ``run_event_stream``'s cursor, ``rm_run_summary.last_global_sequence`` and
    every other per-run projection guard as plain high-water marks.

    Delete that advisory lock and this test fails; that is the point of it.
    """

    store, workspace_id, run_a, _run_b = two_runs
    journal, _hub = _journal_and_hub(store)
    second: list[EventEnvelope] = []
    failure: list[BaseException] = []

    def append_to_the_same_run() -> None:
        try:
            second.append(
                append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_a)
            )
        except BaseException as error:  # pragma: no cover - asserted below
            failure.append(error)

    with _HeldAppend(
        store, journal, kind="run.created", workspace_id=workspace_id, run_id=run_a
    ) as held:
        contender = threading.Thread(target=append_to_the_same_run, name="same-run-append")
        contender.start()
        contender.join(timeout=0.5)
        assert contender.is_alive(), "the second append did not block on the chain lock"
        held.release()
        contender.join(timeout=30)

    assert not failure, failure
    assert held.envelope is not None
    assert second[0].sequence > held.envelope.sequence
    assert second[0].global_sequence > held.envelope.global_sequence


# The workspace SSE stream --------------------------------------------------------
async def test_workspace_stream_delivers_an_event_that_commits_after_a_higher_sequence(
    two_runs: tuple[SqlStore, str, str, str],
) -> None:
    """The reported defect: the stream's cursor was a high-water mark.

    T1 takes ``global_sequence`` 1 and stays open; T2 takes 2 and commits. A poll
    that sees only 2 and sets its cursor to 2 can never ask for 1 again.
    """

    store, workspace_id, run_a, run_b = two_runs
    journal, hub = _journal_and_hub(store)

    with _HeldAppend(
        store,
        journal,
        kind="approval.requested",
        workspace_id=workspace_id,
        run_id=run_a,
        aggregate_type="approval",
        aggregate_id="approval_late",
        payload={"kind": "tool", "title": "the event that must not be lost"},
    ) as held:
        early = append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_b)
        assert held.envelope is not None
        assert held.envelope.global_sequence < early.global_sequence, (
            "the test did not reproduce the interleaving it needs"
        )

        state = _StreamState(store, journal, hub)
        stream = workspace_event_stream(_FakeRequest(), state, workspace_id, 0, None)  # type: ignore[arg-type]
        collector = asyncio.create_task(_collect(stream, wanted=2, timeout=12.0))

        # Long enough that a high-water-mark cursor has certainly advanced to the
        # later event and closed the gap behind it.
        await asyncio.sleep(0.75)
        await asyncio.to_thread(held.release)
        delivered = await collector

    assert [item["event_id"] for item in delivered] == [
        held.envelope.event_id,
        early.event_id,
    ], "the late-committing event was dropped, or delivered out of sequence order"


async def test_workspace_stream_delivers_uncontended_events_promptly(
    any_store: SqlStore,
) -> None:
    """No concurrency, no hold-back: the stream must not trade latency for safety."""

    store = any_store
    workspace_id, run_id = seed_run(store)
    journal, hub = _journal_and_hub(store)
    first = append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    second = append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)

    state = _StreamState(store, journal, hub)
    stream = workspace_event_stream(_FakeRequest(), state, workspace_id, 0, None)  # type: ignore[arg-type]
    delivered = await _collect(stream, wanted=2, timeout=5.0)

    assert [item["event_id"] for item in delivered] == [first.event_id, second.event_id]


async def test_workspace_stream_resumes_from_a_client_cursor(any_store: SqlStore) -> None:
    """``after_global_sequence`` still means "everything strictly after this"."""

    store = any_store
    workspace_id, run_id = seed_run(store)
    journal, hub = _journal_and_hub(store)
    first = append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    second = append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)

    state = _StreamState(store, journal, hub)
    stream = workspace_event_stream(
        _FakeRequest(),
        state,
        workspace_id,
        first.global_sequence,
        None,  # type: ignore[arg-type]
    )
    delivered = await _collect(stream, wanted=1, timeout=5.0)

    assert [item["event_id"] for item in delivered] == [second.event_id]


# The projection rebuild ----------------------------------------------------------
def test_rebuild_never_publishes_a_delivery_it_did_not_project(
    two_runs: tuple[SqlStore, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``rebuild()`` used to mark everything below its watermark delivered.

    The interleaving is real, not simulated: a second thread holds an open
    transaction whose event already owns the lower ``global_sequence``, and it
    commits *during* the rebuild's paging loop — after the page that would have
    carried it, before the rebuild decides what it has satisfied. The commit is
    driven off the store's own ``read_events_from`` so the moment is exact rather
    than raced; everything the projector does is its production code path.

    Afterwards a plain ``drain()`` — the live projector's own path — must still
    recover the event.
    """

    store, workspace_id, run_a, run_b = two_runs
    journal, _hub = _journal_and_hub(store)
    projector = ReadModelProjector(store)
    projector.ensure_registered()

    with _HeldAppend(
        store,
        journal,
        kind="approval.requested",
        workspace_id=workspace_id,
        run_id=run_a,
        aggregate_type="approval",
        aggregate_id="approval_late",
        payload={"kind": "tool", "title": "the event that must not be lost"},
    ) as held:
        early = append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_b)
        assert held.envelope is not None
        assert held.envelope.global_sequence < early.global_sequence, (
            "the test did not reproduce the interleaving it needs"
        )

        read_events_from = store.read_events_from
        pages: list[int] = []

        def paged_read(after_global_sequence: int = 0, limit: int = 1000) -> Any:
            page = read_events_from(after_global_sequence, limit)
            pages.append(after_global_sequence)
            if len(pages) == 1:
                # The rebuild has now passed the sequence below; let it commit.
                held.release()
            return page

        monkeypatch.setattr(store, "read_events_from", paged_read)
        assert projector.rebuild() >= 1
        assert len(pages) >= 2, "the rebuild never paged past the first batch"

    monkeypatch.undo()
    projector.drain()

    projected = {row["event_id"] for row in projector.transcript(run_a)}
    assert held.envelope.event_id in projected, (
        "the event is in the canonical journal but never reached rm_transcript"
    )
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0


def test_rebuild_refuses_while_another_projector_holds_the_consumer_lease(
    any_store: SqlStore,
) -> None:
    """A rebuild deletes every projection row; it must not race the live projector."""

    store = any_store
    workspace_id, run_id = seed_run(store)
    journal, _hub = _journal_and_hub(store)
    append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)

    live = ReadModelProjector(store, owner="live-projector")
    assert live.drain() == 1

    operator = ReadModelProjector(store, owner="operator-rebuild")
    with pytest.raises(ProjectorLeaseUnavailable):
        operator.rebuild()

    # The projections the live projector built are untouched by the refusal.
    assert len(live.transcript(run_id)) == 1

    store.release_consumer_lease(live.name, live.owner)
    assert operator.rebuild() == 1


def test_redelivery_does_not_double_count_the_cost_ledger(any_store: SqlStore) -> None:
    """``rm_cost_ledger`` is a pure accumulator, so it must accumulate once.

    ``requeue_outbox()`` is the documented full-replay path; before the fix it
    doubled every recorded token count and dollar while ``rm_run_summary`` — which
    is guarded — kept the correct figure, so the two read models disagreed about
    spend.
    """

    store = any_store
    workspace_id, run_id = seed_run(store)
    journal, _hub = _journal_and_hub(store)
    append(
        journal,
        kind="model.usage_recorded",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="model_request",
        aggregate_id="modelreq_1",
        payload={
            "input_tokens": 120,
            "output_tokens": 40,
            "total_tokens": 160,
            "estimated_cost_usd": 0.0025,
        },
    )
    projector = ReadModelProjector(store)
    projector.drain()
    before = projector.cost(run_id)
    assert before is not None
    assert before["model_calls"] == 1

    assert store.requeue_outbox() == 1
    assert projector.drain() == 1

    after = projector.cost(run_id)
    assert after is not None
    assert after["model_calls"] == 1
    assert after["input_tokens"] == 120
    assert after["output_tokens"] == 40
    assert round(float(after["cost_usd"]), 6) == 0.0025
    summary = projector.run_summary(run_id)
    assert summary is not None
    assert round(float(summary["cost_usd"]), 6) == round(float(after["cost_usd"]), 6)
