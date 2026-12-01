"""Commit-order visibility for cursors over ``events.global_sequence``.

``global_sequence`` is an IDENTITY column. PostgreSQL allocates the number when
the row is INSERTed and publishes it when the owning transaction COMMITs, and
those two orders are not the same: two overlapping appends can take 5 and 6 with
6 committing first. A reader that treats "the highest sequence I can currently
see" as a high-water mark and never looks below it again therefore drops 5 —
permanently, silently, with the journal itself intact.

Only ``global_sequence`` is exposed to this. A single run's ``sequence`` is
allocated under ``pg_advisory_xact_lock`` held until commit (``postgres.py``
``_lock_event_chain``), so within one chain allocation order *is* commit order.

The safe rule is not "which sequences can I see" but "which sequences can no
longer gain a predecessor". A :class:`CommitHorizon` answers that:

    ``refresh()`` returns the largest ``global_sequence`` for which a read taken
    *after this call returns* is guaranteed to be complete.

The ordering in that sentence is the whole contract. A horizon established from
a snapshot taken *after* a read says nothing about that read — a transaction can
commit in between — which is why :class:`SettledEventReader` always refreshes,
then reads, then delivers only up to the refreshed bound.

Two adapters, two horizons:

* ``LocalStore`` (SQLite) holds a process-wide re-entrant lock for the whole of
  ``transaction()`` and opens each one ``BEGIN IMMEDIATE``, so writers cannot
  overlap at all and everything visible is settled.
* ``PostgresStore`` uses the transaction-visibility horizon: a sequence observed
  at time *t* is settled once every transaction that held an xid at *t* has
  finished, which ``pg_snapshot_xmin`` reports directly.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from punty.events.models import EventEnvelope
from punty.store.base import SqlStore

_logger = logging.getLogger(__name__)

#: A horizon that bounds nothing: every visible sequence is deliverable.
UNBOUNDED = sys.maxsize

#: One statement, one snapshot. ``xmin`` is the lowest still-running xid and
#: ``xmax`` the first not-yet-assigned one, so ``xmin == xmax`` means nothing was
#: in flight when the snapshot was taken. Cast through ``text`` because ``xid8``
#: has no portable driver mapping.
_SNAPSHOT_SQL = (
    "WITH s AS (SELECT pg_current_snapshot() AS snap) "
    "SELECT pg_snapshot_xmin(snap)::text AS xid_floor, "
    "pg_snapshot_xmax(snap)::text AS xid_ceiling FROM s"
)

#: How long a reader may withhold a page before the stall is worth an operator's
#: attention. A stall means a writer has held a transaction open that long; it is
#: bounded by ``idle_in_transaction_session_timeout`` and it is never data loss.
WITHHOLD_WARN_SECONDS = 5.0


class CommitHorizon:
    """How far a cursor may advance without outrunning commit order."""

    def refresh(self) -> int:
        """The largest sequence a read taken *after this call* is complete for."""
        raise NotImplementedError

    def observe(self, high_water: int) -> None:
        """Record a sequence seen by the read that just finished.

        Must be called after the read, never before: the bound it records has to
        cover every transaction that could still be holding a lower sequence.
        """
        raise NotImplementedError


class SerializedWriterHorizon(CommitHorizon):
    """For an adapter whose writers cannot overlap, so nothing arrives late."""

    def refresh(self) -> int:
        return UNBOUNDED

    def observe(self, high_water: int) -> None:
        return None


@dataclass(frozen=True)
class _Mark:
    """A high-water mark and the xid ceiling that has to clear before it counts."""

    high_water: int
    xid_ceiling: int


class SnapshotCommitHorizon(CommitHorizon):
    """PostgreSQL transaction visibility.

    A transaction that allocated a sequence at or below ``high_water`` had
    already taken its xid when the snapshot behind :meth:`observe` was taken, so
    its xid is below that snapshot's ``xmax``. Once a later snapshot reports an
    ``xmin`` at or above that ceiling, every one of those transactions has ended
    — committed or aborted — and a read taken from then on cannot miss one.
    """

    def __init__(self, store: SqlStore) -> None:
        self._store = store
        self._settled = 0
        self._pending: _Mark | None = None

    def refresh(self) -> int:
        pending = self._pending
        if pending is None:
            return self._settled
        xid_floor, _ceiling = self._snapshot()
        if pending.xid_ceiling <= xid_floor:
            self._settled = max(self._settled, pending.high_water)
            self._pending = None
        return self._settled

    def observe(self, high_water: int) -> None:
        # An outstanding mark is kept rather than replaced: it settles sooner and
        # so releases a prefix sooner, and one mark bounds the state this holds.
        if high_water <= self._settled or self._pending is not None:
            return
        xid_floor, xid_ceiling = self._snapshot()
        if xid_floor >= xid_ceiling:
            # Nothing was in flight, so nothing can still be holding a lower
            # sequence. Valid for the next read, not for the one just taken.
            self._settled = high_water
            return
        self._pending = _Mark(high_water, xid_ceiling)

    def _snapshot(self) -> tuple[int, int]:
        with self._store.read_connection() as conn:
            row = self._store.fetchone(conn, _SNAPSHOT_SQL)
        if row is None:  # pragma: no cover - the statement always yields one row
            raise RuntimeError("pg_current_snapshot() returned no row")
        return int(row["xid_floor"]), int(row["xid_ceiling"])


def commit_horizon(store: SqlStore) -> CommitHorizon:
    """Pick the horizon this adapter can actually support.

    The probe is a capability question asked of the live connection rather than
    an ``isinstance`` check, so a future adapter is classified by what it can do.
    Anything that answers ``pg_current_snapshot()`` gets the precise horizon;
    anything else is assumed to serialise its writers the way ``LocalStore``
    does, and that assumption is logged rather than left implicit.
    """

    try:
        with store.read_connection() as conn:
            store.fetchone(conn, _SNAPSHOT_SQL)
    except Exception as error:  # noqa: BLE001 - any failure means "no snapshot support"
        _logger.debug(
            "%s has no transaction-visibility horizon (%s); assuming serialised writers",
            type(store).__name__,
            error,
        )
        return SerializedWriterHorizon()
    return SnapshotCommitHorizon(store)


@dataclass(frozen=True)
class SettledPage:
    """One page of a stream: what may be delivered, and what is being held back."""

    events: list[EventEnvelope]
    withheld: bool


class SettledEventReader:
    """A ``global_sequence`` cursor that cannot skip a late-committing event.

    The cursor only ever advances over sequences the horizon has settled, so a
    transaction that commits out of allocation order is still delivered, in
    order. When the horizon has not caught up the page is withheld rather than
    skipped: the stream lags, visibly, instead of losing an event silently.
    """

    def __init__(
        self,
        store: SqlStore,
        read: Callable[[int, int], list[EventEnvelope]],
        *,
        start: int = 0,
        label: str = "event stream",
    ) -> None:
        self.cursor = start
        self._read = read
        self._horizon = commit_horizon(store)
        self._label = label
        self._withheld_since: float | None = None
        self._warned = False

    def next_page(self, limit: int) -> SettledPage:
        # Refresh first, read second. A horizon refreshed *after* the read would
        # say nothing about it: a writer can commit in between.
        settled = self._horizon.refresh()
        events = self._read(self.cursor, limit)
        if not events:
            # Nothing above the cursor is visible, so no outstanding mark can be
            # describing an event this page should have carried.
            self._clear_withheld()
            return SettledPage(events=[], withheld=False)
        high_water = events[-1].global_sequence
        deliverable = [event for event in events if event.global_sequence <= settled]
        if deliverable:
            self.cursor = deliverable[-1].global_sequence
        if len(deliverable) == len(events):
            self._clear_withheld()
            return SettledPage(events=deliverable, withheld=False)
        self._horizon.observe(high_water)
        self._note_withheld(high_water)
        return SettledPage(events=deliverable, withheld=True)

    def _note_withheld(self, high_water: int) -> None:
        now = time.monotonic()
        if self._withheld_since is None:
            self._withheld_since = now
            return
        if self._warned or now - self._withheld_since < WITHHOLD_WARN_SECONDS:
            return
        self._warned = True
        _logger.warning(
            "%s is holding back events %s..%s: a writer has held a transaction open for "
            "%.1fs, and delivering past it would skip whatever it commits",
            self._label,
            self.cursor + 1,
            high_water,
            now - self._withheld_since,
        )

    def _clear_withheld(self) -> None:
        self._withheld_since = None
        self._warned = False


__all__ = [
    "UNBOUNDED",
    "WITHHOLD_WARN_SECONDS",
    "CommitHorizon",
    "SerializedWriterHorizon",
    "SettledEventReader",
    "SettledPage",
    "SnapshotCommitHorizon",
    "commit_horizon",
]
