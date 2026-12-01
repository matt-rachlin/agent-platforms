"""Liveness + reaping: staleness derivation, janitor reap, idempotency, CLI.

Runs against the real local `loom` Postgres (skips cleanly when unreachable —
see conftest). Old runs are seeded by appending events whose timestamps are
pinned to the year 2000, and `now` is injected just after them, so staleness
math never collides with real runs living in the shared db (their age is
negative at the injected `now`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import typer
from typer.testing import CliRunner
from ulid import ULID

from loom.events import Event, EventType
from loom.liveness import (
    SOURCE_JANITOR,
    liveness_report,
    parse_duration,
    reap,
    reap_stale,
    register,
    stale_runs,
)
from loom.store import EventStore, RunStatus

OLD = datetime(2000, 1, 1, tzinfo=UTC)
NOW = OLD + timedelta(days=1)  # injected "now": seeded runs are 86400s stale
BIG_LIMIT = 100_000  # scan past every real run in the shared db


def _append_at(
    store: EventStore, run_id: str, type_: EventType, payload: dict[str, object], ts: datetime
) -> Event:
    """Append an event with a pinned timestamp (the store preserves `timestamp`)."""
    draft = Event.new(run_id, type_, "orchestrator", dict(payload))
    return store.append_event(draft.model_copy(update={"timestamp": ts}))


def _seed_running(store: EventStore, run_id: str, ts: datetime) -> None:
    _append_at(store, run_id, EventType.RUN_STARTED, {"agent": "a", "goal": "g"}, ts)


# --------------------------------------------------------------------------- #
# stale_runs
# --------------------------------------------------------------------------- #


def test_stale_running_run_detected(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    stale = stale_runs(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    ours = [s for s in stale if s.run_id == run_id]
    assert len(ours) == 1
    assert ours[0].status is RunStatus.RUNNING


def test_fresh_run_not_stale(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, NOW - timedelta(seconds=10))
    stale = stale_runs(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    assert run_id not in {s.run_id for s in stale}


def test_paused_run_is_stale_able(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    _append_at(store, run_id, EventType.RUN_PAUSED, {"reason": "afk"}, OLD)
    stale = stale_runs(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    ours = [s for s in stale if s.run_id == run_id]
    assert len(ours) == 1
    assert ours[0].status is RunStatus.PAUSED


def test_terminal_run_never_stale(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    _append_at(store, run_id, EventType.RUN_FINISHED, {"result": "ok"}, OLD)
    stale = stale_runs(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    assert run_id not in {s.run_id for s in stale}


def test_staleness_boundary_uses_threshold(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    # age is exactly 86400s: threshold above → not stale; at/below → stale.
    not_yet = stale_runs(store, threshold_s=86401, now=NOW, limit=BIG_LIMIT)
    assert run_id not in {s.run_id for s in not_yet}
    at_edge = stale_runs(store, threshold_s=86400, now=NOW, limit=BIG_LIMIT)
    assert run_id in {s.run_id for s in at_edge}


# --------------------------------------------------------------------------- #
# reap
# --------------------------------------------------------------------------- #


def test_reap_flips_projection_to_errored(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    ev = reap(store, run_id, reason="orphaned: no events for 86400s")
    assert ev is not None
    assert ev.type is EventType.RUN_ERRORED
    assert ev.source == SOURCE_JANITOR
    state = store.project(run_id)
    assert state.status is RunStatus.ERRORED
    assert state.error is not None
    assert state.error.startswith("orphaned")


def test_reap_is_idempotent(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    first = reap(store, run_id)
    assert first is not None
    count_after_first = len(store.replay(run_id))
    assert reap(store, run_id) is None  # already terminal — no double-reap
    assert len(store.replay(run_id)) == count_after_first
    assert store.project(run_id).status is RunStatus.ERRORED


def test_reap_finished_run_is_noop(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    _append_at(store, run_id, EventType.RUN_FINISHED, {"result": "ok"}, OLD)
    assert reap(store, run_id) is None
    assert store.project(run_id).status is RunStatus.FINISHED


def test_reap_unknown_run_is_noop(store: EventStore) -> None:
    ghost = f"test-ghost-{ULID()}"
    assert reap(store, ghost) is None
    assert store.replay(ghost) == []  # reaping must not create a log


def test_reap_links_caused_by_to_last_event(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    last = store.replay(run_id)[-1]
    ev = reap(store, run_id)
    assert ev is not None
    assert ev.caused_by == last.id


# --------------------------------------------------------------------------- #
# reap_stale
# --------------------------------------------------------------------------- #


def test_reap_stale_sweeps_only_stale_active_runs(store: EventStore) -> None:
    stale_a = f"test-{ULID()}"
    stale_b = f"test-{ULID()}"
    done = f"test-{ULID()}"
    fresh = f"test-{ULID()}"
    _seed_running(store, stale_a, OLD)
    _seed_running(store, stale_b, OLD)
    _seed_running(store, done, OLD)
    _append_at(store, done, EventType.RUN_FINISHED, {"result": "ok"}, OLD)
    _seed_running(store, fresh, NOW - timedelta(seconds=5))

    reaped = reap_stale(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    reaped_ids = {e.run_id for e in reaped}
    assert {stale_a, stale_b} <= reaped_ids
    assert done not in reaped_ids
    assert fresh not in reaped_ids
    assert store.project(stale_a).status is RunStatus.ERRORED
    assert store.project(stale_b).status is RunStatus.ERRORED

    # error message records the derived evidence
    err = store.project(stale_a).error
    assert err is not None
    assert err.startswith("orphaned: no events for")
    assert "threshold 3600s" in err

    # idempotent re-sweep: the reaped runs are terminal now, not re-reaped
    again = reap_stale(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    assert {stale_a, stale_b} & {e.run_id for e in again} == set()


def test_liveness_survives_dirty_payloads(store: EventStore, run_id: str) -> None:
    """A historical payload with extra fields (extra="forbid" in the typed
    models) must not kill the janitor — observed in the wild on
    ConfirmationResolved facts. The envelope-level fold ignores payloads."""
    _seed_running(store, run_id, OLD)
    _append_at(
        store,
        run_id,
        EventType.CONFIRMATION_RESOLVED,
        {"approved": False, "by": "policy:unattended-deny"},  # extra key `by`
        OLD,
    )
    stale = stale_runs(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    assert run_id in {s.run_id for s in stale}
    rows = liveness_report(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    assert run_id in {r["run_id"] for r in rows}
    ev = reap(store, run_id)
    assert ev is not None
    # the raw log (not the typed projection) proves the terminal fact landed
    assert store.replay(run_id)[-1].type is EventType.RUN_ERRORED


# --------------------------------------------------------------------------- #
# liveness_report
# --------------------------------------------------------------------------- #


def test_liveness_report_shape_and_staleness(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    rows = liveness_report(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    ours = [r for r in rows if r["run_id"] == run_id]
    assert len(ours) == 1
    row = ours[0]
    assert row["status"] == "running"
    assert row["agent"] == "a"
    assert row["stale"] is True
    assert row["threshold_s"] == 3600
    assert row["age_s"] == pytest.approx(86400, abs=1)
    # timestamptz comes back in the connection's local offset — same instant
    assert row["updated_at"] is not None
    assert datetime.fromisoformat(row["updated_at"]) == OLD


def test_liveness_report_fresh_run_not_stale(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, NOW - timedelta(seconds=30))
    rows = liveness_report(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    ours = [r for r in rows if r["run_id"] == run_id]
    assert len(ours) == 1
    assert ours[0]["stale"] is False
    assert ours[0]["age_s"] == pytest.approx(30, abs=1)


def test_liveness_report_excludes_terminal_runs(store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    _append_at(store, run_id, EventType.RUN_ERRORED, {"error": "boom"}, OLD)
    rows = liveness_report(store, threshold_s=3600, now=NOW, limit=BIG_LIMIT)
    assert run_id not in {r["run_id"] for r in rows}


# --------------------------------------------------------------------------- #
# parse_duration (no Postgres needed)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("90", 90.0),
        ("90s", 90.0),
        ("15m", 900.0),
        ("1h", 3600.0),
        ("1.5h", 5400.0),
        ("2d", 172800.0),
        (" 30 m ", 1800.0),
        ("5M", 300.0),
    ],
)
def test_parse_duration_ok(text: str, expected: float) -> None:
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "h", "-5m", "5w", "1h30m", "abc"])
def test_parse_duration_rejects(text: str) -> None:
    with pytest.raises(ValueError, match="invalid duration"):
        parse_duration(text)


# --------------------------------------------------------------------------- #
# CLI (register mounts onto a fresh app; EventStore() resolves the same DSN
# the store fixture already verified reachable)
# --------------------------------------------------------------------------- #


@pytest.fixture
def cli_app() -> typer.Typer:
    app = typer.Typer(add_completion=False)
    register(app)
    return app


def test_cli_liveness_lists_active_runs(
    cli_app: typer.Typer, store: EventStore, run_id: str
) -> None:
    _seed_running(store, run_id, datetime.now(UTC))
    result = CliRunner().invoke(cli_app, ["liveness", "--threshold", "1h"])
    assert result.exit_code == 0
    assert run_id in result.output


def test_cli_reap_dry_run_does_not_mutate(
    cli_app: typer.Typer, store: EventStore, run_id: str
) -> None:
    _seed_running(store, run_id, OLD)
    result = CliRunner().invoke(cli_app, ["reap", run_id, "--dry-run"])
    assert result.exit_code == 0
    assert "would reap" in result.output
    assert store.project(run_id).status is RunStatus.RUNNING  # untouched


def test_cli_reap_single_run(cli_app: typer.Typer, store: EventStore, run_id: str) -> None:
    _seed_running(store, run_id, OLD)
    result = CliRunner().invoke(cli_app, ["reap", run_id])
    assert result.exit_code == 0
    assert "reaped" in result.output
    assert store.project(run_id).status is RunStatus.ERRORED
    # second invocation: idempotent no-op
    again = CliRunner().invoke(cli_app, ["reap", run_id])
    assert again.exit_code == 0
    assert "nothing to reap" in again.output


def test_cli_rejects_bad_duration(cli_app: typer.Typer) -> None:
    result = CliRunner().invoke(cli_app, ["reap", "--older-than", "5w", "--dry-run"])
    assert result.exit_code == 2
