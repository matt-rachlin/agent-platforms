"""Command journal — durable record + tamper-evidence verification + CLI.

Runs against the real local `loom` Postgres via the shared `store` fixture
(skips cleanly when unreachable). Every test uses unique `test-…` run ids and
the journal fixture deletes its rows on teardown. Key material stays under
pytest tmp dirs — never the real ``~/.config/loom``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
import typer
from psycopg.types.json import Jsonb
from typer.testing import CliRunner
from ulid import ULID

from loom.command_journal import (
    ensure_schema,
    journal,
    record_command,
    register,
    set_verdict,
    verify_journal,
)
from loom.commands import Command
from loom.signing import Signer, TrustStore, load_or_create_signer, sign_command
from loom.store import EventStore


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # TrustStore.default() (the CLI path) must resolve inside the test tmp dir.
    monkeypatch.setenv("LOOM_CONFIG_DIR", str(tmp_path / "loom-config"))


@pytest.fixture
def jstore(store: EventStore) -> Iterator[EventStore]:
    """Journal schema ensured; rows for this test's run ids removed after."""
    ensure_schema(dsn=store.dsn)
    yield store
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM command_journal WHERE run_id LIKE 'test-%'")


@pytest.fixture
def signer(tmp_path: Path) -> Signer:
    return load_or_create_signer("operator", key_dir=tmp_path / "keys")


@pytest.fixture
def trust(tmp_path: Path, signer: Signer) -> TrustStore:
    ts = TrustStore(path=Path(f"{tmp_path}/loom-config/authorized_signers"))
    ts.add("operator", signer.public_key)
    return ts


def _new_run_id() -> str:
    return f"test-{ULID()}"


def _signed_cmd(run_id: str, signer: Signer, kind: str = "pause") -> Command:
    cmd = Command.new(run_id, kind, source="controller", payload={"reason": "remote"})
    return cmd.signed(signer.name, sign_command(cmd, signer))


# --------------------------------------------------------------------------- #
# record → journal round trip
# --------------------------------------------------------------------------- #


def test_record_and_journal_round_trip(jstore: EventStore, run_id: str, signer: Signer) -> None:
    cmd = _signed_cmd(run_id, signer, kind="inject")
    jid = record_command(cmd, dsn=jstore.dsn)
    assert isinstance(jid, int)

    (entry,) = journal(run_id=run_id, dsn=jstore.dsn)
    assert entry.journal_id == jid
    assert entry.command_id == cmd.id
    assert entry.run_id == run_id
    assert entry.kind == "inject"
    assert entry.source == "controller"
    assert entry.signer == "operator"
    assert entry.signature == cmd.signature
    assert entry.payload == {"reason": "remote"}
    assert entry.priority == 0
    assert entry.verdict == "pending"
    assert entry.reason is None
    # ts round-trips as the same instant (tz representation may differ)
    assert entry.ts == cmd.ts


def test_record_unsigned_and_explicit_args_win(jstore: EventStore, run_id: str) -> None:
    cmd = Command.new(run_id, "pause")
    record_command(cmd, dsn=jstore.dsn)
    (entry,) = journal(run_id=run_id, dsn=jstore.dsn)
    assert (entry.signer, entry.signature) == (None, None)

    other = Command.new(run_id, "resume")
    record_command(other, signer="explicit", signature="c2ln", dsn=jstore.dsn)
    top = journal(run_id=run_id, dsn=jstore.dsn, limit=1)[0]
    assert (top.signer, top.signature) == ("explicit", "c2ln")


def test_record_rejects_unknown_verdict(jstore: EventStore, run_id: str) -> None:
    with pytest.raises(ValueError, match="unknown verdict"):
        record_command(Command.new(run_id, "pause"), verdict="maybe", dsn=jstore.dsn)


# --------------------------------------------------------------------------- #
# set_verdict
# --------------------------------------------------------------------------- #


def test_set_verdict_updates_row(jstore: EventStore, run_id: str) -> None:
    cmd = Command.new(run_id, "interrupt")
    record_command(cmd, dsn=jstore.dsn)
    assert set_verdict(cmd.id, "rejected", reason="policy: no interrupt", dsn=jstore.dsn) == 1
    (entry,) = journal(run_id=run_id, dsn=jstore.dsn)
    assert entry.verdict == "rejected"
    assert entry.reason == "policy: no interrupt"

    assert set_verdict(f"no-such-{ULID()}", "accepted", dsn=jstore.dsn) == 0
    with pytest.raises(ValueError, match="unknown verdict"):
        set_verdict(cmd.id, "bogus", dsn=jstore.dsn)


# --------------------------------------------------------------------------- #
# journal filters
# --------------------------------------------------------------------------- #


def test_journal_filters_run_signer_since(jstore: EventStore, signer: Signer) -> None:
    r1, r2 = _new_run_id(), _new_run_id()
    signed = _signed_cmd(r1, signer)
    unsigned = Command.new(r2, "resume")
    record_command(signed, dsn=jstore.dsn)
    record_command(unsigned, dsn=jstore.dsn)

    assert [e.command_id for e in journal(run_id=r1, dsn=jstore.dsn)] == [signed.id]
    by_signer = journal(signer="operator", dsn=jstore.dsn)
    assert signed.id in [e.command_id for e in by_signer]
    assert unsigned.id not in [e.command_id for e in by_signer]

    recent = journal(run_id=r1, since=datetime.now(UTC) - timedelta(minutes=5), dsn=jstore.dsn)
    assert [e.command_id for e in recent] == [signed.id]
    assert journal(run_id=r1, since=datetime.now(UTC) + timedelta(hours=1), dsn=jstore.dsn) == []


def test_journal_newest_first_and_limit(jstore: EventStore, run_id: str) -> None:
    ids = []
    for i in range(3):
        cmd = Command.new(run_id, "inject", payload={"message": str(i)})
        record_command(cmd, dsn=jstore.dsn)
        ids.append(cmd.id)
    hits = journal(run_id=run_id, limit=2, dsn=jstore.dsn)
    assert len(hits) == 2
    assert hits[0].command_id == ids[-1]  # newest first


# --------------------------------------------------------------------------- #
# verify_journal — the tamper-evidence surface
# --------------------------------------------------------------------------- #


def test_verify_journal_clean_signed_and_unsigned(
    jstore: EventStore, signer: Signer, trust: TrustStore
) -> None:
    rid = _new_run_id()
    record_command(_signed_cmd(rid, signer), dsn=jstore.dsn)
    record_command(_signed_cmd(rid, signer, kind="resume"), dsn=jstore.dsn)
    record_command(Command.new(rid, "query"), dsn=jstore.dsn)

    report = verify_journal(trust, run_id=rid, dsn=jstore.dsn)
    assert report.total == 3
    assert report.signed == 2
    assert report.verified == 2
    assert report.unsigned == 1
    assert report.tampered == []
    assert report.untrusted == []
    assert report.ok


def test_verify_journal_detects_db_tampering(
    jstore: EventStore, signer: Signer, trust: TrustStore
) -> None:
    rid = _new_run_id()
    victim = _signed_cmd(rid, signer)
    intact = _signed_cmd(rid, signer, kind="resume")
    record_command(victim, dsn=jstore.dsn)
    record_command(intact, dsn=jstore.dsn)

    # Attacker with DB access rewrites the recorded payload after signing.
    with psycopg.connect(jstore.dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE command_journal SET payload = %s WHERE command_id = %s",
            (Jsonb({"reason": "evil"}), victim.id),
        )

    report = verify_journal(trust, run_id=rid, dsn=jstore.dsn)
    assert report.tampered == [victim.id]
    assert report.verified == 1
    assert report.signed == 2
    assert not report.ok


def test_verify_journal_flags_untrusted_signer(
    jstore: EventStore, tmp_path: Path, trust: TrustStore
) -> None:
    rid = _new_run_id()
    stranger = load_or_create_signer("stranger", key_dir=tmp_path / "keys")
    record_command(_signed_cmd(rid, stranger), dsn=jstore.dsn)
    report = verify_journal(trust, run_id=rid, dsn=jstore.dsn)
    assert len(report.untrusted) == 1
    assert report.verified == 0
    assert not report.ok


# --------------------------------------------------------------------------- #
# CLI — loom journal / loom journal verify
# --------------------------------------------------------------------------- #


def _cli_app() -> typer.Typer:
    app = typer.Typer()
    register(app)
    return app


def test_cli_journal_list_and_filters(jstore: EventStore, signer: Signer) -> None:
    rid = _new_run_id()
    cmd = _signed_cmd(rid, signer)
    record_command(cmd, dsn=jstore.dsn)
    runner = CliRunner()

    res = runner.invoke(_cli_app(), ["journal", "--run", rid])
    assert res.exit_code == 0, res.output
    assert cmd.id in res.output
    assert "operator" in res.output

    res = runner.invoke(
        _cli_app(), ["journal", "--run", rid, "--signer", "operator", "--since", "1h"]
    )
    assert res.exit_code == 0, res.output
    assert cmd.id in res.output

    res = runner.invoke(_cli_app(), ["journal", "--run", f"absent-{ULID()}"])
    assert res.exit_code == 0
    assert "(no journaled commands)" in res.output

    res = runner.invoke(_cli_app(), ["journal", "--run", rid, "--json"])
    assert res.exit_code == 0, res.output
    rows = json.loads(res.output)
    assert [r["command_id"] for r in rows] == [cmd.id]

    res = runner.invoke(_cli_app(), ["journal", "--since", "notatime"])
    assert res.exit_code == 2


def test_cli_journal_verify_exit_codes(
    jstore: EventStore, signer: Signer, trust: TrustStore
) -> None:
    # `trust` writes operator's key under $LOOM_CONFIG_DIR/authorized_signers,
    # which is exactly where the CLI's TrustStore.default() looks.
    rid = _new_run_id()
    victim = _signed_cmd(rid, signer)
    record_command(victim, dsn=jstore.dsn)
    runner = CliRunner()

    res = runner.invoke(_cli_app(), ["journal", "verify", "--run", rid])
    assert res.exit_code == 0, res.output
    assert "verified=1" in res.output

    with psycopg.connect(jstore.dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE command_journal SET kind = %s WHERE command_id = %s",
            ("interrupt", victim.id),
        )
    res = runner.invoke(_cli_app(), ["journal", "verify", "--run", rid])
    assert res.exit_code == 1, res.output
    assert "TAMPERED" in res.output
    assert victim.id in res.output

    res = runner.invoke(_cli_app(), ["journal", "verify", "--run", rid, "--json"])
    assert res.exit_code == 1
    report = json.loads(res.output)
    assert report["tampered"] == [victim.id]
