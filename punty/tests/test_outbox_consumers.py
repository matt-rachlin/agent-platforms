"""Independent progress for every outbox consumer.

The defect these tests exist for: the NATS relay and the read-model projector both
claimed pending rows through the single ``event_outbox.state`` column. Whichever
process claimed a row first consumed it and the other never saw that event. In the
live deployment the relay won every race, so all five read models were permanently
empty while the journal held more than a thousand events.

No unit test could see it, because no test ever ran the two consumers against the
same store at the same time. So the headline test here does exactly that: the real
relay loop and the real projector loop, one store, running concurrently, and both
must observe every event exactly once.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from punty.integrations.nats import NatsOutboxRelay
from punty.store.base import (
    OUTBOX_CONSUMER_NATS_RELAY,
    OUTBOX_CONSUMER_READ_MODELS,
    OUTBOX_PENDING,
    OUTBOX_PUBLISHED,
    SqlStore,
)
from punty.store.projector import ReadModelProjector, ReadModelProjectorService
from tests.store_helpers import append, journal_for, seed_run

KINDS = (
    "run.created",
    "run.started",
    "agent.instance_created",
    "task.created",
    "model.request_completed",
    "task.completed",
    "run.completed",
)


class FakeJetStream:
    """Stand-in for JetStream that records what the relay published."""

    def __init__(self, fail_on: set[str] | None = None) -> None:
        self.published: list[tuple[str, dict[str, Any], str]] = []
        self.fail_on = fail_on or set()
        self.failures = 0

    async def publish(
        self, subject: str, payload: bytes, headers: dict[str, str] | None = None
    ) -> None:
        envelope = json.loads(payload.decode())
        if envelope["event_id"] in self.fail_on:
            self.failures += 1
            raise RuntimeError("jetstream refused the message")
        assert headers is not None
        self.published.append((subject, envelope, headers["Nats-Msg-Id"]))

    @property
    def event_ids(self) -> list[str]:
        return [envelope["event_id"] for _subject, envelope, _msg_id in self.published]


def _seed_events(store: SqlStore, count: int = 21) -> tuple[str, list[str]]:
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    event_ids: list[str] = []
    for index in range(count):
        kind = KINDS[index % len(KINDS)]
        task_id = f"task_{index:026d}" if kind.startswith("task.") else None
        event = append(
            journal,
            kind=kind,
            workspace_id=workspace_id,
            run_id=run_id,
            task_id=task_id,
            aggregate_type="task" if task_id else "run",
            aggregate_id=task_id or run_id,
            payload={"title": f"event {index}"},
        )
        event_ids.append(event.event_id)
    return run_id, event_ids


async def _wait_until(predicate: Any, timeout: float = 15.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await asyncio.to_thread(predicate):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("consumers did not finish in time")


# The headline ---------------------------------------------------------------------
async def test_the_relay_and_the_projector_both_see_every_event(any_store: SqlStore) -> None:
    """Real contention: both loops, one store, concurrently."""
    store = any_store
    run_id, event_ids = _seed_events(store, 21)

    jetstream = FakeJetStream()
    relay = NatsOutboxRelay(store, url=None, poll_seconds=0.01, jetstream=jetstream)
    projector = ReadModelProjectorService(store, poll_seconds=0.01, batch_size=4)
    await relay.start()
    await projector.start()
    try:
        await _wait_until(
            lambda: (
                store.count_consumer_pending(OUTBOX_CONSUMER_NATS_RELAY) == 0
                and store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0
            )
        )
    finally:
        await projector.close()
        await relay.close()

    # Every event reached NATS exactly once...
    assert sorted(jetstream.event_ids) == sorted(event_ids)
    assert len(jetstream.event_ids) == len(set(jetstream.event_ids))
    # ...and the read models saw the same events, not the leftovers.
    transcript = ReadModelProjector(store).transcript(run_id, limit=1000)
    assert [row["event_id"] for row in transcript] == event_ids
    summary = ReadModelProjector(store).run_summary(run_id)
    assert summary is not None
    assert summary["event_count"] == len(event_ids)


async def test_neither_consumer_can_starve_the_other_while_events_keep_arriving(
    any_store: SqlStore,
) -> None:
    """Appends continue while both consumers run; nobody loses an event."""
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    jetstream = FakeJetStream()
    relay = NatsOutboxRelay(store, url=None, poll_seconds=0.01, jetstream=jetstream)
    projector = ReadModelProjectorService(store, poll_seconds=0.01, batch_size=3)
    await relay.start()
    await projector.start()

    expected: list[str] = []
    try:
        for index in range(24):
            event = await asyncio.to_thread(
                append,
                journal,
                kind=KINDS[index % len(KINDS)],
                workspace_id=workspace_id,
                run_id=run_id,
                payload={"title": f"streamed {index}"},
            )
            expected.append(event.event_id)
            await asyncio.sleep(0.01)
        await _wait_until(
            lambda: (
                store.count_consumer_pending(OUTBOX_CONSUMER_NATS_RELAY) == 0
                and store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0
            )
        )
    finally:
        await projector.close()
        await relay.close()

    assert sorted(jetstream.event_ids) == sorted(expected)
    transcript = ReadModelProjector(store).transcript(run_id, limit=1000)
    assert [row["event_id"] for row in transcript] == expected


async def test_a_failing_relay_publish_does_not_hold_up_the_projector(
    any_store: SqlStore,
) -> None:
    """One consumer's failure is its own: the other keeps its own progress."""
    store = any_store
    run_id, event_ids = _seed_events(store, 9)
    poisoned = event_ids[4]

    jetstream = FakeJetStream(fail_on={poisoned})
    relay = NatsOutboxRelay(store, url=None, poll_seconds=0.01, jetstream=jetstream)
    projector = ReadModelProjectorService(store, poll_seconds=0.01)
    await relay.start()
    await projector.start()
    try:
        await _wait_until(lambda: store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0)
        await _wait_until(lambda: jetstream.failures >= 2)
    finally:
        await projector.close()
        await relay.close()

    # The projector is complete...
    transcript = ReadModelProjector(store).transcript(run_id, limit=1000)
    assert [row["event_id"] for row in transcript] == event_ids
    # ...while the relay still owes exactly the poisoned row, with the error on it.
    relay_status = store.outbox_consumer_status(OUTBOX_CONSUMER_NATS_RELAY)[0]
    assert relay_status.pending == 1
    assert relay_status.failed_attempts >= 2
    assert poisoned not in jetstream.event_ids
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0


# Durability -----------------------------------------------------------------------
def test_consumer_progress_survives_a_restart(any_store: SqlStore) -> None:
    """A new projector object is a restarted process: it resumes, it does not replay."""
    store = any_store
    run_id, event_ids = _seed_events(store, 12)

    first = ReadModelProjector(store)
    assert first.run_once(batch_size=5) == 5
    store.release_consumer_lease(first.name, first.owner)

    # Restart: a brand-new instance, new lease owner, same durable cursor.
    second = ReadModelProjector(store)
    assert second.drain() == 7
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0

    summary = second.run_summary(run_id)
    assert summary is not None
    # A replay storm would count events twice; the read model counts each once.
    assert summary["event_count"] == len(event_ids)
    assert len(second.transcript(run_id, limit=1000)) == len(event_ids)

    third = ReadModelProjector(store)
    assert third.drain() == 0
    assert third.run_summary(run_id) == summary


def test_a_crash_mid_batch_redelivers_the_batch_to_that_consumer_only(
    any_store: SqlStore,
) -> None:
    store = any_store
    _, event_ids = _seed_events(store, 6)
    store.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, 0)
    projector = ReadModelProjector(store)
    projector.ensure_registered()

    class Boom(RuntimeError):
        pass

    original = projector._apply
    calls = {"n": 0}

    def exploding(conn: object, record: object) -> None:
        calls["n"] += 1
        if calls["n"] == 3:
            raise Boom("projection handler crashed")
        original(conn, record)  # type: ignore[arg-type]

    projector._apply = exploding  # type: ignore[method-assign]
    with pytest.raises(Boom):
        projector.run_once()
    projector._apply = original  # type: ignore[method-assign]

    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == len(event_ids)
    assert store.count_consumer_pending(OUTBOX_CONSUMER_NATS_RELAY) == len(event_ids)
    assert projector.offset() == 0
    assert projector.drain() == len(event_ids)


def test_an_outbox_row_is_discharged_only_when_every_consumer_has_it(
    any_store: SqlStore,
) -> None:
    store = any_store
    _seed_events(store, 5)
    store.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, 0)
    projector = ReadModelProjector(store)

    assert projector.drain() == 5
    # The projector is done, the relay is not, so the outbox has not discharged.
    assert store.count_outbox(OUTBOX_PENDING) == 5
    assert store.count_outbox(OUTBOX_PUBLISHED) == 0

    records = store.claim_consumer_batch(OUTBOX_CONSUMER_NATS_RELAY, 100)
    assert (
        store.mark_consumer_delivered(OUTBOX_CONSUMER_NATS_RELAY, [record.id for record in records])
        == 5
    )
    assert store.count_outbox(OUTBOX_PENDING) == 0
    assert store.count_outbox(OUTBOX_PUBLISHED) == 5


# Concurrent discharge ---------------------------------------------------------------
#
# The live symptom these tests exist for: 18 ``event_outbox`` rows sat ``pending``
# with ``attempts`` 0 and no error while both consumers had delivered every one of
# them and both cursors had advanced past them. Nothing was lost — the runs did
# reach the read models — but the aggregate column lied, and a backlog alarm reading
# it would have cried wolf until it was ignored.
def test_two_consumers_discharging_one_row_concurrently_still_publish_it(
    pg_database: Any,
) -> None:
    """Write skew on PostgreSQL, which is where this class of bug always lands.

    Both consumers mark their own delivery row published in overlapping READ
    COMMITTED transactions. Under the old ``UPDATE ... WHERE NOT EXISTS`` each one
    evaluated the qualifier on its own snapshot, saw the other's delivery as still
    pending, matched no row and therefore took no lock — so neither discharged and
    the aggregate row was stranded ``pending`` forever. SQLite cannot show this: it
    serialises writers, which is exactly why this must run against PostgreSQL.
    """
    import threading

    from punty.store.postgres import PostgresStore

    barrier = threading.Barrier(2, timeout=60)

    class BarrierStore(PostgresStore):
        """Hold both transactions open across the discharge decision."""

        def _discharge_outbox_rows(self, conn: Any, outbox_ids: list[str]) -> int:
            barrier.wait()
            return super()._discharge_outbox_rows(conn, outbox_ids)

    store = BarrierStore(pg_database(), max_size=6)
    consumers = (OUTBOX_CONSUMER_READ_MODELS, OUTBOX_CONSUMER_NATS_RELAY)
    try:
        for consumer in consumers:
            store.register_outbox_consumer(consumer, 0)
        _seed_events(store, 1)
        (record,) = store.list_outbox(OUTBOX_PENDING)
        failures: list[BaseException] = []

        def deliver(consumer: str) -> None:
            try:
                store.mark_consumer_delivered(consumer, [record.id])
            except BaseException as error:  # surfaced in the assertion below
                failures.append(error)

        threads = [
            threading.Thread(target=deliver, args=(consumer,), name=consumer)
            for consumer in consumers
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)

        assert not failures, failures
        assert not [thread for thread in threads if thread.is_alive()]
        for consumer in consumers:
            assert store.count_consumer_pending(consumer) == 0
            assert store.outbox_consumer_status(consumer)[0].pending == 0
        assert store.count_outbox(OUTBOX_PENDING) == 0
        assert store.count_outbox(OUTBOX_PUBLISHED) == 1
    finally:
        store.close()


def _strand_delivered_rows(store: SqlStore, count: int) -> None:
    """Deliver everything to both consumers with the discharge suppressed.

    Reproduces the stranded state the write skew left behind: every delivery row
    published, every cursor advanced, the aggregate rows still ``pending`` with
    ``attempts`` 0 and no error.
    """
    store.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, 0)
    projector = ReadModelProjector(store)
    projector.ensure_registered()
    original = store._discharge_outbox_rows

    def skipped(conn: Any, outbox_ids: list[str]) -> int:
        return 0

    store._discharge_outbox_rows = skipped  # type: ignore[method-assign]
    try:
        assert projector.drain() == count
        relay_rows = store.claim_consumer_batch(OUTBOX_CONSUMER_NATS_RELAY, 1000)
        store.mark_consumer_delivered(OUTBOX_CONSUMER_NATS_RELAY, [row.id for row in relay_rows])
    finally:
        store._discharge_outbox_rows = original  # type: ignore[method-assign]


def test_reconciliation_discharges_rows_every_consumer_already_delivered(
    any_store: SqlStore,
) -> None:
    store = any_store
    _seed_events(store, 6)
    _strand_delivered_rows(store, 6)

    assert store.count_outbox(OUTBOX_PENDING) == 6
    assert all(row.attempts == 0 and row.last_error is None for row in store.list_outbox())
    # Per-consumer progress was always right; only the aggregate column lied.
    for consumer in (OUTBOX_CONSUMER_READ_MODELS, OUTBOX_CONSUMER_NATS_RELAY):
        assert store.outbox_consumer_status(consumer)[0].pending == 0

    assert store.reconcile_outbox_discharge() == 6
    assert store.count_outbox(OUTBOX_PENDING) == 0
    assert store.count_outbox(OUTBOX_PUBLISHED) == 6
    # Idempotent: a healthy database has nothing to repair.
    assert store.reconcile_outbox_discharge() == 0


def test_reconciliation_never_discharges_a_row_no_consumer_ever_owed(
    any_store: SqlStore,
) -> None:
    """Rows appended before any consumer registered are real, undelivered work."""
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    (orphan,) = store.list_outbox(OUTBOX_PENDING)
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0

    for consumer in (OUTBOX_CONSUMER_READ_MODELS, OUTBOX_CONSUMER_NATS_RELAY):
        store.register_outbox_consumer(consumer, orphan.global_sequence)
    append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)
    for consumer in (OUTBOX_CONSUMER_READ_MODELS, OUTBOX_CONSUMER_NATS_RELAY):
        rows = store.claim_consumer_batch(consumer, 1000)
        store.mark_consumer_delivered(consumer, [row.id for row in rows])

    assert store.reconcile_outbox_discharge() == 0
    remaining = store.list_outbox(OUTBOX_PENDING)
    assert [row.id for row in remaining] == [orphan.id]
    assert store.count_outbox(OUTBOX_PUBLISHED) == 1


def test_requeue_rewinds_every_consumer_not_just_the_aggregate(any_store: SqlStore) -> None:
    store = any_store
    run_id, event_ids = _seed_events(store, 5)
    store.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, 0)
    projector = ReadModelProjector(store)
    projector.drain()
    records = store.claim_consumer_batch(OUTBOX_CONSUMER_NATS_RELAY, 100)
    store.mark_consumer_delivered(OUTBOX_CONSUMER_NATS_RELAY, [r.id for r in records])
    before = projector.run_summary(run_id)

    assert store.requeue_outbox() == 5
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 5
    assert store.count_consumer_pending(OUTBOX_CONSUMER_NATS_RELAY) == 5
    assert projector.drain() == 5
    # Redelivery is idempotent, so a replay reaches the same read model.
    assert projector.run_summary(run_id) == before
    assert len(projector.transcript(run_id, limit=1000)) == len(event_ids)


# Multi-process safety ---------------------------------------------------------------
def test_a_second_projector_backs_off_while_the_lease_is_held(any_store: SqlStore) -> None:
    store = any_store
    _seed_events(store, 6)
    first = ReadModelProjector(store, owner="api-replica-1", lease_seconds=300)
    second = ReadModelProjector(store, owner="api-replica-2", lease_seconds=300)

    assert first.run_once(batch_size=2) == 2
    # The second replica sees a live lease and does no work at all.
    assert second.run_once() == 0
    assert store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)[0].lease_owner == (
        "api-replica-1"
    )
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 4

    store.release_consumer_lease(OUTBOX_CONSUMER_READ_MODELS, "api-replica-1")
    assert second.drain() == 4
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0


def test_an_expired_lease_is_taken_over(any_store: SqlStore) -> None:
    store = any_store
    _seed_events(store, 4)
    stalled = ReadModelProjector(store, owner="api-replica-1", lease_seconds=-1)
    assert stalled.run_once(batch_size=1) == 1

    taker = ReadModelProjector(store, owner="api-replica-2", lease_seconds=300)
    assert taker.drain() == 3
    assert store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)[0].lease_owner == (
        "api-replica-2"
    )


# Adoption of an existing deployment ------------------------------------------------
def _simulate_legacy_relay(store: SqlStore) -> int:
    """Consume the outbox the way the pre-fix single-claim relay did."""
    claimed = store.claim_outbox_batch(1000)
    store.mark_outbox_published([record.id for record in claimed])
    return len(claimed)


def test_a_deployment_whose_projections_never_ran_backfills_on_registration(
    any_store: SqlStore,
) -> None:
    """The live symptom: a full journal, published outbox rows, empty read models."""
    store = any_store
    run_id, event_ids = _seed_events(store, 14)
    assert _simulate_legacy_relay(store) == 14
    assert store.count_outbox(OUTBOX_PUBLISHED) == 14

    projector = ReadModelProjector(store)
    assert projector.run_summary(run_id) is None
    assert projector.ensure_registered() == 14
    assert projector.drain() == 14

    summary = projector.run_summary(run_id)
    assert summary is not None
    assert summary["event_count"] == len(event_ids)
    assert len(projector.transcript(run_id, limit=1000)) == len(event_ids)
    assert projector.offset() == max(
        event.global_sequence for event in store.list_events(run_id, limit=1000)
    )


def test_bootstrap_adopts_legacy_progress_without_replaying_the_journal_to_nats(
    any_store: SqlStore,
) -> None:
    store = any_store
    _seed_events(store, 10)
    _simulate_legacy_relay(store)
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    fresh = append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)

    store.bootstrap_outbox_consumers()

    # The relay resumes above what the legacy claim already published: only the one
    # event appended after that watermark is owed to NATS.
    relay_pending = store.claim_consumer_batch(OUTBOX_CONSUMER_NATS_RELAY, 100)
    assert [record.event_id for record in relay_pending] == [fresh.event_id]
    # The projector, which never ran, owes everything.
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 11

    # Bootstrapping twice must not rewind or duplicate anything.
    store.mark_consumer_delivered(
        OUTBOX_CONSUMER_NATS_RELAY, [record.id for record in relay_pending]
    )
    store.bootstrap_outbox_consumers()
    assert store.count_consumer_pending(OUTBOX_CONSUMER_NATS_RELAY) == 0


def test_bootstrap_leaves_a_relayless_database_alone(any_store: SqlStore) -> None:
    """No published rows means no relay ever ran, so nothing is skipped."""
    store = any_store
    _seed_events(store, 4)
    store.bootstrap_outbox_consumers()
    assert not store.outbox_consumer_exists(OUTBOX_CONSUMER_NATS_RELAY)
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 4
    # And a relay registering later relays the whole backlog.
    assert store.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, 0) == 4


def test_registering_a_consumer_while_appends_are_in_flight_loses_nothing(
    any_store: SqlStore,
) -> None:
    """Registration is serialised against the fan-out, so no event slips the window."""
    import threading

    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    appended: list[str] = []
    failure: list[BaseException] = []
    stop = threading.Event()

    def writer() -> None:
        index = 0
        try:
            while not stop.is_set() and index < 120:
                event = append(
                    journal,
                    kind=KINDS[index % len(KINDS)],
                    workspace_id=workspace_id,
                    run_id=run_id,
                    payload={"title": f"inflight {index}"},
                )
                appended.append(event.event_id)
                index += 1
        except BaseException as error:  # surfaced in the assertion below
            failure.append(error)

    import time

    def wait_for(count: int) -> None:
        deadline = time.monotonic() + 30
        while len(appended) < count and not failure and time.monotonic() < deadline:
            time.sleep(0.005)

    thread = threading.Thread(target=writer, name="appender")
    thread.start()
    try:
        wait_for(10)
        registered_after = len(appended)
        store.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, 0)
        wait_for(registered_after + 20)
    finally:
        stop.set()
        thread.join(timeout=60)

    assert not failure, failure
    assert len(appended) > registered_after  # appends really did straddle registration
    # Every event, whether it committed before, during or after registration.
    assert store.count_consumer_pending(OUTBOX_CONSUMER_NATS_RELAY) == len(appended)


def test_a_rebuild_satisfies_the_projector_deliveries_it_passed(any_store: SqlStore) -> None:
    store = any_store
    run_id, event_ids = _seed_events(store, 8)
    projector = ReadModelProjector(store)
    projector.drain()
    expected = projector.run_summary(run_id)

    assert projector.rebuild() == len(event_ids)
    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 0
    assert projector.run_summary(run_id) == expected
    assert projector.drain() == 0


# The service actually runs it ------------------------------------------------------
def test_the_api_service_projects_events_while_it_runs(harness_env: Any) -> None:
    """The projector existed but nothing started it, so the read models stayed empty."""
    import time

    from fastapi.testclient import TestClient

    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "projected"}).json()
        run = client.post(
            f"/api/v1/workspaces/{workspace['id']}/runs", json={"title": "Projected run"}
        ).json()
        store = client.app.state.harness.store  # type: ignore[attr-defined]
        reader = ReadModelProjector(store)

        summary = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            summary = reader.run_summary(run["id"])
            if summary is not None:
                break
            time.sleep(0.05)

        assert summary is not None, "the API service never projected its own events"
        assert summary["event_count"] >= 1
        assert reader.transcript(run["id"])
        status = store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)[0]
        assert status.lease_owner is not None


def test_the_outbox_cli_reports_consumer_progress_and_repairs_stranded_rows(
    harness_env: Any, capsys: Any
) -> None:
    """Backlog belongs to the consumers; the aggregate column is derived from them."""
    from punty.cli import main
    from punty.config import get_settings
    from punty.store.factory import create_store

    store = create_store(get_settings())
    _seed_events(store, 4)
    _strand_delivered_rows(store, 4)
    assert store.count_outbox(OUTBOX_PENDING) == 4

    assert main(["outbox", "status"]) == 0
    reported = json.loads(capsys.readouterr().out)["consumers"]
    consumers = {row["consumer"]: row for row in reported}
    # The right source of truth already says there is no backlog.
    assert consumers[OUTBOX_CONSUMER_READ_MODELS]["pending"] == 0
    assert consumers[OUTBOX_CONSUMER_NATS_RELAY]["pending"] == 0

    assert main(["outbox", "reconcile"]) == 0
    assert json.loads(capsys.readouterr().out)["rows_discharged"] == 4
    assert store.count_outbox(OUTBOX_PENDING) == 0


def test_consumer_status_reports_lag(any_store: SqlStore) -> None:
    store = any_store
    _seed_events(store, 6)
    projector = ReadModelProjector(store)
    projector.ensure_registered()
    status = store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)[0]
    assert status.pending == 6
    assert status.last_global_sequence == 0

    projector.run_once(batch_size=2)
    status = store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)[0]
    assert status.pending == 4
    assert status.last_global_sequence > 0
    assert status.lease_owner == projector.owner
