"""Durable, tamper-evident command journal — the control plane's own record.

The events log is the source of truth for what a run *did*; but a command that
never reaches a run's log (bad run id, dropped bus, policy denial before any
fact, a forged remote request) is invisible to a read-only event audit. The
``command_journal`` table is the separate, durable command-side record that
closes that blind spot: every command crossing a control entry seam gets a row
here — its full envelope, who signed it (if anyone), and the handler's verdict.

Tamper evidence: for a signed row, the Ed25519 signature stored alongside was
computed over the command's canonical signed fields (:mod:`loom.signing`).
:func:`verify_journal` rebuilds each signed row's command from its stored
columns and re-verifies the signature against the trust store — any post-hoc
edit to a signed row's ``payload``/``kind``/``run_id``/… breaks verification
and surfaces in ``tampered``. (An attacker with DB write access could still
*delete* rows or edit unsigned ones — the journal is tamper-*evident* for
signed content, not append-proof storage.)

Wiring: :func:`record_command` at the entry seam, :func:`set_verdict` after the
handler decides, ``loom journal`` / ``loom journal verify`` via :func:`register`
(mounted by the CLI integrator). Nothing here signs or journals automatically —
the primitives stay out of the hot local publish path by design.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg
import typer
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from loom.commands import Command
from loom.signing import TrustStore
from loom.store import default_dsn

#: The verdicts a journal row may carry (``pending`` until the handler rules).
VERDICTS: tuple[str, ...] = ("pending", "accepted", "rejected")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS command_journal (
    journal_id  bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    command_id  text        NOT NULL,
    run_id      text        NOT NULL,
    kind        text        NOT NULL,
    source      text        NOT NULL,
    signer      text        NULL,
    signature   text        NULL,
    payload     jsonb       NOT NULL DEFAULT '{}'::jsonb,
    priority    int         NOT NULL DEFAULT 0,
    ts          timestamptz NOT NULL,
    verdict     text        NULL CHECK (verdict IN ('pending', 'accepted', 'rejected')),
    reason      text        NULL
);
CREATE INDEX IF NOT EXISTS command_journal_run_idx ON command_journal (run_id);
CREATE INDEX IF NOT EXISTS command_journal_command_idx ON command_journal (command_id);
CREATE INDEX IF NOT EXISTS command_journal_ts_idx ON command_journal (ts);
"""

_COLUMNS = (
    "journal_id, command_id, run_id, kind, source, signer, signature, "
    "payload, priority, ts, verdict, reason"
)


def _connect(dsn: str | None = None) -> psycopg.Connection[Any]:
    return psycopg.connect(dsn or default_dsn())


def ensure_schema(dsn: str | None = None) -> None:
    """Create the ``command_journal`` table + indexes if absent (idempotent)."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(_SCHEMA)


class JournalEntry(BaseModel):
    """One journaled command — the full envelope plus provenance and verdict."""

    model_config = ConfigDict(frozen=True)

    journal_id: int
    command_id: str
    run_id: str
    kind: str
    source: str
    signer: str | None = None
    signature: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0
    ts: datetime
    verdict: str | None = None
    reason: str | None = None

    def to_command(self) -> Command:
        """Rebuild the :class:`Command` this row recorded (for re-verification).

        The reconstruction covers exactly the signed fields, so a signature
        valid at record time verifies against the rebuilt command iff none of
        those stored columns changed since.
        """
        return Command(
            id=self.command_id,
            run_id=self.run_id,
            kind=self.kind,  # pydantic validates the stored string against the enum
            source=self.source,
            payload=self.payload,
            priority=self.priority,
            ts=self.ts,
            signer=self.signer,
            signature=self.signature,
        )


class JournalVerification(BaseModel):
    """The tamper-evidence report :func:`verify_journal` produces."""

    model_config = ConfigDict(frozen=True)

    total: int
    signed: int
    verified: int
    unsigned: int
    #: Signed rows whose stored content no longer matches their signature.
    tampered: list[str] = Field(default_factory=list)
    #: Signed rows whose claimed signer is not in the trust store.
    untrusted: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Every signed row verified against a trusted signer."""
        return not self.tampered and not self.untrusted


def record_command(
    cmd: Command,
    *,
    signer: str | None = None,
    signature: str | None = None,
    verdict: str | None = "pending",
    reason: str | None = None,
    dsn: str | None = None,
) -> int:
    """Append a journal row for ``cmd``; returns the ``journal_id``.

    ``signer``/``signature`` default to the command's own envelope fields when
    not given explicitly (an explicit argument wins), so journaling a
    ``cmd.signed(...)`` command needs no repetition. ``verdict`` starts
    ``pending`` and is settled later via :func:`set_verdict`.
    """
    if verdict is not None and verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r} (expected one of {VERDICTS})")
    row_signer = signer if signer is not None else cmd.signer
    row_signature = signature if signature is not None else cmd.signature
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO command_journal
                (command_id, run_id, kind, source, signer, signature,
                 payload, priority, ts, verdict, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING journal_id
            """,
            (
                cmd.id,
                cmd.run_id,
                cmd.kind.value,
                cmd.source,
                row_signer,
                row_signature,
                Jsonb(cmd.payload),
                cmd.priority,
                cmd.ts,
                verdict,
                reason,
            ),
        )
        row = cur.fetchone()
        assert row is not None  # RETURNING always yields on successful INSERT
        return int(row[0])


def set_verdict(
    command_id: str, verdict: str, reason: str | None = None, *, dsn: str | None = None
) -> int:
    """Settle the verdict on every journal row for ``command_id``.

    Returns the number of rows updated (0 = the command was never journaled).
    """
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r} (expected one of {VERDICTS})")
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE command_journal SET verdict = %s, reason = %s WHERE command_id = %s",
            (verdict, reason, command_id),
        )
        return cur.rowcount


def journal(
    run_id: str | None = None,
    signer: str | None = None,
    since: datetime | None = None,
    limit: int = 100,
    *,
    dsn: str | None = None,
) -> list[JournalEntry]:
    """Query the journal, newest first, optionally filtered.

    ``run_id``/``signer`` are exact matches; ``since`` bounds the command
    timestamp (inclusive).
    """
    clauses: list[str] = []
    params: list[Any] = []
    if run_id is not None:
        clauses.append("run_id = %s")
        params.append(run_id)
    if signer is not None:
        clauses.append("signer = %s")
        params.append(signer)
    if since is not None:
        clauses.append("ts >= %s")
        params.append(since)
    sql = f"SELECT {_COLUMNS} FROM command_journal"  # noqa: S608 - fixed fragments
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ts DESC, journal_id DESC LIMIT %s"
    params.append(limit)
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return [_entry_from_row(row) for row in cur.fetchall()]


def verify_journal(
    trust_store: TrustStore, run_id: str | None = None, *, dsn: str | None = None
) -> JournalVerification:
    """Re-verify every signed journal row against the trust store.

    The tamper-evidence surface: each signed row's command is rebuilt from its
    stored columns and its stored signature re-checked. A row whose signed
    content was altered after recording lands in ``tampered``; a row claiming a
    signer the trust store doesn't know lands in ``untrusted``. Unsigned rows
    are counted, never trusted or flagged — signing is opt-in at the seams.
    """
    entries = journal(run_id=run_id, limit=2_147_483_647, dsn=dsn)
    signed = 0
    verified = 0
    unsigned = 0
    tampered: list[str] = []
    untrusted: list[str] = []
    for entry in entries:
        if entry.signer is None or entry.signature is None:
            unsigned += 1
            continue
        signed += 1
        if not trust_store.is_authorized(entry.signer):
            untrusted.append(entry.command_id)
            continue
        if trust_store.verify(entry.to_command(), entry.signature, entry.signer):
            verified += 1
        else:
            tampered.append(entry.command_id)
    return JournalVerification(
        total=len(entries),
        signed=signed,
        verified=verified,
        unsigned=unsigned,
        tampered=tampered,
        untrusted=untrusted,
    )


def _entry_from_row(row: tuple[Any, ...]) -> JournalEntry:
    return JournalEntry(
        journal_id=row[0],
        command_id=row[1],
        run_id=row[2],
        kind=row[3],
        source=row[4],
        signer=row[5],
        signature=row[6],
        payload=row[7],
        priority=row[8],
        ts=row[9],
        verdict=row[10],
        reason=row[11],
    )


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (query.py pattern)
# --------------------------------------------------------------------------- #


def _fmt_when(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S") if dt is not None else "-"


def _truncate(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def register(app: typer.Typer) -> None:
    """Mount ``loom journal`` (list) + ``loom journal verify`` on ``app``."""
    journal_app = typer.Typer(
        help="The durable command journal — list + tamper-evidence verification.",
        invoke_without_command=True,
        no_args_is_help=False,
    )
    app.add_typer(journal_app, name="journal")

    @journal_app.callback()
    def list_journal(
        ctx: typer.Context,
        run: str = typer.Option("", "--run", help="Filter: only this run's commands."),
        signer: str = typer.Option("", "--signer", help="Filter: exact signer name."),
        since: str = typer.Option(
            "", "--since", help="Commands at/after this time (ISO-8601 or 30m/2h/1d ago)."
        ),
        limit: int = typer.Option(100, "--limit", help="Max rows to list."),
        as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of a table."),
    ) -> None:
        """List journaled commands, newest first."""
        if ctx.invoked_subcommand is not None:
            return
        from loom.query import parse_when

        try:
            since_dt = parse_when(since) if since else None
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        ensure_schema()
        entries = journal(run_id=run or None, signer=signer or None, since=since_dt, limit=limit)
        if as_json:
            import json as _json

            typer.echo(_json.dumps([e.model_dump(mode="json") for e in entries], indent=2))
            return
        if not entries:
            typer.echo("(no journaled commands)")
            return
        typer.echo(
            f"{'TS':19} {'RUN_ID':30} {'KIND':12} {'SOURCE':10} "
            f"{'SIGNER':12} {'VERDICT':8} COMMAND_ID"
        )
        for e in entries:
            typer.echo(
                f"{_fmt_when(e.ts):19} {_truncate(e.run_id, 30):30} "
                f"{_truncate(e.kind, 12):12} {_truncate(e.source, 10):10} "
                f"{_truncate(e.signer or '-', 12):12} {e.verdict or '-':8} {e.command_id}"
            )

    @journal_app.command()
    def verify(
        run: str = typer.Option("", "--run", help="Verify only this run's rows."),
        as_json: bool = typer.Option(False, "--json", help="Emit the report as JSON."),
    ) -> None:
        """Re-verify signed journal rows; exit 1 on tampered/untrusted rows."""
        ensure_schema()
        report = verify_journal(TrustStore.default(), run_id=run or None)
        if as_json:
            import json as _json

            typer.echo(_json.dumps(report.model_dump(mode="json"), indent=2))
        else:
            typer.echo(
                f"total={report.total} signed={report.signed} verified={report.verified} "
                f"unsigned={report.unsigned}"
            )
            for cid in report.tampered:
                typer.echo(f"TAMPERED  {cid}")
            for cid in report.untrusted:
                typer.echo(f"UNTRUSTED {cid}")
        if not report.ok:
            raise typer.Exit(code=1)
