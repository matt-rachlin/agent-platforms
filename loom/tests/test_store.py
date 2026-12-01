"""Store: append→replay round-trip, gap-free seq, projection, post-commit publish.

Skips cleanly when no local `loom` Postgres is reachable (see conftest).
"""

from __future__ import annotations

import psycopg

from loom.events import Event, EventType, worker_source
from loom.store import EventStore, RunStatus, project


def _seed(store: EventStore, run_id: str) -> list[Event]:
    e1 = store.append_event(
        Event.new(run_id, EventType.RUN_STARTED, "orchestrator", {"agent": "a", "goal": "g"})
    )
    e2 = store.append_event(
        Event.new(
            run_id,
            EventType.ACTION_PROPOSED,
            worker_source("w1"),
            {"action": "echo", "args": {"t": "x"}},
            caused_by=e1.id,
        )
    )
    e3 = store.append_event(
        Event.new(run_id, EventType.OBSERVATION_RECEIVED, worker_source("w1"), {"observation": "x"})
    )
    e4 = store.append_event(
        Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": "ok"}, caused_by=e3.id)
    )
    return [e1, e2, e3, e4]


def test_append_replay_round_trip(store: EventStore, run_id: str) -> None:
    seeded = _seed(store, run_id)
    replayed = store.replay(run_id)
    assert [e.id for e in replayed] == [e.id for e in seeded]
    assert replayed[0].payload == {"agent": "a", "goal": "g"}
    assert replayed[1].caused_by == seeded[0].id


def test_seq_is_gap_free_and_ordered(store: EventStore, run_id: str) -> None:
    _seed(store, run_id)
    seqs = [e.seq for e in store.replay(run_id)]
    assert seqs == [0, 1, 2, 3]


def test_append_ignores_incoming_seq(store: EventStore, run_id: str) -> None:
    # Even if the caller sets a bogus seq, the store reassigns gap-free.
    store.append_event(Event.new(run_id, EventType.RUN_STARTED, "o", {"agent": "a"}).with_seq(999))
    assert store.replay(run_id)[0].seq == 0


def test_projection_correctness(store: EventStore, run_id: str) -> None:
    _seed(store, run_id)
    state = store.project(run_id)
    assert state.status == RunStatus.FINISHED
    assert state.agent == "a"
    assert state.goal == "g"
    assert state.last_action == {"action": "echo", "args": {"t": "x"}}
    assert state.last_observation == "x"
    assert state.result == "ok"
    assert state.event_count == 4
    assert state.last_seq == 3


def test_projection_pause_resume() -> None:
    run = "r-local"
    events = [
        Event.new(run, EventType.RUN_STARTED, "o", {"agent": "a"}).with_seq(0),
        Event.new(run, EventType.MESSAGE_EMITTED, "human", {"role": "user", "text": "hi"}).with_seq(
            1
        ),
        Event.new(run, EventType.RUN_PAUSED, "human", {"reason": "look"}).with_seq(2),
        Event.new(run, EventType.RUN_RESUMED, "human").with_seq(3),
    ]
    state = project(events)
    assert state.status == RunStatus.RUNNING
    assert state.messages == [{"role": "user", "text": "hi"}]


def test_project_empty_is_idle() -> None:
    state = project([])
    assert state.status == RunStatus.IDLE
    assert state.event_count == 0


def test_request_hash_persisted(store: EventStore, run_id: str) -> None:
    req = store.append_event(
        Event.new(run_id, EventType.LLM_REQUESTED, "o", {"model": "kimi", "messages": []})
    )
    got = store.replay(run_id)[0]
    assert got.request_hash == req.request_hash
    assert got.request_hash is not None


class _OrderSpyBus:
    """A stand-in bus that asserts the row is already committed when published."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.published: list[str] = []
        self.visible_at_publish: list[bool] = []

    def publish(self, event: Event) -> None:
        # If publish runs strictly post-commit, the row must be readable in a
        # fresh connection at this moment.
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM events WHERE id = %s", (event.id,))
            self.visible_at_publish.append(cur.fetchone() is not None)
        self.published.append(event.id)


def test_publish_fires_after_commit(store: EventStore, run_id: str) -> None:
    spy = _OrderSpyBus(store.dsn)
    s = EventStore(dsn=store.dsn, bus=spy)  # type: ignore[arg-type]
    ev = s.append_event(Event.new(run_id, EventType.RUN_STARTED, "o", {"agent": "a"}))
    assert spy.published == [ev.id]
    assert spy.visible_at_publish == [True]  # committed before the publish fired
