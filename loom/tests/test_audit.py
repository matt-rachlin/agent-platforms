"""Control-audit projection: audit_run / audit_all / the `loom audit` CLI.

Runs against the real local `loom` Postgres via the shared `store` fixture.
Steering is driven through the REAL write path — `CommandHandler.handle`
(the single writer of command-derived facts) — plus one direct append for
the worker-noise case. Every run id created here is tracked and its rows
DELETEd on teardown, so the shared db is left with 0 leftovers.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
import typer
from typer.testing import CliRunner
from ulid import ULID

from loom.audit import audit_all, audit_run, register
from loom.commands import Command, CommandHandler
from loom.events import Event, EventType, worker_source
from loom.policy import Policy, PolicyRule
from loom.store import EventStore

#: Denies every command — the real policy path to a CommandRejected fact.
_DENY_ALL = Policy(rules=(PolicyRule(effect="deny", reason="locked down"),))


@pytest.fixture
def tracked(store: EventStore) -> Iterator[list[str]]:
    """Collect run ids; DELETE their events on teardown (shared db stays clean)."""
    created: list[str] = []
    yield created
    if created:
        with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM events WHERE run_id = ANY(%s)", (created,))


def _new_run(store: EventStore, tracked: list[str], prefix: str = "test-audit") -> str:
    rid = f"{prefix}-{ULID()}"
    tracked.append(rid)
    store.append_event(
        Event.new(rid, EventType.RUN_STARTED, "orchestrator", {"agent": "a", "goal": "g"})
    )
    return rid


def _steer(
    store: EventStore,
    run_id: str,
    kind: str,
    *,
    source: str = "human",
    payload: dict[str, object] | None = None,
    policy: Policy | None = None,
) -> list[Event]:
    """Drive a command through the real handler write path."""
    handler = CommandHandler(store, policy=policy)
    cmd = Command.new(run_id, kind, source=source, payload=dict(payload or {}))  # type: ignore[arg-type]
    return handler.handle(cmd)


# --------------------------------------------------------------------------- #
# audit_run — single-run projection
# --------------------------------------------------------------------------- #


def test_accepted_pause_is_audited(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    (fact,) = _steer(store, rid, "pause", payload={"reason": "inspect"})

    audit = audit_run(store, rid)
    assert audit.run_id == rid
    (entry,) = audit.entries
    assert entry.verdict == "accepted"
    assert entry.actor == "human"
    assert entry.kind == "pause"
    assert entry.run_id == rid
    assert entry.seq == fact.seq
    assert entry.target == f"run:{rid}"
    assert entry.detail == "inspect"
    assert entry.resulting_event_type == "RunPaused"
    assert entry.timestamp == fact.timestamp


def test_rejected_command_shows_reason(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    (fact,) = _steer(store, rid, "pause", source="controller", policy=_DENY_ALL)
    assert fact.type is EventType.COMMAND_REJECTED  # the real policy-denial path

    (entry,) = audit_run(store, rid).entries
    assert entry.verdict == "rejected"
    assert entry.actor == "controller"
    assert entry.kind == "pause"
    assert entry.detail == "locked down"
    assert entry.resulting_event_type == "CommandRejected"


def test_set_model_shows_delta(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    _steer(store, rid, "set_model", payload={"model": "qwen3-4b"})
    _steer(store, rid, "set_model", payload={"model": "gpt-oss-20b"})

    first, second = audit_run(store, rid).entries
    assert first.kind == "set_model"
    assert first.detail == "? -> qwen3-4b"  # no prior swap: old model unknown-to-the-log
    assert second.detail == "qwen3-4b -> gpt-oss-20b"
    assert second.verdict == "accepted"


def test_controller_interrupt(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    _steer(store, rid, "interrupt", source="controller")

    (entry,) = audit_run(store, rid).entries
    assert entry.actor == "controller"
    assert entry.kind == "interrupt"
    assert entry.verdict == "accepted"
    assert entry.resulting_event_type == "RunErrored"
    assert entry.detail == "interrupted"


def test_approve_deny_and_no_pending_blind_spot(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    store.append_event(
        Event.new(rid, EventType.CONFIRMATION_REQUESTED, worker_source("w1"), {"prompt": "ok?"})
    )
    _steer(store, rid, "approve", payload={"note": "looks safe"})
    (entry,) = audit_run(store, rid).entries
    assert entry.kind == "approve"
    assert entry.detail == "looks safe"
    assert entry.resulting_event_type == "ConfirmationResolved"

    # Blind spot: approve with nothing pending appends NO fact — invisible.
    assert _steer(store, rid, "approve") == []
    assert len(audit_run(store, rid).entries) == 1

    store.append_event(
        Event.new(rid, EventType.CONFIRMATION_REQUESTED, worker_source("w1"), {"prompt": "ok2?"})
    )
    _steer(store, rid, "deny", payload={"note": "too risky"})
    entries = audit_run(store, rid).entries
    assert entries[-1].kind == "deny"
    assert entries[-1].detail == "too risky"


def test_edit_inject_and_kill_subtree(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    _steer(store, rid, "edit", payload={"name": "read_file", "args": {"path": "/x"}})
    _steer(store, rid, "inject", payload={"message": "stay on task"})
    _steer(store, rid, "kill_subtree", source="controller", payload={"root_worker": "w1"})

    edit, inject, kill = audit_run(store, rid).entries
    assert edit.kind == "edit"
    assert "read_file" in edit.detail
    assert "/x" in edit.detail
    assert inject.kind == "inject"
    assert inject.detail == "[user] stay on task"
    assert kill.kind == "kill_subtree"
    assert kill.target == "worker:w1"
    assert kill.actor == "controller"


def test_run_with_no_steering_is_empty(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    # Worker noise is not steering — must not appear in the audit.
    store.append_event(
        Event.new(rid, EventType.OBSERVATION_RECEIVED, worker_source("w1"), {"observation": "x"})
    )
    assert audit_run(store, rid).entries == ()


# --------------------------------------------------------------------------- #
# audit_all — cross-run scan + filters
# --------------------------------------------------------------------------- #


@pytest.fixture
def steered_runs(store: EventStore, tracked: list[str]) -> tuple[str, str, str]:
    """(prefix, run_a, run_b): human pause in A, controller interrupt in B,
    plus a policy-rejected controller pause in A. All ids share a unique
    prefix so cross-run scans stay isolated from the shared db."""
    prefix = f"test-audit-all-{ULID()}"
    run_a = _new_run(store, tracked, prefix)
    run_b = _new_run(store, tracked, prefix)
    _steer(store, run_a, "pause", payload={"reason": "look"})
    _steer(store, run_b, "interrupt", source="controller")
    _steer(store, run_a, "pause", source="controller", policy=_DENY_ALL)
    return prefix, run_a, run_b


def test_audit_all_scan_and_order(store: EventStore, steered_runs: tuple[str, str, str]) -> None:
    prefix, run_a, run_b = steered_runs
    entries = audit_all(store, run_filter=prefix)
    assert len(entries) == 3
    assert {e.run_id for e in entries} == {run_a, run_b}
    stamps = [e.timestamp for e in entries]
    assert stamps == sorted(stamps, reverse=True)  # newest first
    assert entries[0].verdict == "rejected"  # the rejection landed last


def test_audit_all_filters(store: EventStore, steered_runs: tuple[str, str, str]) -> None:
    prefix, run_a, run_b = steered_runs

    human = audit_all(store, run_filter=prefix, actor="human")
    assert [(e.run_id, e.kind, e.verdict) for e in human] == [(run_a, "pause", "accepted")]

    controller = audit_all(store, run_filter=prefix, actor="controller")
    assert len(controller) == 2
    assert all(e.actor == "controller" for e in controller)

    pauses = audit_all(store, run_filter=prefix, kind="pause")
    assert {(e.verdict, e.actor) for e in pauses} == {
        ("accepted", "human"),
        ("rejected", "controller"),
    }
    assert all(e.run_id == run_a for e in pauses)

    rejected = audit_all(store, run_filter=prefix, kind="pause", verdict="rejected")
    assert [(e.actor, e.detail) for e in rejected] == [("controller", "locked down")]

    interrupts = audit_all(store, run_filter=prefix, kind="interrupt")
    assert [e.run_id for e in interrupts] == [run_b]

    assert audit_all(store, run_filter=prefix, verdict="rejected")[0].kind == "pause"
    assert len(audit_all(store, run_filter=prefix, verdict="accepted")) == 2
    assert audit_all(store, run_filter=f"absent-{ULID()}") == []


def test_audit_all_since_and_limit(store: EventStore, steered_runs: tuple[str, str, str]) -> None:
    prefix, _, _ = steered_runs
    now = datetime.now(UTC)
    assert len(audit_all(store, run_filter=prefix, since=now - timedelta(hours=1))) == 3
    assert audit_all(store, run_filter=prefix, since=now + timedelta(hours=1)) == []
    limited = audit_all(store, run_filter=prefix, limit=1)
    assert len(limited) == 1
    # limit applies after the derived kind filter too
    assert len(audit_all(store, run_filter=prefix, kind="pause", limit=1)) == 1


def test_audit_all_validates_filters(store: EventStore) -> None:
    with pytest.raises(ValueError, match="actor"):
        audit_all(store, actor="janitor")
    with pytest.raises(ValueError, match="kind"):
        audit_all(store, kind="bogus")
    with pytest.raises(ValueError, match="verdict"):
        audit_all(store, verdict="maybe")


# --------------------------------------------------------------------------- #
# CLI — loom audit
# --------------------------------------------------------------------------- #


def _app() -> typer.Typer:
    # A no-op callback keeps group semantics (`<app> audit …`) even with a
    # single registered command — matching the real multi-command loom app.
    app = typer.Typer()

    @app.callback()
    def _root() -> None:  # pragma: no cover - typer wiring only
        pass

    register(app)
    return app


def test_cli_single_run(store: EventStore, tracked: list[str]) -> None:
    rid = _new_run(store, tracked)
    _steer(store, rid, "pause", payload={"reason": "cli-look"})
    _steer(store, rid, "pause", source="controller", policy=_DENY_ALL)

    runner = CliRunner()
    res = runner.invoke(_app(), ["audit", rid])
    assert res.exit_code == 0, res.output
    assert "pause" in res.output
    assert "human" in res.output
    assert "accepted" in res.output
    assert "rejected" in res.output
    assert "cli-look" in res.output

    # filters apply on the single-run view too
    res = runner.invoke(_app(), ["audit", rid, "--verdict", "rejected"])
    assert res.exit_code == 0, res.output
    assert "rejected" in res.output
    assert "cli-look" not in res.output


def test_cli_cross_run_and_json(store: EventStore, steered_runs: tuple[str, str, str]) -> None:
    prefix, _, run_b = steered_runs
    runner = CliRunner()

    res = runner.invoke(
        _app(),
        ["audit", "--run", prefix, "--actor", "controller", "--kind", "interrupt", "--since", "1h"],
    )
    assert res.exit_code == 0, res.output
    assert run_b[:31] in res.output  # table truncates long ids; --json keeps them full
    assert "interrupt" in res.output

    res = runner.invoke(_app(), ["audit", "--run", prefix, "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert len(data) == 3
    assert {
        "run_id",
        "seq",
        "timestamp",
        "actor",
        "kind",
        "target",
        "verdict",
        "detail",
        "resulting_event_type",
    } <= set(data[0])

    res = runner.invoke(_app(), ["audit", "--run", f"absent-{ULID()}"])
    assert res.exit_code == 0
    assert "(no control actions)" in res.output


def test_cli_bad_inputs_exit_2(store: EventStore) -> None:
    runner = CliRunner()
    assert runner.invoke(_app(), ["audit", "--since", "notatime"]).exit_code == 2
    assert runner.invoke(_app(), ["audit", "--actor", "bogus"]).exit_code == 2
    assert runner.invoke(_app(), ["audit", "--kind", "bogus"]).exit_code == 2
    assert runner.invoke(_app(), ["audit", "--verdict", "maybe"]).exit_code == 2
