"""Control audit — the steering-action ledger, projected read-only from the log.

Loom already records every *event*; this module answers the control question:
"show me every steering action taken against any agent — who did it, what kind,
which run, when, and whether it took effect or was denied."

No new writes, no schema change. The audit is a pure projection built on the
:class:`~loom.commands.CommandHandler` invariant (ADR-064 §6): the handler is
the **single writer** of command-derived facts, every fact it appends carries
the command's ``source`` (``human`` / ``controller``), and a policy-denied
command appends exactly one ``CommandRejected``. So the control audit is
precisely::

    every event whose source is in {human, controller}
        UNION  every CommandRejected event

Command → fact map this projection inverts (verified against
:meth:`loom.commands.CommandHandler.handle`; all facts carry ``source`` =
the command's source):

===============  ============================================================
kind             accepted fact (→ audit ``verdict="accepted"``)
===============  ============================================================
``pause``        ``RunPaused(reason)``
``resume``       ``RunResumed``
``inject``       ``MessageEmitted(role, text)``
``interrupt``    ``RunErrored(error="interrupted")``
``approve``      ``ConfirmationResolved(approved=True, note)``
``deny``         ``ConfirmationResolved(approved=False, note)``
``edit``         ``ActionEdited(name, args, source)``
``set_model``    ``ModelChanged(old_model, new_model, source)``
``kill_subtree`` ``SubtreeKilled(root_worker, source)``
*(any, denied)*  ``CommandRejected(command_kind, source, reason)`` → ``rejected``
===============  ============================================================

**Documented blind spots** — accepted commands that leave NO operator-sourced
trace, so the audit cannot see them (each is a handler no-op by design):

- ``query`` — read-only, never appends a fact (a *rejected* query is visible
  via its ``CommandRejected``).
- ``approve``/``deny`` with no confirmation pending — the handler returns no
  fact (the rule that stops an inject auto-approving).
- ``edit`` with no action name, ``set_model`` with no model, ``kill_subtree``
  with no root — validation no-ops, nothing appended.
- A command published to a run **no worker ever drains** (dead/finished run) —
  it sits unconsumed on the Valkey command stream; the log never hears of it.

Scoping note (not a blind spot): the worker's *unattended* fail-closed denial
writes ``ConfirmationResolved`` with a ``worker:<id>`` source — a runtime
policy outcome, not an operator action — so it is deliberately excluded here.

CLI wiring: :func:`register` mounts ``loom audit`` (single-run or cross-run
with ``--actor/--kind/--verdict/--run/--since``; ``--json`` for machines) —
same seam as :mod:`loom.query` / :mod:`loom.liveness`.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

import psycopg
import typer
from pydantic import BaseModel, ConfigDict

from loom.commands import CommandKind
from loom.events import (
    SOURCE_CONTROLLER,
    SOURCE_HUMAN,
    Event,
    EventType,
    worker_source,
)
from loom.query import parse_when
from loom.store import EventStore

#: The two operator sources whose events constitute accepted steering actions.
OPERATOR_SOURCES: tuple[str, ...] = (SOURCE_HUMAN, SOURCE_CONTROLLER)

#: Default cap for the cross-run scan (matches ``search_events``).
DEFAULT_LIMIT = 200

AuditVerdict = Literal["accepted", "rejected"]

#: ``accepted fact type → command kind`` — the inverse of the handler's map.
#: ``ConfirmationResolved`` is resolved separately (approve vs deny is in the
#: payload); ``CommandRejected`` carries its kind in ``payload.command_kind``.
_FACT_KIND: dict[EventType, str] = {
    EventType.RUN_PAUSED: CommandKind.PAUSE.value,
    EventType.RUN_RESUMED: CommandKind.RESUME.value,
    EventType.MESSAGE_EMITTED: CommandKind.INJECT.value,
    EventType.RUN_ERRORED: CommandKind.INTERRUPT.value,
    EventType.ACTION_EDITED: CommandKind.EDIT.value,
    EventType.MODEL_CHANGED: CommandKind.SET_MODEL.value,
    EventType.SUBTREE_KILLED: CommandKind.KILL_SUBTREE.value,
}

#: ``command kind → accepted fact type`` (forward map, for the SQL narrowing).
#: ``query`` maps to no fact — its only possible trace is a ``CommandRejected``.
_ACCEPTED_FACT: dict[CommandKind, EventType] = {
    CommandKind.PAUSE: EventType.RUN_PAUSED,
    CommandKind.RESUME: EventType.RUN_RESUMED,
    CommandKind.INJECT: EventType.MESSAGE_EMITTED,
    CommandKind.INTERRUPT: EventType.RUN_ERRORED,
    CommandKind.APPROVE: EventType.CONFIRMATION_RESOLVED,
    CommandKind.DENY: EventType.CONFIRMATION_RESOLVED,
    CommandKind.EDIT: EventType.ACTION_EDITED,
    CommandKind.SET_MODEL: EventType.MODEL_CHANGED,
    CommandKind.KILL_SUBTREE: EventType.SUBTREE_KILLED,
}

_EVENT_COLUMNS = "run_id, seq, id, type, source, caused_by, request_hash, ts, payload"


class AuditEntry(BaseModel):
    """One steering action, derived from its fact event (frozen, read-only).

    ``kind`` is the command verb (``pause``/``set_model``/…; for a rejection,
    ``payload.command_kind``); an operator-sourced event outside the known
    steering vocabulary falls back to its raw event-type name, so the audit is
    total over operator-sourced history. ``target`` is ``run:<id>`` except for
    ``kill_subtree`` (``worker:<root>``).
    """

    model_config = ConfigDict(frozen=True)

    run_id: str
    seq: int
    timestamp: datetime
    actor: str
    kind: str
    target: str
    verdict: AuditVerdict
    detail: str
    resulting_event_type: str

    def as_dict(self) -> dict[str, Any]:
        """JSON-serializable view (``--json`` / machine consumers)."""
        data = self.model_dump()
        data["timestamp"] = self.timestamp.isoformat()
        return data


class RunAudit(BaseModel):
    """The ordered control-action list for one run (log order, by ``seq``)."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    entries: tuple[AuditEntry, ...]


# --------------------------------------------------------------------------- #
# Event → entry projection
# --------------------------------------------------------------------------- #


def is_control_event(ev: Event) -> bool:
    """Whether ``ev`` belongs in the control audit (the core definition)."""
    return ev.type is EventType.COMMAND_REJECTED or ev.source in OPERATOR_SOURCES


def _detail(ev: Event) -> str:
    """A one-line human summary of what the action did (payload-derived).

    Reads the raw payload dict (envelope-only, like :mod:`loom.liveness`) so a
    malformed historical payload can never crash the audit.
    """
    p = ev.payload
    match ev.type:
        case EventType.COMMAND_REJECTED:
            return str(p.get("reason", ""))
        case EventType.RUN_PAUSED:
            return str(p.get("reason", ""))
        case EventType.RUN_ERRORED:
            return str(p.get("error", ""))
        case EventType.MESSAGE_EMITTED:
            return f"[{p.get('role', 'user')}] {p.get('text', '')}"
        case EventType.CONFIRMATION_RESOLVED:
            return str(p.get("note", ""))
        case EventType.ACTION_EDITED:
            return f"{p.get('name', '')}({json.dumps(p.get('args') or {}, default=str)})"
        case EventType.MODEL_CHANGED:
            # old_model "" means unknown-to-the-log (no swap before this one).
            return f"{p.get('old_model') or '?'} -> {p.get('new_model', '')}"
        case EventType.SUBTREE_KILLED:
            return f"root={p.get('root_worker', '')}"
        case _:
            return json.dumps(p, default=str)


def entry_from_event(ev: Event) -> AuditEntry:
    """Project one control event into its :class:`AuditEntry`."""
    verdict: AuditVerdict = "accepted"
    if ev.type is EventType.COMMAND_REJECTED:
        verdict = "rejected"
        kind = str(ev.payload.get("command_kind", ""))
    elif ev.type is EventType.CONFIRMATION_RESOLVED:
        approved = bool(ev.payload.get("approved"))
        kind = CommandKind.APPROVE.value if approved else CommandKind.DENY.value
    else:
        kind = _FACT_KIND.get(ev.type, ev.type.value)
    target = f"run:{ev.run_id}"
    if ev.type is EventType.SUBTREE_KILLED:
        target = worker_source(str(ev.payload.get("root_worker", "")))
    return AuditEntry(
        run_id=ev.run_id,
        seq=ev.seq,
        timestamp=ev.timestamp,
        actor=ev.source,
        kind=kind,
        target=target,
        verdict=verdict,
        detail=_detail(ev),
        resulting_event_type=ev.type.value,
    )


# --------------------------------------------------------------------------- #
# audit_run — one run's ordered control-action list
# --------------------------------------------------------------------------- #


def audit_run(store: EventStore, run_id: str) -> RunAudit:
    """The ordered (by ``seq``) control-action list for one run.

    A run nobody ever steered — or an unknown run — yields empty ``entries``.
    """
    entries = tuple(entry_from_event(ev) for ev in store.replay(run_id) if is_control_event(ev))
    return RunAudit(run_id=run_id, entries=entries)


# --------------------------------------------------------------------------- #
# audit_all — the cross-run filterable scan
# --------------------------------------------------------------------------- #


def _validate_filters(
    actor: str | None, kind: str | None, verdict: str | None
) -> tuple[str | None, str | None, AuditVerdict | None]:
    """Normalize/validate the shared filters; raise :class:`ValueError` on junk."""
    if actor is not None and actor not in OPERATOR_SOURCES:
        raise ValueError(f"unknown actor {actor!r} — one of: {', '.join(OPERATOR_SOURCES)}")
    kind_value: str | None = None
    if kind is not None:
        try:
            kind_value = CommandKind(kind).value
        except ValueError as exc:
            known = ", ".join(k.value for k in CommandKind)
            raise ValueError(f"unknown kind {kind!r} — one of: {known}") from exc
    verdict_value: AuditVerdict | None = None
    if verdict is not None:
        if verdict not in ("accepted", "rejected"):
            raise ValueError(f"unknown verdict {verdict!r} — one of: accepted, rejected")
        verdict_value = verdict  # type: ignore[assignment]  # narrowed by the check above
    return actor, kind_value, verdict_value


def _like_pattern(text: str) -> str:
    """``%…%`` ILIKE pattern with LIKE metacharacters escaped (grep semantics)."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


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


def audit_all(
    store: EventStore,
    *,
    actor: str | None = None,
    kind: str | None = None,
    verdict: str | None = None,
    run_filter: str | None = None,
    since: datetime | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[AuditEntry]:
    """Cross-run control audit, newest first, filterable.

    - ``actor`` — ``human`` | ``controller`` (exact source match).
    - ``kind`` — a :class:`~loom.commands.CommandKind` value (``pause``/…);
      matches accepted facts of that kind AND rejections whose
      ``command_kind`` names it.
    - ``verdict`` — ``accepted`` | ``rejected``.
    - ``run_filter`` — case-insensitive run-id substring.
    - ``since`` — only actions at/after this time (pass an aware datetime).

    One SQL pass over the ``events`` table (column-level filters pushed down;
    the ``kind`` narrowing is coarse in SQL — accepted fact type +
    ``CommandRejected`` — then exact on the derived entry, so approve/deny and
    per-kind rejections resolve correctly). Raises :class:`ValueError` for an
    unknown ``actor``/``kind``/``verdict``.
    """
    actor, kind_value, verdict_value = _validate_filters(actor, kind, verdict)

    clauses = ["(source = ANY(%s) OR type = %s)"]
    params: list[Any] = [list(OPERATOR_SOURCES), EventType.COMMAND_REJECTED.value]
    if actor is not None:
        clauses.append("source = %s")
        params.append(actor)
    if verdict_value == "rejected":
        clauses.append("type = %s")
        params.append(EventType.COMMAND_REJECTED.value)
    elif verdict_value == "accepted":
        clauses.append("type <> %s")
        params.append(EventType.COMMAND_REJECTED.value)
    if run_filter is not None:
        clauses.append("run_id ILIKE %s")
        params.append(_like_pattern(run_filter))
    if since is not None:
        clauses.append("ts >= %s")
        params.append(since)
    if kind_value is not None:
        fact = _ACCEPTED_FACT.get(CommandKind(kind_value))
        if fact is None:  # query: only a rejection can carry its trace
            clauses.append("type = %s")
            params.append(EventType.COMMAND_REJECTED.value)
        else:
            clauses.append("type = ANY(%s)")
            params.append([fact.value, EventType.COMMAND_REJECTED.value])

    sql = (
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE "  # noqa: S608 - fixed fragments
        + " AND ".join(clauses)
        + " ORDER BY ts DESC, run_id, seq DESC"
    )
    if kind_value is None:
        # No derived-side filter left — the SQL limit is exact.
        sql += " LIMIT %s"
        params.append(limit)

    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        events = [_event_from_row(row) for row in cur.fetchall()]

    entries = [entry_from_event(ev) for ev in events]
    if kind_value is not None:
        # Exact kind match on the derived entry (approve vs deny share a fact
        # type; a CommandRejected row matches only its own command_kind).
        entries = [e for e in entries if e.kind == kind_value][:limit]
    return entries


def _matches(
    entry: AuditEntry,
    *,
    actor: str | None,
    kind: str | None,
    verdict: AuditVerdict | None,
    since: datetime | None,
) -> bool:
    """The in-Python twin of ``audit_all``'s filters (single-run CLI path)."""
    if actor is not None and entry.actor != actor:
        return False
    if kind is not None and entry.kind != kind:
        return False
    if verdict is not None and entry.verdict != verdict:
        return False
    return not (since is not None and entry.timestamp < since)


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (query/liveness pattern)
# --------------------------------------------------------------------------- #


def _fmt_when(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _truncate(text: str, width: int) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def _render(entries: list[AuditEntry]) -> None:
    typer.echo(
        f"{'TIME':19} {'RUN':32} {'SEQ':>4} {'ACTOR':10} {'KIND':12} "
        f"{'VERDICT':8} {'EVENT':20} DETAIL"
    )
    for e in entries:
        typer.echo(
            f"{_fmt_when(e.timestamp):19} {_truncate(e.run_id, 32):32} {e.seq:>4} "
            f"{e.actor:10} {e.kind:12} {e.verdict:8} {e.resulting_event_type:20} "
            f"{_truncate(e.detail, 48)}"
        )


def register(app: typer.Typer) -> None:
    """Mount ``loom audit`` on ``app`` (call from cli.py)."""

    @app.command()
    def audit(
        run_id: str = typer.Argument(
            "", help="Audit one run in log order (default: cross-run scan, newest first)."
        ),
        actor: str = typer.Option("", "--actor", help="Filter: human | controller."),
        kind: str = typer.Option(
            "",
            "--kind",
            help="Filter: pause | resume | inject | interrupt | approve | "
            "deny | edit | set_model | kill_subtree | query.",
        ),
        verdict: str = typer.Option("", "--verdict", help="Filter: accepted | rejected."),
        run: str = typer.Option(
            "", "--run", help="Filter: run-id substring (cross-run scan only)."
        ),
        since: str = typer.Option(
            "", "--since", help="Only actions at/after this time (ISO-8601 or 30m/2h/1d ago)."
        ),
        limit: int = typer.Option(DEFAULT_LIMIT, "--limit", help="Max entries."),
        json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of a table."),
    ) -> None:
        """Control audit: every steering action against any agent.

        Each entry is a command that took effect (an operator-sourced fact)
        or was denied (a CommandRejected) — who, what kind, which run, when,
        and the verdict. A pure read-only projection of the event log.
        """
        try:
            actor_f, kind_f, verdict_f = _validate_filters(
                actor or None, kind or None, verdict or None
            )
            since_dt = parse_when(since) if since else None
            store = EventStore()
            if run_id:
                entries = [
                    e
                    for e in audit_run(store, run_id).entries
                    if _matches(e, actor=actor_f, kind=kind_f, verdict=verdict_f, since=since_dt)
                ][:limit]
            else:
                entries = audit_all(
                    store,
                    actor=actor_f,
                    kind=kind_f,
                    verdict=verdict_f,
                    run_filter=run or None,
                    since=since_dt,
                    limit=limit,
                )
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc

        if json_out:
            typer.echo(json.dumps([e.as_dict() for e in entries], indent=2))
            return
        if not entries:
            typer.echo("(no control actions)")
            return
        _render(entries)
