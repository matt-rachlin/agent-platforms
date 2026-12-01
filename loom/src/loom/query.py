"""Read-side query surface over the event log — find, grep, aggregate.

The store deliberately ships only ``list_runs(limit)`` + per-run ``replay``;
this module is the *read foundation* on top of the same ``events`` table:

* :func:`find_runs` — filter the run index by status / agent / time window /
  free text, newest-activity first. Status is derived in SQL from each run's
  **last lifecycle event** (``RunStarted``/``RunPaused``/``RunResumed``/
  ``RunFinished``/``RunErrored``) — the exact transition table
  :func:`loom.store.apply_event` folds, without replaying whole logs.
* :func:`search_events` — cross-run substring search (payload / type / source),
  optionally narrowed to a run, an event type, or a source.
* :func:`run_aggregates` — one run's per-type counts, estimated token in/out +
  cost (via :mod:`loom.stats`), LLM turn count, and wall-clock duration.
* :func:`ensure_indexes` — idempotent read-path indexes: ``events(ts)`` always,
  plus a pg_trgm GIN index over ``payload::text`` (serves the ``ILIKE``
  substring searches above) when the extension is available.

Owns its own psycopg connections via :func:`loom.store.default_dsn` — it never
touches the write path. CLI wiring: :func:`register` mounts ``loom runs`` and
``loom grep`` onto the typer app (same pattern as :mod:`loom.fork`).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import typer

from loom.events import Event, EventType
from loom.stats import tally_events
from loom.store import RunStatus, RunSummary, default_dsn, project

# --------------------------------------------------------------------------- #
# Status derivation — the lifecycle transition table, in SQL form
# --------------------------------------------------------------------------- #

#: Event types that move a run's coarse status (mirrors ``apply_event``).
_LIFECYCLE_TYPES: tuple[EventType, ...] = (
    EventType.RUN_STARTED,
    EventType.RUN_PAUSED,
    EventType.RUN_RESUMED,
    EventType.RUN_FINISHED,
    EventType.RUN_ERRORED,
)

#: ``status → the lifecycle event types whose last occurrence yields it``.
_STATUS_EVENTS: dict[RunStatus, tuple[EventType, ...]] = {
    RunStatus.RUNNING: (EventType.RUN_STARTED, EventType.RUN_RESUMED),
    RunStatus.PAUSED: (EventType.RUN_PAUSED,),
    RunStatus.FINISHED: (EventType.RUN_FINISHED,),
    RunStatus.ERRORED: (EventType.RUN_ERRORED,),
}

#: ``last lifecycle event type → status`` (the inverse view, for result rows).
_LIFECYCLE_STATUS: dict[str, RunStatus] = {
    EventType.RUN_STARTED.value: RunStatus.RUNNING,
    EventType.RUN_RESUMED.value: RunStatus.RUNNING,
    EventType.RUN_PAUSED.value: RunStatus.PAUSED,
    EventType.RUN_FINISHED.value: RunStatus.FINISHED,
    EventType.RUN_ERRORED.value: RunStatus.ERRORED,
}


def _like_pattern(text: str) -> str:
    """``%…%`` ILIKE pattern with LIKE metacharacters escaped — grep semantics.

    A literal ``%`` / ``_`` in the query must match itself, never act as a
    wildcard (backslash is Postgres's default LIKE escape character).
    """
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _connect(dsn: str | None = None) -> psycopg.Connection[Any]:
    return psycopg.connect(dsn or default_dsn())


def _event_from_row(row: tuple[Any, ...]) -> Event:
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


_EVENT_COLUMNS = "run_id, seq, id, type, source, caused_by, request_hash, ts, payload"


# --------------------------------------------------------------------------- #
# find_runs — the filterable run index
# --------------------------------------------------------------------------- #

# One round-trip: per-run activity stats + the last lifecycle / RunStarted /
# confirmation events (DISTINCT ON … ORDER BY seq DESC = "last one wins",
# matching the projection's fold order). Placeholders: lifecycle list,
# RunStarted value, confirmation list — then the dynamic WHERE, then LIMIT.
_FIND_RUNS_SQL = """
WITH runs AS (
    SELECT run_id,
           MAX(ts)  AS updated_at,
           MAX(seq) AS last_seq,
           COUNT(*) AS event_count
    FROM events
    GROUP BY run_id
),
lifecycle AS (
    SELECT DISTINCT ON (run_id) run_id, type AS last_lifecycle
    FROM events
    WHERE type = ANY(%s)
    ORDER BY run_id, seq DESC
),
started AS (
    SELECT DISTINCT ON (run_id) run_id,
           payload->>'agent'              AS agent,
           COALESCE(payload->>'goal', '') AS goal
    FROM events
    WHERE type = %s
    ORDER BY run_id, seq DESC
),
confirmation AS (
    SELECT DISTINCT ON (run_id) run_id, type AS last_confirmation
    FROM events
    WHERE type = ANY(%s)
    ORDER BY run_id, seq DESC
)
SELECT r.run_id,
       l.last_lifecycle,
       s.agent,
       COALESCE(s.goal, ''),
       r.event_count,
       r.last_seq,
       COALESCE(c.last_confirmation = %s, FALSE),
       r.updated_at
FROM runs r
LEFT JOIN lifecycle    l USING (run_id)
LEFT JOIN started      s USING (run_id)
LEFT JOIN confirmation c USING (run_id)
"""


def find_runs(
    *,
    status: RunStatus | str | None = None,
    agent: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    text: str | None = None,
    limit: int = 50,
    dsn: str | None = None,
) -> list[RunSummary]:
    """Filter the run index; newest last-activity first.

    - ``status`` — a :class:`~loom.store.RunStatus` (or its string value),
      derived from each run's last lifecycle event; ``idle`` matches runs with
      no lifecycle event at all.
    - ``agent`` — exact match on the (last) ``RunStarted`` payload's ``agent``.
    - ``since`` / ``until`` — bound the run's **last activity** timestamp
      (naive datetimes are read in the session timezone; pass aware ones).
    - ``text`` — free-text substring (case-insensitive): matches the run id or
      any of the run's event payloads.

    Raises :class:`ValueError` for an unknown ``status`` string. Returns
    :class:`~loom.store.RunSummary` rows — the same shape ``list_runs`` yields,
    derived here without replaying whole logs.
    """
    params: list[Any] = [
        [t.value for t in _LIFECYCLE_TYPES],
        EventType.RUN_STARTED.value,
        [EventType.CONFIRMATION_REQUESTED.value, EventType.CONFIRMATION_RESOLVED.value],
        EventType.CONFIRMATION_REQUESTED.value,
    ]
    clauses: list[str] = []
    if status is not None:
        st = RunStatus(status)
        if st is RunStatus.IDLE:
            clauses.append("l.last_lifecycle IS NULL")
        else:
            clauses.append("l.last_lifecycle = ANY(%s)")
            params.append([t.value for t in _STATUS_EVENTS[st]])
    if agent is not None:
        clauses.append("s.agent = %s")
        params.append(agent)
    if since is not None:
        clauses.append("r.updated_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("r.updated_at <= %s")
        params.append(until)
    if text is not None:
        pattern = _like_pattern(text)
        clauses.append(
            "(r.run_id ILIKE %s OR EXISTS ("
            "SELECT 1 FROM events e WHERE e.run_id = r.run_id AND e.payload::text ILIKE %s))"
        )
        params.extend([pattern, pattern])

    sql = _FIND_RUNS_SQL
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY r.updated_at DESC LIMIT %s"
    params.append(limit)

    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql, params)  # composed from fixed fragments; values bound
        rows = cur.fetchall()
    return [
        RunSummary(
            run_id=row[0],
            status=_LIFECYCLE_STATUS.get(row[1], RunStatus.IDLE),
            agent=row[2],
            goal=row[3],
            event_count=row[4],
            last_seq=row[5],
            awaiting_confirmation=row[6],
            updated_at=row[7],
        )
        for row in rows
    ]


# --------------------------------------------------------------------------- #
# search_events — cross-run grep
# --------------------------------------------------------------------------- #


def search_events(
    query: str,
    *,
    run_id: str | None = None,
    type: EventType | str | None = None,  # named for the events column it filters
    source: str | None = None,
    limit: int = 200,
    dsn: str | None = None,
) -> list[Event]:
    """Cross-run event grep: case-insensitive substring over payload/type/source.

    ``run_id`` / ``type`` / ``source`` are exact narrowing filters (``type``
    accepts an :class:`~loom.events.EventType` or its string value; an unknown
    string raises :class:`ValueError`). Newest events first, capped at
    ``limit``. LIKE wildcards in ``query`` are escaped — a literal ``%``
    matches itself.
    """
    pattern = _like_pattern(query)
    clauses = ["(payload::text ILIKE %s OR type ILIKE %s OR source ILIKE %s)"]
    params: list[Any] = [pattern, pattern, pattern]
    if run_id is not None:
        clauses.append("run_id = %s")
        params.append(run_id)
    if type is not None:
        clauses.append("type = %s")
        params.append(EventType(type).value)
    if source is not None:
        clauses.append("source = %s")
        params.append(source)
    sql = (
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE "  # noqa: S608 - fixed fragments
        + " AND ".join(clauses)
        + " ORDER BY ts DESC, run_id, seq DESC LIMIT %s"
    )
    params.append(limit)
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return [_event_from_row(row) for row in cur.fetchall()]


# --------------------------------------------------------------------------- #
# run_aggregates — one run's numbers
# --------------------------------------------------------------------------- #


def run_aggregates(run_id: str, *, dsn: str | None = None) -> dict[str, Any]:
    """Per-run aggregate view: counts by type, tokens/cost, turns, duration.

    Token in/out and cost are the :mod:`loom.stats` *estimates* (≈4 chars/token,
    prefix-matched model prices) — never billing numbers. ``turns`` counts LLM
    responses (the chat-loop turns that actually completed). An unknown run
    returns the zeroed shape (``event_count == 0``) rather than raising.
    """
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE run_id = %s ORDER BY seq",  # noqa: S608
            (run_id,),
        )
        events = [_event_from_row(row) for row in cur.fetchall()]
    state = project(events)
    tally = tally_events(events)
    counts: dict[str, int] = {}
    for ev in events:
        counts[ev.type.value] = counts.get(ev.type.value, 0) + 1
    started_at = events[0].timestamp if events else None
    updated_at = events[-1].timestamp if events else None
    duration_s = (
        (updated_at - started_at).total_seconds()
        if started_at is not None and updated_at is not None
        else 0.0
    )
    return {
        "run_id": run_id,
        "event_count": len(events),
        "counts": counts,
        "status": state.status.value,
        "agent": state.agent,
        "goal": state.goal,
        "turns": counts.get(EventType.LLM_RESPONDED.value, 0),
        "tokens_in": tally.tokens_in,
        "tokens_out": tally.tokens_out,
        "total_tokens": tally.total_tokens,
        "cost_usd": tally.cost_usd,
        "llm_requests": tally.requests,
        "llm_responses": tally.responses,
        "cached_responses": tally.cached_responses,
        "started_at": started_at,
        "updated_at": updated_at,
        "duration_s": duration_s,
    }


# --------------------------------------------------------------------------- #
# ensure_indexes — the read-path indexes
# --------------------------------------------------------------------------- #


def ensure_indexes(*, dsn: str | None = None) -> list[str]:
    """Create the read-path indexes if absent (idempotent; safe to re-run).

    Always ensures ``events_ts_idx`` on ``events(ts)`` (the ORDER BY / time
    window queries above). Additionally tries a pg_trgm GIN index over
    ``payload::text`` (``events_payload_trgm_idx``) — the index that actually
    serves the ``ILIKE`` substring searches; skipped silently when the
    ``pg_trgm`` extension can't be created (missing / no privilege). Returns
    the names of the indexes ensured this call.
    """
    ensured: list[str] = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("CREATE INDEX IF NOT EXISTS events_ts_idx ON events (ts)")
        ensured.append("events_ts_idx")
        try:
            with conn.transaction():  # savepoint: a failure can't poison the commit
                cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS events_payload_trgm_idx "
                    "ON events USING gin ((payload::text) gin_trgm_ops)"
                )
            ensured.append("events_payload_trgm_idx")
        except psycopg.Error:
            pass  # pg_trgm unavailable — substring search still works, unindexed
    return ensured


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (fork.py pattern)
# --------------------------------------------------------------------------- #

_RELATIVE_RE = re.compile(r"^(\d+)([smhdw])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_when(value: str) -> datetime:
    """Parse a CLI time bound: relative (``30m``/``2h``/``1d``) or ISO-8601.

    Relative values mean "that long ago". Naive ISO datetimes are taken as
    local time. Raises :class:`ValueError` for anything unparseable.
    """
    raw = value.strip()
    m = _RELATIVE_RE.match(raw)
    if m:
        seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)]
        return datetime.now(UTC) - timedelta(seconds=seconds)
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(
            f"unparseable time {value!r} — use ISO-8601 or a relative window like 30m/2h/1d"
        ) from exc
    return dt if dt.tzinfo is not None else dt.astimezone()


def _fmt_when(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S") if dt is not None else "-"


def _truncate(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def register(app: typer.Typer) -> None:
    """Mount the read-surface commands (``loom runs`` / ``loom grep``) on ``app``."""

    @app.command()
    def runs(
        status: str = typer.Option(
            "", "--status", help="Filter: idle | running | paused | finished | errored."
        ),
        agent: str = typer.Option("", "--agent", help="Filter: exact RunStarted agent name."),
        since: str = typer.Option(
            "", "--since", help="Last activity at/after this time (ISO-8601 or 30m/2h/1d ago)."
        ),
        until: str = typer.Option(
            "", "--until", help="Last activity at/before this time (ISO-8601 or 30m/2h/1d ago)."
        ),
        grep: str = typer.Option(
            "", "--grep", help="Free-text substring over run ids + event payloads."
        ),
        limit: int = typer.Option(50, "--limit", help="Max runs to list."),
    ) -> None:
        """List/filter runs from the event log — the searchable run index.

        Newest activity first. Status is derived from each run's last
        lifecycle event, so this never replays whole logs.
        """
        try:
            since_dt = parse_when(since) if since else None
            until_dt = parse_when(until) if until else None
            hits = find_runs(
                status=status or None,
                agent=agent or None,
                since=since_dt,
                until=until_dt,
                text=grep or None,
                limit=limit,
            )
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc

        if not hits:
            typer.echo("(no matching runs)")
            return
        typer.echo(
            f"{'RUN_ID':36} {'STATUS':9} {'AGENT':16} {'EVENTS':>6} {'AWAIT':5} {'UPDATED':19} GOAL"
        )
        for h in hits:
            typer.echo(
                f"{_truncate(h.run_id, 36):36} {h.status.value:9} "
                f"{_truncate(h.agent or '-', 16):16} {h.event_count:>6} "
                f"{'yes' if h.awaiting_confirmation else '-':5} "
                f"{_fmt_when(h.updated_at):19} {_truncate(h.goal, 40)}"
            )

    @app.command()
    def grep(
        text: str = typer.Argument(..., help="Substring to search (payload / type / source)."),
        type_: str = typer.Option("", "--type", help="Filter: exact event type (e.g. RunErrored)."),
        source: str = typer.Option(
            "", "--source", help="Filter: exact source (orchestrator | worker:<id> | human | …)."
        ),
        run: str = typer.Option("", "--run", help="Filter: only this run's events."),
        limit: int = typer.Option(200, "--limit", help="Max events to print."),
    ) -> None:
        """Cross-run event grep over the durable log (newest first)."""
        try:
            hits = search_events(
                text,
                run_id=run or None,
                type=type_ or None,
                source=source or None,
                limit=limit,
            )
        except ValueError as exc:
            known = ", ".join(t.value for t in EventType)
            typer.echo(f"{exc} — known types: {known}", err=True)
            raise typer.Exit(code=2) from exc

        if not hits:
            typer.echo("(no matching events)")
            return
        for ev in hits:
            payload = json.dumps(ev.payload, default=str)
            if len(payload) > 100:
                payload = payload[:99] + "…"
            typer.echo(
                f"{_fmt_when(ev.timestamp)} {ev.run_id:36} seq={ev.seq:<4} "
                f"{ev.type.value:20} src={ev.source:14} {payload}"
            )
