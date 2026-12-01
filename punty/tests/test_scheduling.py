from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from punty.domain import WorkspaceState, WorkspaceTrustState
from punty.errors import Conflict
from punty.scheduling.models import (
    DailySchedule,
    IntervalSchedule,
    OnceSchedule,
    ScheduleCreate,
)
from punty.scheduling.recurrence import (
    format_instant,
    initial_next_run,
    next_after_claim,
    next_daily_after,
)
from punty.store.base import SqlStore


def _active_definition(store: SqlStore) -> str:
    definition = store.upsert_agent_definition(
        {
            "name": "scheduled-root",
            "title": "Scheduled Root",
            "description": "test scheduler root",
            "source": "user",
            "status": "active",
            "version": "1.0.0",
        },
        "sha256:schedule",
    )
    return str(definition["id"])


def _due_schedule(store: SqlStore, now: datetime) -> tuple[str, str]:
    workspace = store.create_workspace("scheduled", "/tmp/scheduled")
    definition_id = _active_definition(store)
    due = format_instant(now - timedelta(minutes=1))
    schedule = store.create_schedule(
        workspace_id=workspace.id,
        title="Due once",
        prompt="Do the scheduled work",
        mode="execute",
        agent_definition_id=definition_id,
        model_profile="logical/general",
        model_selection=None,
        budget_usd=2.0,
        enabled=True,
        schedule=OnceSchedule(run_at=due),
        next_run_at=due,
    )
    return schedule.id, definition_id


def test_fixed_interval_skips_missed_ticks_without_a_catch_up_storm() -> None:
    origin = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    spec = IntervalSchedule(kind="interval", every=15, unit="minutes", start_at=None)
    assert initial_next_run(spec, origin) == origin + timedelta(minutes=15)
    assert next_after_claim(
        spec,
        origin,
        origin + timedelta(hours=2, minutes=2),
    ) == origin + timedelta(hours=2, minutes=15)


def test_daily_schedule_preserves_wall_clock_across_dst() -> None:
    spec = DailySchedule(kind="daily", local_time="02:30", timezone="America/New_York")
    # 02:30 does not exist on the 2026 spring-forward Sunday, so that local
    # calendar day is skipped rather than silently shifting the requested time.
    after = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    assert next_daily_after(spec, after) == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)

    ambiguous = DailySchedule(kind="daily", local_time="01:30", timezone="America/New_York")
    # Fall-back's repeated 01:30 dispatches once, at fold=0 (the first occurrence).
    assert next_daily_after(ambiguous, datetime(2026, 11, 1, 0, 0, tzinfo=UTC)) == datetime(
        2026, 11, 1, 5, 30, tzinfo=UTC
    )


def test_schedule_validation_rejects_bad_timezone_and_naive_instant() -> None:
    with pytest.raises(ValidationError, match="unknown IANA timezone"):
        DailySchedule(kind="daily", local_time="12:00", timezone="Mars/Olympus")
    with pytest.raises(ValueError, match="UTC offset"):
        initial_next_run(
            OnceSchedule(kind="once", run_at="2026-08-10T12:00:00"),
            datetime(2026, 8, 10, 11, 0, tzinfo=UTC),
        )


def test_concurrent_claimers_lease_one_unique_occurrence(any_store: SqlStore) -> None:
    store = any_store
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    schedule_id, _ = _due_schedule(store, now)

    def claim() -> list[object]:
        return store.claim_due_schedules(now, stale_after_seconds=60)

    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = list(pool.map(lambda _: claim(), range(8)))
    claims = [item for batch in batches for item in batch]
    assert len(claims) == 1
    assert claims[0].schedule.id == schedule_id
    assert store.get_schedule(schedule_id).next_run_at == claims[0].scheduled_for

    assert store.claim_due_schedules(now + timedelta(seconds=59), stale_after_seconds=60) == []
    reclaimed = store.claim_due_schedules(now + timedelta(seconds=61), stale_after_seconds=60)
    assert len(reclaimed) == 1
    assert reclaimed[0].occurrence_id == claims[0].occurrence_id
    assert reclaimed[0].claim_token != claims[0].claim_token


def test_run_creation_and_schedule_advance_are_one_atomic_handoff(
    any_store: SqlStore,
) -> None:
    store = any_store
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    schedule_id, _ = _due_schedule(store, now)
    claim = store.claim_due_schedules(now)[0]
    run = store.materialize_schedule_claim(
        claim,
        root_agent="scheduled-root",
        handed_off_at=now,
    )
    completed = store.get_schedule(schedule_id)
    assert completed.status == "completed"
    assert completed.next_run_at is None
    assert completed.last_run_id == run.id
    pending = store.list_pending_schedule_dispatches()
    assert [(item.occurrence_id, item.run_id) for item in pending] == [
        (claim.occurrence_id, run.id)
    ]
    with pytest.raises(Conflict, match="no longer active"):
        store.materialize_schedule_claim(
            claim,
            root_agent="scheduled-root",
            handed_off_at=now,
        )
    assert len(store.list_runs()) == 1


def test_archived_workspace_suspends_claims_until_restored(sqlite_store: SqlStore) -> None:
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    schedule_id, _ = _due_schedule(sqlite_store, now)
    workspace_id = sqlite_store.get_schedule(schedule_id).workspace_id
    sqlite_store.update_workspace(workspace_id, state=WorkspaceState.ARCHIVED)
    assert sqlite_store.claim_due_schedules(now) == []
    sqlite_store.update_workspace(workspace_id, state=WorkspaceState.ACTIVE)
    assert sqlite_store.claim_due_schedules(now)[0].schedule.id == schedule_id


def test_revoked_workspace_suspends_claims_until_retrusted(
    sqlite_store: SqlStore,
) -> None:
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    schedule_id, _ = _due_schedule(sqlite_store, now)
    workspace_id = sqlite_store.get_schedule(schedule_id).workspace_id
    sqlite_store.update_workspace_trust(
        workspace_id,
        WorkspaceTrustState.BLOCKED,
        {"reason": "operator revoked scheduled execution"},
    )
    assert sqlite_store.claim_due_schedules(now) == []
    sqlite_store.update_workspace_trust(
        workspace_id,
        WorkspaceTrustState.TRUSTED,
        {"reason": "operator restored scheduled execution"},
    )
    assert sqlite_store.claim_due_schedules(now)[0].schedule.id == schedule_id


def test_revocation_after_handoff_cancels_pending_dispatch(
    sqlite_store: SqlStore,
) -> None:
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    schedule_id, _ = _due_schedule(sqlite_store, now)
    claim = sqlite_store.claim_due_schedules(now)[0]
    run = sqlite_store.materialize_schedule_claim(
        claim,
        root_agent="scheduled-root",
        handed_off_at=now,
    )
    workspace_id = sqlite_store.get_schedule(schedule_id).workspace_id
    sqlite_store.update_workspace_trust(
        workspace_id,
        WorkspaceTrustState.BLOCKED,
        {"reason": "operator revoked before dispatch"},
    )

    assert sqlite_store.list_pending_schedule_dispatches() == []
    assert sqlite_store.begin_schedule_dispatch(claim.occurrence_id, run.id) is False


@pytest.mark.asyncio
async def test_runner_materializes_and_dispatches_due_job(state) -> None:
    state.control.seed_definitions()
    workspace = state.store.create_workspace(
        "runner", str(state.settings.workspace_root / "runner")
    )
    definition = state.agent_registry.by_name("root-architect")
    now = datetime.now(UTC)
    due = format_instant(now - timedelta(seconds=1))
    scheduled = state.store.create_schedule(
        workspace_id=workspace.id,
        title="Runner dispatch",
        prompt="Respond to the scheduled prompt",
        mode="discuss",
        agent_definition_id=definition["id"],
        model_profile="logical/general",
        model_selection="fake:demo-reasoning",
        budget_usd=1.0,
        enabled=True,
        schedule=OnceSchedule(kind="once", run_at=due),
        next_run_at=due,
    )

    assert await state.scheduler.run_due_once() == 1
    updated = state.store.get_schedule(scheduled.id)
    assert updated.status == "completed"
    assert updated.last_run_id is not None
    created_run = state.store.get_run(updated.last_run_id)
    assert created_run.model_selection == "fake:demo-reasoning"
    assert created_run.root_agent_definition_id == definition["id"]
    # `run_due_once` dispatches through `ControlService.send_message`, which hands
    # the turn to `DemoRuntime.submit_message`; that spawns a task and returns, so
    # the task is already in `_inflight` here and can simply be awaited.
    #
    # This was `await asyncio.sleep(0.05)`, which assumed the turn reached
    # `_ensure_root` within one 50 ms nap. That held only while the runtime's store
    # calls blocked the event loop. Now that they are offloaded, the path costs
    # several loop -> worker -> loop round trips and the nap is no longer long
    # enough: measured on this box, the sleep version failed 7 of 20 runs against
    # the converted runtime and 0 of 20 before it. Waiting for the work rather than
    # for a duration removes the timing assumption instead of enlarging it, and a
    # turn that genuinely hangs now hangs the test instead of passing it.
    await asyncio.gather(*tuple(state.runtime._inflight), return_exceptions=True)
    roots = [
        item
        for item in state.store.list_agent_instances(created_run.id)
        if item.parent_agent_instance_id is None
    ]
    assert roots and roots[0].definition_id == definition["id"]


def test_schedule_management_api_and_archived_workspace_guard(harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        app_state = client.app.state.harness
        app_state.control.seed_definitions()
        definition = app_state.agent_registry.by_name("root-architect")
        workspace = client.post("/api/v1/workspaces", json={"name": "scheduler-api"}).json()
        run_at = format_instant(datetime.now(UTC) + timedelta(hours=1))
        body = ScheduleCreate(
            title="Daily report",
            prompt="Prepare today's report",
            mode="review",
            agent_definition_id=definition["id"],
            model_profile="logical/general",
            model_selection="fake:demo-reasoning",
            budget_usd=3.0,
            enabled=True,
            schedule=OnceSchedule(kind="once", run_at=run_at),
        ).model_dump(mode="json")
        created = client.post(f"/api/v1/workspaces/{workspace['id']}/schedules", json=body)
        assert created.status_code == 201, created.text
        schedule = created.json()
        assert schedule["next_run_at"] == run_at
        assert (
            client.get(f"/api/v1/workspaces/{workspace['id']}/schedules").json()[0]["id"]
            == schedule["id"]
        )
        assert (
            client.post(f"/api/v1/schedules/{schedule['id']}/disable").json()["status"] == "paused"
        )
        assert (
            client.post(f"/api/v1/schedules/{schedule['id']}/enable").json()["status"]
            == "scheduled"
        )
        manual = client.post(f"/api/v1/schedules/{schedule['id']}/run-now")
        assert manual.status_code == 201, manual.text
        assert manual.json()["model_selection"] == "fake:demo-reasoning"
        archived = client.delete(f"/api/v1/schedules/{schedule['id']}")
        assert archived.json()["status"] == "archived"
        assert client.get(f"/api/v1/workspaces/{workspace['id']}/schedules").json() == []

        client.patch(
            f"/api/v1/workspaces/{workspace['id']}",
            json={"state": "archived"},
        )
        rejected = client.post(f"/api/v1/workspaces/{workspace['id']}/schedules", json=body)
        assert rejected.status_code == 403
        assert "archived workspace" in rejected.json()["detail"]
