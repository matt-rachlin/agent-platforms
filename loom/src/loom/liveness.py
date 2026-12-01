"""Liveness + reaping — detect and reconcile orphaned runs.

A worker that dies without appending a terminal fact (``kill -9``, OOM, host
reboot) leaves its run's projection ``running`` forever: nothing in the log
says it stopped, and the log is the only truth. This module closes that gap
*without any schema change*, using the machinery that already exists:

* **Staleness is derived, not stored.** A run's ``updated_at`` (the timestamp
  of its latest event, surfaced on :class:`~loom.store.RunSummary`) is a
  heartbeat for free — every worker step appends an event. An *active* run
  (``running`` / ``paused``) whose log hasn't moved for ``threshold_s`` is
  presumed orphaned. :func:`stale_runs` finds them; :func:`liveness_report`
  renders age + status for surfacing.

* **Reaping is just another fact.** :func:`reap` appends a terminal
  ``RunErrored`` (``error="orphaned: …"``, ``source="janitor"``) so the
  ordinary projection flips the run to ``errored``. Idempotent: a run already
  in a terminal state is never double-reaped (returns ``None``).

**Why not** ``store.list_runs`` / ``store.project``: both run every payload
through the strict typed-payload validators (``extra="forbid"``), so a single
historical event whose payload carries an extra field (they exist in the wild
— e.g. a ``ConfirmationResolved`` with a ``by`` annotation) raises and kills
the whole scan. A janitor has to survive every run it walks past, so status
here is folded from the event **envelope only** (``type`` + raw payload
dicts) — the same transition table as ``apply_event``, minus the validation.

CLI wiring: :func:`register` mounts ``loom liveness`` (list active runs +
staleness) and ``loom reap`` (reap all stale, or one run id; ``--dry-run``)
onto the typer app — same pattern as :mod:`loom.fork` / :mod:`loom.policy`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import typer

from loom.events import Event, EventType
from loom.store import EventStore, RunStatus, RunSummary

#: Source string stamped on reap events — the janitor is its own actor in the
#: log, distinct from orchestrator/worker/human/controller, so an audit can
#: tell "the worker errored" from "the janitor presumed the worker dead".
SOURCE_JANITOR = "janitor"

#: Statuses that mean "a worker is (supposedly) attached to this run".
ACTIVE_STATUSES: frozenset[RunStatus] = frozenset({RunStatus.RUNNING, RunStatus.PAUSED})

#: How many recent runs to scan when deriving staleness. The index query
#: orders by latest activity, newest first — a scan window, not a correctness
#: limit.
DEFAULT_SCAN_LIMIT = 200


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _age_seconds(summary: RunSummary, now: datetime) -> float | None:
    """Seconds since the run's last event, or ``None`` if it has no timestamp."""
    updated = summary.updated_at
    if updated is None:
        return None
    if updated.tzinfo is None:  # defensive: timestamptz normally comes back aware
        updated = updated.replace(tzinfo=UTC)
    return (now - updated).total_seconds()


# --------------------------------------------------------------------------- #
# Envelope-level summaries (validation-proof — see module docstring)
# --------------------------------------------------------------------------- #


def _run_index(store: EventStore, *, limit: int, before: datetime | None = None) -> list[str]:
    """Run ids by latest activity (newest first), optionally only those whose
    latest event is at or before ``before`` — the cheap SQL pre-filter that
    keeps a stale sweep from replaying every fresh run in the store."""
    sql = "SELECT run_id, MAX(ts) AS latest FROM events GROUP BY run_id"
    params: tuple[Any, ...]
    if before is not None:
        sql += " HAVING MAX(ts) <= %s ORDER BY latest DESC LIMIT %s"
        params = (before, limit)
    else:
        sql += " ORDER BY latest DESC LIMIT %s"
        params = (limit,)
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return [str(r[0]) for r in cur.fetchall()]


def _fold_summary(run_id: str, events: list[Event]) -> RunSummary:
    """Fold a log into a :class:`RunSummary` from the envelope only.

    Same status/confirmation transition table as ``loom.store.apply_event``,
    but payloads are read as plain dicts — a malformed historical payload can
    never raise, so the janitor's view of "is this run active?" is total.
    """
    status = RunStatus.IDLE
    agent: str | None = None
    goal = ""
    awaiting = False
    for ev in events:
        match ev.type:
            case EventType.RUN_STARTED:
                status = RunStatus.RUNNING
                raw_agent = ev.payload.get("agent")
                agent = str(raw_agent) if raw_agent is not None else None
                goal = str(ev.payload.get("goal", ""))
            case EventType.RUN_PAUSED:
                status = RunStatus.PAUSED
            case EventType.RUN_RESUMED:
                status = RunStatus.RUNNING
            case EventType.RUN_FINISHED:
                status = RunStatus.FINISHED
            case EventType.RUN_ERRORED:
                status = RunStatus.ERRORED
            case EventType.CONFIRMATION_REQUESTED:
                awaiting = True
            case EventType.CONFIRMATION_RESOLVED:
                awaiting = False
            case _:
                pass
    return RunSummary(
        run_id=run_id,
        status=status,
        agent=agent,
        goal=goal,
        event_count=len(events),
        last_seq=events[-1].seq if events else -1,
        awaiting_confirmation=awaiting,
        updated_at=events[-1].timestamp if events else None,
    )


def _active_summaries(
    store: EventStore, *, limit: int, before: datetime | None = None
) -> list[RunSummary]:
    """Summaries of every running/paused run in the scan window."""
    out: list[RunSummary] = []
    for rid in _run_index(store, limit=limit, before=before):
        summary = _fold_summary(rid, store.replay(rid))
        if summary.status in ACTIVE_STATUSES:
            out.append(summary)
    return out


def stale_runs(
    store: EventStore,
    *,
    threshold_s: float,
    now: datetime | None = None,
    limit: int = DEFAULT_SCAN_LIMIT,
) -> list[RunSummary]:
    """Active runs (running/paused) with no event for at least ``threshold_s``.

    Staleness is derived from ``RunSummary.updated_at`` (the run's latest event
    timestamp) — no schema change, no heartbeat table. ``now`` is injectable
    for tests and must be timezone-aware when supplied. Runs whose latest event
    is newer than the cutoff are filtered in SQL, so a sweep never replays the
    fresh majority.
    """
    moment = _now(now)
    cutoff = moment - timedelta(seconds=threshold_s)
    out: list[RunSummary] = []
    for summary in _active_summaries(store, limit=limit, before=cutoff):
        age = _age_seconds(summary, moment)
        if age is not None and age >= threshold_s:
            out.append(summary)
    return out


def liveness_report(
    store: EventStore,
    *,
    threshold_s: float,
    now: datetime | None = None,
    limit: int = DEFAULT_SCAN_LIMIT,
) -> list[dict[str, Any]]:
    """Status + staleness age for every *active* run (the surfacing view).

    One dict per running/paused run: ``run_id``, ``status``, ``agent``,
    ``updated_at`` (ISO), ``age_s`` (seconds since last event), and ``stale``
    (whether ``age_s >= threshold_s``). JSON-serializable by construction.
    """
    moment = _now(now)
    report: list[dict[str, Any]] = []
    for summary in _active_summaries(store, limit=limit):
        age = _age_seconds(summary, moment)
        report.append(
            {
                "run_id": summary.run_id,
                "status": summary.status.value,
                "agent": summary.agent,
                "updated_at": summary.updated_at.isoformat() if summary.updated_at else None,
                "age_s": round(age, 3) if age is not None else None,
                "stale": age is not None and age >= threshold_s,
                "threshold_s": threshold_s,
            }
        )
    return report


def reap(
    store: EventStore,
    run_id: str,
    *,
    source: str = SOURCE_JANITOR,
    reason: str = "orphaned: worker presumed dead",
) -> Event | None:
    """Append a terminal ``RunErrored`` fact so the projection flips to errored.

    Idempotent: if the run is already terminal (``finished`` / ``errored``) —
    or has no events at all — nothing is appended and ``None`` is returned, so
    a janitor racing a clean shutdown (or itself) never double-reaps. Returns
    the stored event when a reap actually happened.
    """
    events = store.replay(run_id)
    if not events:
        return None  # unknown run — reaping would *create* a log, not close one
    if _fold_summary(run_id, events).status not in ACTIVE_STATUSES:
        return None
    return store.append_event(
        Event.new(
            run_id,
            EventType.RUN_ERRORED,
            source,
            {"error": reason},
            caused_by=events[-1].id,
        )
    )


def reap_stale(
    store: EventStore,
    *,
    threshold_s: float,
    now: datetime | None = None,
    source: str = SOURCE_JANITOR,
    limit: int = DEFAULT_SCAN_LIMIT,
) -> list[Event]:
    """Reap every stale active run; return the ``RunErrored`` events appended.

    The error message records the derived evidence — ``"orphaned: no events
    for Ns (threshold Ts)"`` — so the log itself explains why the janitor
    declared the worker dead.
    """
    moment = _now(now)
    reaped: list[Event] = []
    for summary in stale_runs(store, threshold_s=threshold_s, now=moment, limit=limit):
        age = _age_seconds(summary, moment)
        age_s = int(age) if age is not None else 0
        ev = reap(
            store,
            summary.run_id,
            source=source,
            reason=f"orphaned: no events for {age_s}s (threshold {int(threshold_s)}s)",
        )
        if ev is not None:
            reaped.append(ev)
    return reaped


# --------------------------------------------------------------------------- #
# Duration parsing — `--older-than 1h` etc.
# --------------------------------------------------------------------------- #

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|m|h|d)?\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_duration(text: str) -> float:
    """Parse ``"90"``/``"90s"``/``"15m"``/``"1h"``/``"2d"`` into seconds.

    A bare number is seconds. Raises :class:`ValueError` on anything else.
    """
    match = _DURATION_RE.match(text)
    if match is None:
        raise ValueError(f"invalid duration {text!r} (expected e.g. 90, 90s, 15m, 1h, 2d)")
    value = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    return value * _UNIT_SECONDS[unit]


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (same pattern as fork/policy)
# --------------------------------------------------------------------------- #


def register(app: typer.Typer) -> None:
    """Mount ``loom liveness`` / ``loom reap`` on ``app`` (call from cli.py)."""

    @app.command()
    def liveness(
        threshold: str = typer.Option(
            "5m",
            "--threshold",
            help="Staleness threshold (e.g. 90s, 5m, 1h). Active runs older are flagged STALE.",
        ),
    ) -> None:
        """List active (running/paused) runs with their staleness age.

        A run's heartbeat is its own event log: `age` is the time since its
        last event. Runs at or past --threshold are marked STALE — candidates
        for `loom reap`.
        """
        try:
            threshold_s = parse_duration(threshold)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc

        store = EventStore()
        rows = liveness_report(store, threshold_s=threshold_s)
        if not rows:
            typer.echo("(no active runs)")
            return
        for row in rows:
            mark = "STALE" if row["stale"] else "ok"
            age = f"{row['age_s']:.0f}s" if row["age_s"] is not None else "n/a"
            typer.echo(
                f"{row['run_id']:40} {row['status']:8} age={age:>8}  "
                f"agent={row['agent'] or '-':16} [{mark}]"
            )

    @app.command("reap")
    def reap_cmd(
        run_id: str = typer.Argument(
            "", help="Reap this one run (default: reap every stale active run)."
        ),
        older_than: str = typer.Option(
            "1h",
            "--older-than",
            help="Staleness threshold for the reap-all sweep (e.g. 30m, 1h).",
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Show what would be reaped without appending anything."
        ),
    ) -> None:
        """Reap orphaned runs: append a terminal RunErrored (source=janitor).

        With a RUN_ID, reaps that run (no-op if already terminal). Without one,
        sweeps every active run whose log has been silent for --older-than.
        The projection flips to errored; nothing is deleted — the reap is just
        one more fact in the log.
        """
        try:
            threshold_s = parse_duration(older_than)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc

        store = EventStore()

        if run_id:
            if dry_run:
                summary = _fold_summary(run_id, store.replay(run_id))
                if summary.event_count == 0:
                    typer.echo(f"unknown run {run_id!r} — nothing to reap")
                elif summary.status in ACTIVE_STATUSES:
                    typer.echo(f"would reap {run_id} (status={summary.status.value})")
                else:
                    typer.echo(f"{run_id} already terminal (status={summary.status.value}) — no-op")
                return
            ev = reap(store, run_id)
            if ev is None:
                typer.echo(f"{run_id}: nothing to reap (unknown run or already terminal)")
            else:
                typer.echo(f"reaped {run_id} (seq={ev.seq}, source={ev.source})")
            return

        if dry_run:
            victims = stale_runs(store, threshold_s=threshold_s)
            if not victims:
                typer.echo("(no stale runs)")
                return
            for summary in victims:
                age = _age_seconds(summary, _now(None))
                typer.echo(
                    f"would reap {summary.run_id} (status={summary.status.value}, age={age:.0f}s)"
                    if age is not None
                    else f"would reap {summary.run_id} (status={summary.status.value})"
                )
            return

        reaped = reap_stale(store, threshold_s=threshold_s)
        if not reaped:
            typer.echo("(no stale runs)")
            return
        for ev in reaped:
            typer.echo(f"reaped {ev.run_id}: {ev.payload.get('error', '')}")
        typer.echo(f"{len(reaped)} run(s) reaped")
