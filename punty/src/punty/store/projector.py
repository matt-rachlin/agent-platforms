"""Read-model projector.

Consumes the transactional outbox and maintains the derived projections named
in specification 07 §13. Three properties matter and are all tested:

1. **Atomic consumption.** Claiming a batch, applying it, marking it delivered
   and advancing the offset all happen in one transaction. A crash mid-batch
   re-delivers the batch; it never half-applies it.
2. **Independence.** The projector claims its *own* delivery rows
   (``outbox_deliveries`` for consumer ``read_models``). The NATS relay claims
   its own. Neither can consume an event the other has not seen, which is the
   defect that left every read model permanently empty while the journal held
   more than a thousand events.
3. **Rebuildability.** ``rebuild()`` discards every projection row and
   reprojects from the ``events`` table alone, so the read models are always
   derivable from the canonical journal.

Projection handlers are idempotent so redelivery cannot double-count.

:class:`ReadModelProjectorService` is the always-on wrapper the API service
starts. It holds a lease on the consumer, so running several API replicas — or an
operator running ``punty project`` against the same database — degrades to one
active projector rather than to double projection.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from datetime import UTC, datetime, timedelta
from typing import Any

from punty.events.models import EventEnvelope
from punty.ids import new_id
from punty.store.base import (
    OUTBOX_CONSUMER_READ_MODELS,
    Connection,
    OutboxRecord,
    SqlStore,
)
from punty.time import iso_now

_logger = logging.getLogger(__name__)

PROJECTION_TABLES: tuple[str, ...] = (
    "rm_transcript",
    "rm_run_summary",
    "rm_task_board",
    "rm_approval_queue",
    "rm_cost_ledger",
)

_TERMINAL_RUN_STATES = {
    "run.completed": "completed",
    "run.failed": "failed",
    "run.cancelled": "cancelled",
    "run.cancel_requested": "cancel_requested",
    "run.interrupted": "interrupted",
    "run.started": "running",
    "run.resumed": "running",
    "run.created": "created",
}

_FAILURE_SUFFIXES = (".failed", ".denied", ".rejected")

#: A rebuild holds one transaction for its whole run, so its lease has to outlive
#: a full reprojection of the journal rather than one batch.
_REBUILD_LEASE_SECONDS = 900.0


class ProjectorLeaseUnavailable(RuntimeError):
    """Raised when a rebuild cannot take the consumer lease it needs."""


def default_owner(prefix: str = "projector") -> str:
    """A process-unique lease owner: host, pid and a random suffix."""
    return f"{prefix}:{socket.gethostname()}:{os.getpid()}:{new_id('lease')[-8:]}"


class ReadModelProjector:
    """Single-writer projector over its own outbox delivery rows."""

    def __init__(
        self,
        store: SqlStore,
        name: str = OUTBOX_CONSUMER_READ_MODELS,
        owner: str | None = None,
        lease_seconds: float = 60.0,
    ) -> None:
        self.store = store
        self.name = name
        self.owner = owner or default_owner()
        self.lease_seconds = lease_seconds
        self._registered = False

    def ensure_registered(self) -> int:
        """Register this consumer and backfill any events it has never seen.

        Idempotent and safe on an existing deployment: a projector meeting a
        journal it has never consumed registers at sequence 0, so every event
        already in the outbox becomes pending work and the projections populate
        themselves. Handlers are idempotent, so re-registering costs nothing.
        """
        created = self.store.register_outbox_consumer(self.name, 0)
        self._registered = True
        return created

    # Consumption -------------------------------------------------------------------
    def run_once(self, batch_size: int = 200) -> int:
        """Project one batch. Returns the number of delivery rows consumed."""
        if not self._registered:
            self.ensure_registered()
        with self.store.unit_of_work() as unit:
            batch = self.store.claim_consumer_batch(
                self.name, batch_size, owner=self.owner, lease_seconds=self.lease_seconds
            )
            if not batch:
                return 0
            for record in batch:
                self._apply(unit.connection, record)
            self.store.mark_consumer_delivered(self.name, [record.id for record in batch])
            self.store.set_projector_offset(
                self.name, max(record.global_sequence for record in batch)
            )
            return len(batch)

    def drain(self, batch_size: int = 200, max_batches: int = 1000) -> int:
        total = 0
        for _ in range(max_batches):
            projected = self.run_once(batch_size)
            if projected == 0:
                break
            total += projected
        return total

    def rebuild(self, batch_size: int = 500) -> int:
        """Drop every projection row and reproject from the canonical events table.

        The rebuild pages the journal by ``global_sequence``, which is allocated
        at INSERT and published at COMMIT. Those orders differ on PostgreSQL, so
        a transaction that took a lower sequence can commit after the page that
        would have carried it has already gone by. This used to satisfy the
        consumer with ``mark_consumer_delivered_through(cursor)`` — a watermark —
        which flipped that event's still-pending delivery row to ``published`` the
        moment it became visible. The event was then in the canonical journal, out
        of every read model, and reported as zero backlog: the repair that is
        meant to restore the projections was the thing that lost the data.

        So the rebuild now satisfies deliveries *by identity*: exactly the rows
        for the events it actually projected, page by page. That needs no
        visibility reasoning and is therefore correct on both adapters — an event
        the rebuild never saw simply keeps its pending delivery row and reaches
        the read models through the ordinary claim-based path, which cannot gap.
        """
        if not self._registered:
            self.ensure_registered()
        # A rebuild deletes every projection row before it writes any. Running it
        # beside the API's always-on projector would let that projector's freshly
        # applied batch be deleted while its delivery rows stayed published.
        self._acquire_lease(max(self.lease_seconds, _REBUILD_LEASE_SECONDS))
        try:
            with self.store.unit_of_work() as unit:
                for table in PROJECTION_TABLES:
                    self.store.execute(unit.connection, f"DELETE FROM {table}")
                self.store.set_projector_offset(self.name, 0)
                total = 0
                cursor = 0
                while True:
                    events = self.store.read_events_from(cursor, batch_size)
                    if not events:
                        break
                    for event in events:
                        self._apply_envelope(unit.connection, event)
                    cursor = events[-1].global_sequence
                    total += len(events)
                    self._satisfy_deliveries(unit.connection, events)
                self.store.set_projector_offset(self.name, cursor)
                return total
        finally:
            # The lease is fifteen minutes long because a rebuild has to outlive a
            # full reprojection of the journal. Holding it after the rebuild has
            # stopped -- succeeded, or died on a bad event, a closed connection, a
            # cancellation -- blinds the API's always-on projector for the whole
            # remainder: ``claim_consumer_batch`` returns an empty batch to any
            # other owner while an unexpired lease stands, so the read models,
            # which the specification makes authoritative for the UI transcript,
            # simply stop advancing with nothing logged. Hand it back the moment
            # this call is done with it.
            self._release_lease()

    def _release_lease(self) -> None:
        """Hand the consumer back, without ever displacing an in-flight exception.

        Called from a ``finally``, so a raise here would replace whatever the
        rebuild failed with -- and "the database went away" is a very plausible
        reason it failed. Owner-scoped in the store, so it cannot release a lease
        this projector does not hold.
        """
        try:
            self.store.release_consumer_lease(self.name, self.owner)
        except Exception:
            _logger.exception(
                "could not release the %s consumer lease held by %s; "
                "projection will resume when it expires",
                self.name,
                self.owner,
            )

    def _satisfy_deliveries(self, conn: Connection, events: list[EventEnvelope]) -> None:
        """Mark this consumer's delivery rows for exactly ``events`` published.

        Keyed on the sequences actually projected rather than on a range, so an
        event that commits into a gap the rebuild has already passed keeps its
        pending row instead of being marked delivered without being applied.
        """
        if not events:
            # Without this the statement becomes ``... global_sequence IN ()``,
            # which SQLite tolerates and PostgreSQL -- the authoritative adapter --
            # rejects as a syntax error. ``rebuild`` happens never to pass an empty
            # page today, so this is latent rather than live; a method is still
            # expected to be correct over its whole domain rather than over its one
            # caller's current behaviour.
            return
        sequences = [event.global_sequence for event in events]
        placeholders = ",".join("?" for _ in sequences)
        rows = self.store.fetchall(
            conn,
            "SELECT outbox_id FROM outbox_deliveries "
            f"WHERE consumer=? AND global_sequence IN ({placeholders})",
            (self.name, *sequences),
        )
        self.store.mark_consumer_delivered(self.name, [str(row["outbox_id"]) for row in rows])

    def _acquire_lease(self, seconds: float) -> None:
        """Take (or renew) this consumer's lease, or refuse to run.

        A compare-and-swap rather than a read-then-write: the ``UPDATE`` takes the
        row lock and re-evaluates its predicate against committed state, so the
        loser of a race sees the winner's lease instead of both proceeding.
        """
        now = iso_now()
        until = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
        with self.store.transaction() as conn:
            result = self.store.execute(
                conn,
                """UPDATE outbox_consumers SET lease_owner=?, lease_expires_at=?, updated_at=?
                   WHERE consumer=?
                     AND (lease_owner IS NULL OR lease_owner=?
                          OR lease_expires_at IS NULL OR lease_expires_at<=?)""",
                (self.owner, until, now, self.name, self.owner, now),
            )
            if int(result.rowcount) == 0:
                held = self.store.fetchone(
                    conn,
                    "SELECT lease_owner FROM outbox_consumers WHERE consumer=?",
                    (self.name,),
                )
                owner = "an unregistered consumer" if held is None else str(held["lease_owner"])
                raise ProjectorLeaseUnavailable(
                    f"consumer {self.name!r} is leased by {owner}; "
                    "refusing to rebuild its projections underneath it"
                )

    # Handlers ---------------------------------------------------------------------
    def _apply(self, conn: Connection, record: OutboxRecord) -> None:
        self._apply_envelope(conn, record.to_envelope())

    def _apply_envelope(self, conn: Connection, event: EventEnvelope) -> None:
        if event.run_id is None:
            return
        # Every other handler is an upsert keyed on the aggregate's own id, or is
        # guarded by ``last_global_sequence``. The cost ledger is a pure
        # accumulator with no key to converge on and no sequence column to guard
        # with, so redelivery — ``requeue_outbox()`` is the documented full-replay
        # path — doubled the recorded spend while the guarded
        # ``rm_run_summary.cost_usd`` kept the right figure, leaving the two read
        # models disagreeing about money. Adding a column would need a migration;
        # ``rm_transcript`` is already this projector's own per-event record,
        # written in the same transaction and dropped by the same rebuild, so it
        # is the guard. It must be read *before* the transcript upsert below.
        counted_already = event.event_kind == "model.usage_recorded" and self._already_projected(
            conn, event.event_id
        )
        self._project_transcript(conn, event)
        self._project_run_summary(conn, event)
        if event.event_kind.startswith("task."):
            self._project_task(conn, event)
        if event.event_kind.startswith("approval."):
            self._project_approval(conn, event)
        if event.event_kind == "model.usage_recorded" and not counted_already:
            self._project_cost(conn, event)

    def _already_projected(self, conn: Connection, event_id: str) -> bool:
        return (
            self.store.fetchone(
                conn, "SELECT event_id FROM rm_transcript WHERE event_id=?", (event_id,)
            )
            is not None
        )

    def _project_transcript(self, conn: Connection, event: EventEnvelope) -> None:
        self.store.execute(
            conn,
            """INSERT INTO rm_transcript
            (event_id,run_id,workspace_id,sequence,global_sequence,occurred_at,event_kind,actor_type,actor_id,
             agent_instance_id,task_id,summary,payload_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (event_id) DO UPDATE SET
              summary=excluded.summary, payload_json=excluded.payload_json""",
            (
                event.event_id,
                event.run_id,
                event.workspace_id,
                event.sequence,
                event.global_sequence,
                event.occurred_at,
                event.event_kind,
                event.actor.type,
                event.actor.id,
                event.agent_instance_id,
                event.task_id,
                _summarize(event),
                self.store.json_param(event.payload),
            ),
        )

    def _project_run_summary(self, conn: Connection, event: EventEnvelope) -> None:
        kind = event.event_kind
        state = _TERMINAL_RUN_STATES.get(kind)
        previous_task_state: str | None = None
        removed_before_event = False
        if kind.startswith("task."):
            task_id = event.task_id or event.aggregate.id
            previous = self.store.fetchone(
                conn, "SELECT state FROM rm_task_board WHERE task_id=?", (task_id,)
            )
            if previous is not None:
                previous_task_state = str(previous["state"])
            prior_removal = self.store.fetchone(
                conn,
                """SELECT event_id FROM events
                   WHERE task_id=? AND event_kind=? AND global_sequence<?
                   ORDER BY global_sequence DESC LIMIT 1""",
                (task_id, "task.removed", event.global_sequence),
            )
            removed_before_event = prior_removal is not None

        task_total_delta = 0
        task_completed_delta = 0
        if not removed_before_event:
            if kind == "task.created":
                task_total_delta = 1
            elif kind == "task.removed":
                task_total_delta = -1

            if kind == "task.completed":
                task_completed_delta = 0 if previous_task_state == "completed" else 1
            elif (
                previous_task_state == "completed"
                and kind
                in {
                    "task.queued",
                    "task.removed",
                    "task.assigned",
                    "task.started",
                    "task.blocked",
                    "task.failed",
                    "task.cancelled",
                }
            ) or (
                kind == "task.removed"
                and previous_task_state is None
                and str(event.payload.get("state", "")) == "completed"
            ):
                task_completed_delta = -1
        increments = {
            "event_count": 1,
            "task_total": task_total_delta,
            "task_completed": task_completed_delta,
            "agent_count": 1 if kind == "agent.instance_created" else 0,
            "model_calls": 1 if kind == "model.request_completed" else 0,
            "tool_calls": 1 if kind == "tool.requested" else 0,
            "approvals_pending": (
                1 if kind == "approval.requested" else (-1 if kind == "approval.decided" else 0)
            ),
            "failures": 1 if kind.endswith(_FAILURE_SUFFIXES) else 0,
        }
        cost = (
            float(event.payload.get("estimated_cost_usd", 0.0))
            if kind == "model.usage_recorded"
            else 0.0
        )
        self.store.execute(
            conn,
            """INSERT INTO rm_run_summary
            (run_id,workspace_id,state,event_count,task_total,task_completed,agent_count,model_calls,tool_calls,
             approvals_pending,cost_usd,failures,first_event_at,last_event_at,last_event_kind,last_global_sequence)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (run_id) DO UPDATE SET
              state=CASE WHEN ?='' THEN rm_run_summary.state ELSE ? END,
              event_count=rm_run_summary.event_count+?,
              task_total=CASE WHEN rm_run_summary.task_total+? < 0 THEN 0
                              ELSE rm_run_summary.task_total+? END,
              task_completed=CASE WHEN rm_run_summary.task_completed+? < 0 THEN 0
                                  ELSE rm_run_summary.task_completed+? END,
              agent_count=rm_run_summary.agent_count+?,
              model_calls=rm_run_summary.model_calls+?,
              tool_calls=rm_run_summary.tool_calls+?,
              approvals_pending=CASE WHEN rm_run_summary.approvals_pending+? < 0 THEN 0
                                     ELSE rm_run_summary.approvals_pending+? END,
              cost_usd=rm_run_summary.cost_usd+?,
              failures=rm_run_summary.failures+?,
              last_event_at=excluded.last_event_at,
              last_event_kind=excluded.last_event_kind,
              last_global_sequence=excluded.last_global_sequence
            WHERE rm_run_summary.last_global_sequence < excluded.last_global_sequence""",
            (
                event.run_id,
                event.workspace_id,
                state or "created",
                increments["event_count"],
                max(increments["task_total"], 0),
                max(increments["task_completed"], 0),
                increments["agent_count"],
                increments["model_calls"],
                increments["tool_calls"],
                max(increments["approvals_pending"], 0),
                cost,
                increments["failures"],
                event.occurred_at,
                event.occurred_at,
                kind,
                event.global_sequence,
                state or "",
                state or "",
                increments["event_count"],
                increments["task_total"],
                increments["task_total"],
                increments["task_completed"],
                increments["task_completed"],
                increments["agent_count"],
                increments["model_calls"],
                increments["tool_calls"],
                increments["approvals_pending"],
                increments["approvals_pending"],
                cost,
                increments["failures"],
            ),
        )

    def _project_task(self, conn: Connection, event: EventEnvelope) -> None:
        task_id = event.task_id or event.aggregate.id
        if event.event_kind == "task.removed":
            self.store.execute(conn, "DELETE FROM rm_task_board WHERE task_id=?", (task_id,))
            return
        # Once a canonical removal has been applied, no stale or late lifecycle event
        # may resurrect the ID. During a clean ordered rebuild, an event that precedes
        # the future removal is projected normally until the tombstone is reached.
        canonical_removal = self.store.fetchone(
            conn,
            """SELECT global_sequence FROM events
               WHERE task_id=? AND event_kind=?
               ORDER BY global_sequence LIMIT 1""",
            (task_id, "task.removed"),
        )
        if canonical_removal is not None:
            removal_was_projected = self.store.fetchone(
                conn,
                """SELECT event_id FROM rm_transcript
                   WHERE task_id=? AND event_kind=? LIMIT 1""",
                (task_id, "task.removed"),
            )
            if (
                int(canonical_removal["global_sequence"]) < event.global_sequence
                or removal_was_projected is not None
            ):
                return
        state = event.event_kind.split(".", 1)[1]
        title = str(event.payload.get("title") or task_id)
        assignee = (
            event.payload.get("assignee_agent_instance_id")
            or event.payload.get("assignee")
            or event.agent_instance_id
        )
        self.store.execute(
            conn,
            """INSERT INTO rm_task_board(task_id,run_id,title,state,assignee_agent_instance_id,updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT (task_id) DO UPDATE SET
              state=excluded.state,
              title=CASE WHEN excluded.title=excluded.task_id THEN rm_task_board.title ELSE excluded.title END,
              assignee_agent_instance_id=COALESCE(excluded.assignee_agent_instance_id,
                                                  rm_task_board.assignee_agent_instance_id),
              updated_at=excluded.updated_at""",
            (task_id, event.run_id, title, state, assignee, event.occurred_at),
        )

    def _project_approval(self, conn: Connection, event: EventEnvelope) -> None:
        approval_id = event.aggregate.id
        payload: dict[str, Any] = event.payload
        if event.event_kind == "approval.requested":
            self.store.execute(
                conn,
                """INSERT INTO rm_approval_queue(approval_id,run_id,workspace_id,state,kind,title,created_at,decided_at)
                VALUES(?,?,?,?,?,?,?,NULL)
                ON CONFLICT (approval_id) DO UPDATE SET state=excluded.state""",
                (
                    approval_id,
                    event.run_id,
                    event.workspace_id,
                    "pending",
                    str(payload.get("kind", "unknown")),
                    str(payload.get("title", approval_id)),
                    event.occurred_at,
                ),
            )
        else:
            decided_state = str(payload.get("state") or payload.get("decision") or "decided")
            self.store.execute(
                conn,
                "UPDATE rm_approval_queue SET state=?, decided_at=? WHERE approval_id=?",
                (decided_state, event.occurred_at, approval_id),
            )

    def _project_cost(self, conn: Connection, event: EventEnvelope) -> None:
        payload = event.payload
        self.store.execute(
            conn,
            """INSERT INTO rm_cost_ledger(run_id,model_calls,input_tokens,output_tokens,cost_usd,updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT (run_id) DO UPDATE SET
              model_calls=rm_cost_ledger.model_calls+1,
              input_tokens=rm_cost_ledger.input_tokens+?,
              output_tokens=rm_cost_ledger.output_tokens+?,
              cost_usd=rm_cost_ledger.cost_usd+?,
              updated_at=excluded.updated_at""",
            (
                event.run_id,
                1,
                int(payload.get("input_tokens", 0)),
                int(payload.get("output_tokens", 0)),
                float(payload.get("estimated_cost_usd", 0.0)),
                event.occurred_at,
                int(payload.get("input_tokens", 0)),
                int(payload.get("output_tokens", 0)),
                float(payload.get("estimated_cost_usd", 0.0)),
            ),
        )

    # Queries ------------------------------------------------------------------------
    def run_summary(self, run_id: str) -> dict[str, Any] | None:
        with self.store.read_connection() as conn:
            row = self.store.fetchone(
                conn, "SELECT * FROM rm_run_summary WHERE run_id=?", (run_id,)
            )
        return None if row is None else dict(row)

    def transcript(self, run_id: str, limit: int = 500) -> list[dict[str, Any]]:
        with self.store.read_connection() as conn:
            rows = self.store.fetchall(
                conn,
                "SELECT * FROM rm_transcript WHERE run_id=? ORDER BY sequence LIMIT ?",
                (run_id, limit),
            )
        return [dict(row) for row in rows]

    def task_board(self, run_id: str) -> list[dict[str, Any]]:
        with self.store.read_connection() as conn:
            rows = self.store.fetchall(
                conn,
                "SELECT * FROM rm_task_board WHERE run_id=? ORDER BY updated_at, task_id",
                (run_id,),
            )
        return [dict(row) for row in rows]

    def approvals(self, run_id: str | None = None) -> list[dict[str, Any]]:
        with self.store.read_connection() as conn:
            if run_id is None:
                rows = self.store.fetchall(
                    conn, "SELECT * FROM rm_approval_queue ORDER BY created_at"
                )
            else:
                rows = self.store.fetchall(
                    conn,
                    "SELECT * FROM rm_approval_queue WHERE run_id=? ORDER BY created_at",
                    (run_id,),
                )
        return [dict(row) for row in rows]

    def cost(self, run_id: str) -> dict[str, Any] | None:
        with self.store.read_connection() as conn:
            row = self.store.fetchone(
                conn, "SELECT * FROM rm_cost_ledger WHERE run_id=?", (run_id,)
            )
        return None if row is None else dict(row)

    def offset(self) -> int:
        return self.store.get_projector_offset(self.name)


class ReadModelProjectorService:
    """Runs the projector for the lifetime of the API process.

    The projector used to exist without anything starting it, which is why the
    read models stayed empty in every deployment. Projection is blocking database
    work, so each batch runs in a worker thread instead of on the event loop —
    the first drain after an upgrade may have to catch up on the whole journal.
    """

    def __init__(
        self,
        store: SqlStore,
        poll_seconds: float = 0.5,
        batch_size: int = 200,
        name: str = OUTBOX_CONSUMER_READ_MODELS,
    ) -> None:
        self.store = store
        self.poll_seconds = poll_seconds
        self.batch_size = batch_size
        self.projector = ReadModelProjector(store, name=name, owner=default_owner("api"))
        self._task: asyncio.Task[None] | None = None
        self._last_error: str | None = None
        self._projected = 0

    async def start(self) -> None:
        if self._task is not None:
            return
        backfilled = await asyncio.to_thread(self.projector.ensure_registered)
        if backfilled:
            _logger.info("read-model projector registered with %s event(s) of backlog", backfilled)
        self._task = asyncio.create_task(self._run(), name="read-model-projector")

    async def _run(self) -> None:
        while True:
            try:
                projected = await asyncio.to_thread(self.projector.run_once, self.batch_size)
                self._projected += projected
                if projected:
                    self._last_error = None
                await asyncio.sleep(0 if projected else self.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # keep the batch pending and retry
                self._last_error = str(error)
                _logger.exception("read-model projection batch failed")
                await asyncio.sleep(1)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                self.store.release_consumer_lease, self.projector.name, self.projector.owner
            )

    async def health(self) -> dict[str, Any]:
        status = await asyncio.to_thread(self.store.outbox_consumer_status, self.projector.name)
        current = status[0] if status else None
        return {
            "running": self._task is not None and not self._task.done(),
            "consumer": self.projector.name,
            "owner": self.projector.owner,
            "projected": self._projected,
            "pending": 0 if current is None else current.pending,
            "last_global_sequence": 0 if current is None else current.last_global_sequence,
            "lease_owner": None if current is None else current.lease_owner,
            "last_error": self._last_error,
        }


def _summarize(event: EventEnvelope) -> str:
    payload = event.payload
    for key in ("title", "content", "reason", "goal", "name", "message", "model", "state"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:280]
    return event.event_kind


__all__ = [
    "PROJECTION_TABLES",
    "ProjectorLeaseUnavailable",
    "ReadModelProjector",
    "ReadModelProjectorService",
    "default_owner",
]
