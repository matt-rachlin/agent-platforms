"""Postgres event store — the durable source of truth (context-package §3).

The ``events`` table is append-only with a ``(run_id, seq)`` primary key.
:meth:`EventStore.append_event` assigns a **gap-free** ``seq`` per run inside a
single transaction (guarded by a per-run advisory lock so concurrent appenders
can't collide), commits, and only *then* publishes to the Valkey bus — a
dropped bus message can never lose a committed fact.

:meth:`EventStore.replay` returns a run's full ordered log; :meth:`project`
folds that log into a deterministic :class:`RunState` (status + messages + last
action/observation), the small projection the TUI and checkpoints build on.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from loom.events import Event, EventType, typed_payload

if TYPE_CHECKING:
    from loom.bus import Bus

DEFAULT_DSN = "postgresql:///loom"


def default_dsn() -> str:
    """Resolve the Postgres DSN from ``LOOM_PG_DSN`` (default local ``loom`` db)."""
    return os.environ.get("LOOM_PG_DSN", DEFAULT_DSN)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    run_id       text        NOT NULL,
    seq          int         NOT NULL,
    id           text        NOT NULL UNIQUE,
    type         text        NOT NULL,
    source       text        NOT NULL,
    caused_by    text        NULL,
    request_hash text        NULL,
    ts           timestamptz NOT NULL,
    payload      jsonb       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS events_type_idx ON events (type);
CREATE INDEX IF NOT EXISTS events_request_hash_idx ON events (request_hash)
    WHERE request_hash IS NOT NULL;
"""


class RunStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    FINISHED = "finished"
    ERRORED = "errored"


@dataclass
class RunState:
    """Deterministic projection of a run's event log (context-package §2)."""

    run_id: str
    status: RunStatus = RunStatus.IDLE
    agent: str | None = None
    goal: str = ""
    messages: list[dict[str, str]] = field(default_factory=list)
    last_action: dict[str, Any] | None = None
    last_observation: str | None = None
    result: str = ""
    error: str | None = None
    event_count: int = 0
    last_seq: int = -1
    # Confirmation-gate projection (context-package §6 / ADR-064): a
    # ConfirmationRequested with no following ConfirmationResolved leaves the run
    # awaiting an explicit approve/deny. The command handler reads this to decide
    # whether an approve/deny has anything to resolve, and the TUI banners on it.
    awaiting_confirmation: bool = False
    confirmation_prompt: str = ""
    last_confirmation: bool | None = None
    # Fork provenance (Slice 6): set by a RunForked fact. The run's events
    # 0..forked_at_seq are a copied prefix of parent_run_id (see loom.fork).
    parent_run_id: str | None = None
    forked_at_seq: int | None = None


@dataclass
class RunSummary:
    """A one-line index entry for a run (the ``list_runs`` control-surface view).

    A projection reduced to what an attaching controller needs to pick a run to
    observe or steer: identity, coarse status, the agent/goal, how far the log
    has advanced, whether it is blocked on a confirmation, and when it last moved.
    """

    run_id: str
    status: RunStatus
    agent: str | None
    goal: str
    event_count: int
    last_seq: int
    awaiting_confirmation: bool
    updated_at: datetime | None = None

    def summarize(self) -> dict[str, Any]:
        """A JSON-serializable dict (for the MCP control surface / CLI)."""
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "agent": self.agent,
            "goal": self.goal,
            "event_count": self.event_count,
            "last_seq": self.last_seq,
            "awaiting_confirmation": self.awaiting_confirmation,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


def summarize_run(run_id: str, events: list[Event]) -> RunSummary:
    """Fold a run's log into a :class:`RunSummary` (used by ``list_runs``)."""
    state = project(events)
    updated = events[-1].timestamp if events else None
    return RunSummary(
        run_id=run_id,
        status=state.status,
        agent=state.agent,
        goal=state.goal,
        event_count=state.event_count,
        last_seq=state.last_seq,
        awaiting_confirmation=state.awaiting_confirmation,
        updated_at=updated,
    )


def apply_event(state: RunState, ev: Event) -> RunState:
    """Fold a single event into ``state`` in place, returning it.

    The per-event step of :func:`project`, factored out so a live consumer (the
    multi-run dashboard) can maintain an **incremental** projection per run —
    folding each arriving event as it lands rather than replaying the whole log
    every frame. Same deterministic transition table as :func:`project`; folding
    a log event-by-event yields the identical :class:`RunState`.
    """
    state.event_count += 1
    state.last_seq = ev.seq
    p = typed_payload(ev)
    match ev.type:
        case EventType.RUN_STARTED:
            state.status = RunStatus.RUNNING
            state.agent = p.agent
            state.goal = p.goal
        case EventType.RUN_PAUSED:
            state.status = RunStatus.PAUSED
        case EventType.RUN_RESUMED:
            state.status = RunStatus.RUNNING
        case EventType.RUN_FINISHED:
            state.status = RunStatus.FINISHED
            state.result = p.result
        case EventType.RUN_ERRORED:
            state.status = RunStatus.ERRORED
            state.error = p.error
        case EventType.MESSAGE_EMITTED:
            state.messages.append({"role": p.role, "text": p.text})
        case EventType.ACTION_PROPOSED | EventType.ACTION_EXECUTED:
            state.last_action = {"action": p.action, "args": p.args}
        case EventType.OBSERVATION_RECEIVED:
            state.last_observation = p.observation
        case EventType.CONFIRMATION_REQUESTED:
            state.awaiting_confirmation = True
            state.confirmation_prompt = p.prompt
        case EventType.CONFIRMATION_RESOLVED:
            state.awaiting_confirmation = False
            state.confirmation_prompt = ""
            state.last_confirmation = p.approved
        case EventType.RUN_FORKED:
            # A fork-of-a-fork's copied prefix may carry an ancestor's marker;
            # the run's OWN fork point is the marker appended last, and a later
            # fold overwrites an earlier one — last marker wins by construction.
            state.parent_run_id = p.parent_run_id
            state.forked_at_seq = p.forked_at_seq
        case _:
            # LLM/tool events don't move the coarse projection.
            pass
    return state


def project(events: list[Event]) -> RunState:
    """Fold an ordered event list into a :class:`RunState`.

    Pure and deterministic — the same log always yields the same state, which is
    the reproducibility guarantee the platform is built on.
    """
    run_id = events[0].run_id if events else ""
    state = RunState(run_id=run_id)
    for ev in events:
        apply_event(state, ev)
    return state


class EventStore:
    """Append-only Postgres event store with post-commit Valkey fan-out."""

    def __init__(self, dsn: str | None = None, bus: Bus | None = None) -> None:
        self.dsn = dsn or default_dsn()
        self.bus = bus

    def ensure_schema(self) -> None:
        """Create the ``events`` table + indexes if absent (idempotent)."""
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(_SCHEMA)

    def append_event(self, event: Event) -> Event:
        """Append ``event``, assigning a gap-free ``seq``, then publish.

        The ``seq`` on the incoming event is ignored — the store is the sole
        authority on ordering. The Valkey publish fires strictly *after* the
        Postgres commit; if the bus is down it silently no-ops.
        """
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            # Serialize appenders for this run so seq stays gap-free even
            # under concurrency; the lock is released at transaction end.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (event.run_id,))
            cur.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 FROM events WHERE run_id = %s",
                (event.run_id,),
            )
            row = cur.fetchone()
            next_seq = int(row[0]) if row is not None else 0
            stored = event.with_seq(next_seq)
            cur.execute(
                """
                    INSERT INTO events
                        (run_id, seq, id, type, source, caused_by, request_hash, ts, payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                (
                    stored.run_id,
                    stored.seq,
                    stored.id,
                    stored.type.value,
                    stored.source,
                    stored.caused_by,
                    stored.request_hash,
                    stored.timestamp,
                    Jsonb(stored.payload),
                ),
            )
            # `with conn` commits here on clean exit.
        # Post-commit: the fact is durable before anyone on the bus sees it.
        if self.bus is not None:
            self.bus.publish(stored)
        return stored

    def replay(self, run_id: str) -> list[Event]:
        """Return a run's full event log, ordered by ``seq``."""
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id, seq, id, type, source, caused_by, request_hash, ts, payload
                FROM events WHERE run_id = %s ORDER BY seq
                """,
                (run_id,),
            )
            return [_row_to_event(r) for r in cur.fetchall()]

    def project(self, run_id: str) -> RunState:
        """Replay ``run_id`` and fold it into a :class:`RunState`."""
        return project(self.replay(run_id))

    def find_cached_response(self, request_hash: str) -> Event | None:
        """Most-recent ``LLMResponded`` for ``request_hash``, or ``None``.

        The content-addressed cache-serve lookup (context-package §2): a re-run of
        an identical LLM request finds its prior response here and serves it
        without re-spending tokens. Uses the ``events_request_hash_idx`` partial
        index built for exactly this.

        A **non-cache-served original** (payload ``cached`` not true) is preferred
        over a cache-served copy, so serving never chains cache-of-cache; among
        equals the newest wins. Scoped to :data:`~loom.events.EventType.LLM_RESPONDED`
        only — tool responses/observations are never served from cache (they have
        side effects / non-deterministic output and must actually execute).
        """
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id, seq, id, type, source, caused_by, request_hash, ts, payload
                FROM events
                WHERE request_hash = %s AND type = %s
                ORDER BY (COALESCE(payload->>'cached', 'false') = 'true') ASC, ts DESC
                LIMIT 1
                """,
                (request_hash, EventType.LLM_RESPONDED.value),
            )
            row = cur.fetchone()
            return _row_to_event(row) if row is not None else None

    def list_runs(self, limit: int = 20) -> list[RunSummary]:
        """Return the ``limit`` most-recently-active runs as summaries.

        Ordered by each run's latest event timestamp (newest first). The index
        query is one round-trip; each run is then projected from its log. This is
        the observe-side entry point an attaching controller lists runs through.
        """
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id FROM events
                GROUP BY run_id
                ORDER BY MAX(ts) DESC
                LIMIT %s
                """,
                (limit,),
            )
            run_ids = [str(r[0]) for r in cur.fetchall()]
        return [summarize_run(rid, self.replay(rid)) for rid in run_ids]


def _row_to_event(row: tuple[Any, ...]) -> Event:
    return Event(
        run_id=row[0],
        seq=row[1],
        id=row[2],
        type=EventType(row[3]),
        source=row[4],
        caused_by=row[5],
        request_hash=row[6],
        timestamp=row[7],
        payload=row[8],
    )
