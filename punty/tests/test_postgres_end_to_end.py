"""The real demo vertical slice, driven end to end against PostgreSQL.

This is the same control-plane code path the SQLite demo uses. Nothing is
stubbed: the app state is built from settings, the store is selected by URL,
and an ordinary execute turn completes without materializing the legacy static
team or an unrelated approval. Afterwards the canonical chain, outbox, and
projections are all checked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from punty.store.base import OUTBOX_PENDING, OUTBOX_PUBLISHED
from punty.store.postgres import PostgresStore
from punty.store.projector import ReadModelProjector


@pytest.fixture()
def postgres_app_state(
    pg_database: Callable[[], str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    dsn = pg_database()
    monkeypatch.setenv("PUNTY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PUNTY_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("PUNTY_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setenv("PUNTY_DB_URL", dsn)
    monkeypatch.setenv("PUNTY_DEMO_SEED", "false")
    # PostgreSQL is the only thing this test varies. Everything else is pinned
    # exactly as `harness_env` pins it, so an operator `.env` exported by
    # `make release-gate-full` cannot reroute the turn to a live provider and
    # push it past the completion budget below.
    monkeypatch.setenv("PUNTY_MODE", "demo")
    monkeypatch.setenv("PUNTY_RUNTIME", "demo")
    monkeypatch.setenv("PUNTY_FAKE_MODEL_ENABLED", "true")
    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "false")
    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "false")
    monkeypatch.setenv("PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION", "false")
    monkeypatch.delenv("NATS_URL", raising=False)
    monkeypatch.delenv("LANCEDB_URI", raising=False)
    monkeypatch.setenv("PUNTY_LOCAL_EXECUTOR_ENABLED", "true")
    monkeypatch.setenv("PUNTY_STATIC_APP_DIR", str(Path.cwd() / "apps/static-demo"))
    monkeypatch.setenv("PUNTY_SCHEMA_DIR", str(Path.cwd() / "schemas"))
    monkeypatch.setenv("PUNTY_EXAMPLES_DIR", str(Path.cwd() / "examples"))
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    state = build_state()
    assert isinstance(state.store, PostgresStore)
    try:
        yield state
    finally:
        state.store.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_demo_vertical_slice_runs_on_postgres(postgres_app_state) -> None:
    state = postgres_app_state
    seeded = await state.control.seed_demo()
    run_id = seeded["run"].id

    for _ in range(120):
        events = state.store.list_events(run_id, limit=10_000)
        if any(event.event_kind == "turn.completed" for event in events):
            break
        await asyncio.sleep(0.05)
    assert any(
        event.event_kind == "turn.completed" and event.payload["status"] == "executed"
        for event in events
    )
    assert state.store.get_run(run_id).state.value == "running"
    assert state.store.list_tasks(run_id) == []
    assert state.store.list_team_instances(run_id) == []
    assert state.store.list_approvals(run_id=run_id) == []
    assert state.journal.verify_chain(run_id) == (True, None)

    assert len(events) > 5

    # Every canonical event produced exactly one pending outbox row.
    assert state.store.count_outbox(OUTBOX_PENDING) == state.store.count_outbox()
    assert state.store.count_outbox() >= len(events)

    projector = ReadModelProjector(state.store)
    projected = projector.drain()
    assert projected == state.store.count_outbox(OUTBOX_PUBLISHED)
    assert state.store.count_outbox(OUTBOX_PENDING) == 0

    summary = projector.run_summary(run_id)
    assert summary is not None
    assert summary["state"] == "running"
    assert summary["event_count"] == len(events)
    assert summary["task_total"] == len(state.store.list_tasks(run_id))
    assert len(projector.transcript(run_id, limit=10_000)) == len(events)
    assert projector.approvals(run_id) == []

    # The projections are derivable from the journal alone.
    before = projector.transcript(run_id, limit=10_000)
    assert projector.rebuild() >= len(events)
    assert projector.transcript(run_id, limit=10_000) == before
