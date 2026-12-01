"""Read-side query surface: find_runs filters, cross-run grep, aggregates,
idempotent indexes, and the `loom runs` / `loom grep` CLI.

Runs against the real local `loom` Postgres via the shared `store` fixture
(skips cleanly when unreachable). Every test seeds runs with unique
agents/markers, so no cross-test cleanup is needed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import typer
from typer.testing import CliRunner
from ulid import ULID

from loom.events import Event, EventType, worker_source
from loom.query import (
    ensure_indexes,
    find_runs,
    parse_when,
    register,
    run_aggregates,
    search_events,
)
from loom.store import EventStore, RunStatus


def _uid() -> str:
    return str(ULID())


def _new_run_id() -> str:
    return f"test-{ULID()}"


def _start(store: EventStore, run_id: str, agent: str, goal: str = "") -> Event:
    return store.append_event(
        Event.new(run_id, EventType.RUN_STARTED, "orchestrator", {"agent": agent, "goal": goal})
    )


def _finish(store: EventStore, run_id: str, result: str = "ok") -> Event:
    return store.append_event(
        Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": result})
    )


# --------------------------------------------------------------------------- #
# find_runs
# --------------------------------------------------------------------------- #


def test_find_runs_by_agent(store: EventStore, run_id: str) -> None:
    agent = f"agent-{_uid()}"
    _start(store, run_id, agent, goal="the goal")
    other = _new_run_id()
    _start(store, other, f"other-{_uid()}")

    hits = find_runs(agent=agent)
    assert [h.run_id for h in hits] == [run_id]
    hit = hits[0]
    assert hit.status is RunStatus.RUNNING
    assert hit.agent == agent
    assert hit.goal == "the goal"
    assert hit.event_count == 1
    assert hit.last_seq == 0
    assert hit.updated_at is not None


def test_find_runs_by_status(store: EventStore) -> None:
    agent = f"agent-{_uid()}"
    running, finished, errored, paused = (_new_run_id() for _ in range(4))
    for rid in (running, finished, errored, paused):
        _start(store, rid, agent)
    _finish(store, finished)
    store.append_event(Event.new(errored, EventType.RUN_ERRORED, "orchestrator", {"error": "x"}))
    store.append_event(Event.new(paused, EventType.RUN_PAUSED, "human", {"reason": "look"}))

    assert [h.run_id for h in find_runs(agent=agent, status="running")] == [running]
    assert [h.run_id for h in find_runs(agent=agent, status=RunStatus.FINISHED)] == [finished]
    assert [h.run_id for h in find_runs(agent=agent, status="errored")] == [errored]
    assert [h.run_id for h in find_runs(agent=agent, status="paused")] == [paused]
    # resume flips paused back to running (last lifecycle event wins)
    store.append_event(Event.new(paused, EventType.RUN_RESUMED, "human"))
    got = {h.run_id for h in find_runs(agent=agent, status="running")}
    assert got == {running, paused}


def test_find_runs_awaiting_confirmation(store: EventStore, run_id: str) -> None:
    agent = f"agent-{_uid()}"
    _start(store, run_id, agent)
    store.append_event(
        Event.new(run_id, EventType.CONFIRMATION_REQUESTED, worker_source("w1"), {"prompt": "ok?"})
    )
    (hit,) = find_runs(agent=agent)
    assert hit.awaiting_confirmation is True

    store.append_event(
        Event.new(run_id, EventType.CONFIRMATION_RESOLVED, "human", {"approved": True})
    )
    (hit,) = find_runs(agent=agent)
    assert hit.awaiting_confirmation is False


def test_find_runs_time_window(store: EventStore, run_id: str) -> None:
    agent = f"agent-{_uid()}"
    _start(store, run_id, agent)
    now = datetime.now(UTC)
    assert [h.run_id for h in find_runs(agent=agent, since=now - timedelta(minutes=5))] == [run_id]
    assert find_runs(agent=agent, until=now - timedelta(hours=1)) == []
    assert find_runs(agent=agent, since=now + timedelta(hours=1)) == []


def test_find_runs_free_text(store: EventStore, run_id: str) -> None:
    marker = f"needle-{_uid()}"
    _start(store, run_id, f"agent-{_uid()}")
    store.append_event(
        Event.new(
            run_id, EventType.MESSAGE_EMITTED, "human", {"role": "user", "text": f"find {marker}!"}
        )
    )
    assert run_id in [h.run_id for h in find_runs(text=marker)]
    assert find_runs(text=f"absent-{_uid()}") == []
    # the run id itself is searchable too
    assert run_id in [h.run_id for h in find_runs(text=run_id)]


def test_find_runs_limit_and_order(store: EventStore) -> None:
    agent = f"agent-{_uid()}"
    r1, r2, r3 = (_new_run_id() for _ in range(3))
    for rid in (r1, r2, r3):
        _start(store, rid, agent)

    hits = find_runs(agent=agent, limit=2)
    assert len(hits) == 2
    assert hits[0].run_id == r3  # newest activity first
    assert hits[0].updated_at is not None
    assert hits[1].updated_at is not None
    assert hits[0].updated_at >= hits[1].updated_at


def test_find_runs_idle_and_bad_status(store: EventStore, run_id: str) -> None:
    marker = f"idle-{_uid()}"
    store.append_event(
        Event.new(
            run_id, EventType.OBSERVATION_RECEIVED, worker_source("w1"), {"observation": marker}
        )
    )
    hits = find_runs(status="idle", text=marker)
    assert [h.run_id for h in hits] == [run_id]
    assert hits[0].status is RunStatus.IDLE
    try:
        find_runs(status="bogus")
    except ValueError:
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError("expected ValueError for unknown status")


# --------------------------------------------------------------------------- #
# search_events
# --------------------------------------------------------------------------- #


def test_search_events(store: EventStore, run_id: str) -> None:
    marker = f"boom-{_uid()}"
    ev = store.append_event(
        Event.new(
            run_id, EventType.OBSERVATION_RECEIVED, worker_source("w1"), {"observation": marker}
        )
    )
    hits = search_events(marker)
    assert [h.id for h in hits] == [ev.id]
    assert hits[0].payload == {"observation": marker}

    assert search_events(marker, type=EventType.OBSERVATION_RECEIVED)[0].id == ev.id
    assert search_events(marker, type="ObservationReceived")[0].id == ev.id
    assert search_events(marker, type=EventType.RUN_FINISHED) == []
    assert search_events(marker, source=worker_source("w1"))[0].id == ev.id
    assert search_events(marker, source="orchestrator") == []
    assert search_events(marker, run_id=run_id)[0].id == ev.id
    assert search_events(marker, run_id=f"no-such-{_uid()}") == []


def test_search_events_matches_type_and_source(store: EventStore, run_id: str) -> None:
    src = f"worker:grepme-{_uid()}"
    ev = store.append_event(
        Event.new(run_id, EventType.OBSERVATION_RECEIVED, src, {"observation": "x"})
    )
    # case-insensitive substring over the source column
    hits = search_events(src.upper(), run_id=run_id)
    assert [h.id for h in hits] == [ev.id]
    # substring over the type column, narrowed to this run
    assert ev.id in [h.id for h in search_events("ObservationReceived", run_id=run_id)]


def test_search_events_escapes_like_wildcards(store: EventStore, run_id: str) -> None:
    marker = f"pct-{_uid()}"
    literal = store.append_event(
        Event.new(
            run_id, EventType.MESSAGE_EMITTED, "human", {"role": "u", "text": f"100% {marker}"}
        )
    )
    store.append_event(
        Event.new(
            run_id, EventType.MESSAGE_EMITTED, "human", {"role": "u", "text": f"100x {marker}"}
        )
    )
    hits = search_events(f"100% {marker}")
    assert [h.id for h in hits] == [literal.id]  # % is literal, not a wildcard


def test_search_events_limit_newest_first(store: EventStore, run_id: str) -> None:
    marker = f"many-{_uid()}"
    ids = [
        store.append_event(
            Event.new(
                run_id, EventType.MESSAGE_EMITTED, "human", {"role": "u", "text": f"{marker} {i}"}
            )
        ).id
        for i in range(3)
    ]
    hits = search_events(marker, limit=2)
    assert len(hits) == 2
    assert hits[0].id == ids[-1]  # newest first


# --------------------------------------------------------------------------- #
# run_aggregates
# --------------------------------------------------------------------------- #


def test_run_aggregates(store: EventStore, run_id: str) -> None:
    agent = f"agent-{_uid()}"
    _start(store, run_id, agent, goal="g")
    store.append_event(
        Event.new(
            run_id,
            EventType.LLM_REQUESTED,
            worker_source("w1"),
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "x" * 400}]},
        )
    )
    store.append_event(
        Event.new(
            run_id,
            EventType.LLM_RESPONDED,
            worker_source("w1"),
            {"model": "gpt-4o", "text": "y" * 400},
        )
    )
    _finish(store, run_id)

    agg = run_aggregates(run_id)
    assert agg["run_id"] == run_id
    assert agg["event_count"] == 4
    assert agg["counts"] == {
        "RunStarted": 1,
        "LLMRequested": 1,
        "LLMResponded": 1,
        "RunFinished": 1,
    }
    assert agg["status"] == "finished"
    assert agg["agent"] == agent
    assert agg["turns"] == 1
    assert agg["tokens_in"] == 100  # 400 chars ≈ 100 tokens
    assert agg["tokens_out"] == 100
    assert agg["total_tokens"] == 200
    assert agg["cost_usd"] > 0.0
    assert agg["llm_requests"] == 1
    assert agg["llm_responses"] == 1
    assert agg["cached_responses"] == 0
    assert agg["duration_s"] >= 0.0
    assert agg["started_at"] is not None
    assert agg["updated_at"] is not None
    assert agg["updated_at"] >= agg["started_at"]


def test_run_aggregates_unknown_run() -> None:
    try:
        agg = run_aggregates(f"no-such-{_uid()}")
    except psycopg.OperationalError:
        import pytest

        pytest.skip("Postgres not reachable; skipping")
    assert agg["event_count"] == 0
    assert agg["counts"] == {}
    assert agg["status"] == "idle"
    assert agg["cost_usd"] == 0.0
    assert agg["duration_s"] == 0.0


# --------------------------------------------------------------------------- #
# ensure_indexes
# --------------------------------------------------------------------------- #


def test_ensure_indexes_idempotent(store: EventStore) -> None:
    first = ensure_indexes()
    second = ensure_indexes()  # safe to call repeatedly
    assert "events_ts_idx" in first
    assert first == second
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT indexname FROM pg_indexes WHERE indexname = 'events_ts_idx'")
        assert cur.fetchone() is not None
        if "events_payload_trgm_idx" in first:
            cur.execute(
                "SELECT indexname FROM pg_indexes WHERE indexname = 'events_payload_trgm_idx'"
            )
            assert cur.fetchone() is not None


# --------------------------------------------------------------------------- #
# parse_when
# --------------------------------------------------------------------------- #


def test_parse_when_relative_and_iso() -> None:
    now = datetime.now(UTC)
    got = parse_when("2h")
    assert timedelta(hours=1, minutes=59) < now - got < timedelta(hours=2, minutes=1)
    aware = parse_when("2026-07-11T10:00:00+00:00")
    assert aware.tzinfo is not None
    naive = parse_when("2026-07-11 10:00:00")
    assert naive.tzinfo is not None  # localized, comparable against timestamptz
    try:
        parse_when("notatime")
    except ValueError:
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError("expected ValueError")


# --------------------------------------------------------------------------- #
# CLI — loom runs / loom grep
# --------------------------------------------------------------------------- #


def test_cli_runs_and_grep(store: EventStore, run_id: str) -> None:
    agent = f"agent-{_uid()}"
    marker = f"cli-{_uid()}"
    _start(store, run_id, agent, goal=f"do the {marker} thing")
    store.append_event(
        Event.new(run_id, EventType.MESSAGE_EMITTED, "human", {"role": "user", "text": marker})
    )

    app = typer.Typer()
    register(app)
    runner = CliRunner()

    res = runner.invoke(app, ["runs", "--agent", agent])
    assert res.exit_code == 0, res.output
    assert run_id in res.output
    assert "running" in res.output

    res = runner.invoke(app, ["runs", "--agent", agent, "--grep", marker, "--since", "1h"])
    assert res.exit_code == 0, res.output
    assert run_id in res.output

    res = runner.invoke(app, ["runs", "--agent", f"absent-{_uid()}"])
    assert res.exit_code == 0
    assert "(no matching runs)" in res.output

    res = runner.invoke(app, ["grep", marker, "--run", run_id])
    assert res.exit_code == 0, res.output
    assert run_id in res.output
    assert "MessageEmitted" in res.output

    res = runner.invoke(app, ["grep", marker, "--type", "MessageEmitted", "--source", "human"])
    assert res.exit_code == 0, res.output
    assert run_id in res.output

    res = runner.invoke(app, ["grep", f"absent-{_uid()}"])
    assert res.exit_code == 0
    assert "(no matching events)" in res.output


def test_cli_bad_inputs_exit_2(store: EventStore) -> None:
    app = typer.Typer()
    register(app)
    runner = CliRunner()
    assert runner.invoke(app, ["runs", "--since", "notatime"]).exit_code == 2
    assert runner.invoke(app, ["runs", "--status", "bogus"]).exit_code == 2
    assert runner.invoke(app, ["grep", "x", "--type", "NoSuchType"]).exit_code == 2
