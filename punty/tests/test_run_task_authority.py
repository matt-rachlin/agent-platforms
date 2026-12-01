"""Runs and tasks refuse illegal state, and authority mutations leave an audit trail."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from punty.scheduling.models import OnceSchedule, ScheduleCreate
from punty.scheduling.recurrence import format_instant


@pytest.fixture()
def client(harness_env: Path) -> Any:
    from punty.api.app import create_app

    with TestClient(create_app()) as test_client:
        test_client.app.state.harness.control.seed_definitions()
        yield test_client


def _workspace(client: Any) -> dict[str, Any]:
    return client.post("/api/v1/workspaces", json={"name": "authority"}).json()


def _run(client: Any, workspace: dict[str, Any], **overrides: Any) -> Any:
    body = {"title": "authority run", "model_profile": "logical/general"} | overrides
    return client.post(f"/api/v1/workspaces/{workspace['id']}/runs", json=body)


def _events(client: Any, run_id: str) -> list[dict[str, Any]]:
    return client.get(f"/api/v1/runs/{run_id}/events/snapshot").json()


# -- B8: run creation validates its model route ----------------------------------------
def test_create_run_refuses_an_unroutable_model_profile(client) -> None:
    workspace = _workspace(client)

    refused = _run(client, workspace, model_profile="logical/nope")

    assert refused.status_code == 422
    assert "logical/nope" in refused.json()["detail"]
    assert client.get(f"/api/v1/workspaces/{workspace['id']}/runs").json() == []


def test_create_run_accepts_a_routable_profile(client) -> None:
    workspace = _workspace(client)
    assert _run(client, workspace).status_code == 201


def test_create_run_idempotency_key_rejects_a_different_body(client) -> None:
    workspace = _workspace(client)
    headers = {"Idempotency-Key": "run-key-1"}
    first = _run(client, workspace, title="first")
    assert first.status_code == 201
    first = client.post(
        f"/api/v1/workspaces/{workspace['id']}/runs",
        json={"title": "first", "model_profile": "logical/general"},
        headers=headers,
    )
    assert first.status_code == 201

    replay = client.post(
        f"/api/v1/workspaces/{workspace['id']}/runs",
        json={"title": "second", "model_profile": "logical/general"},
        headers=headers,
    )

    assert replay.status_code == 409
    same = client.post(
        f"/api/v1/workspaces/{workspace['id']}/runs",
        json={"title": "first", "model_profile": "logical/general"},
        headers=headers,
    )
    assert same.status_code == 201 and same.json()["id"] == first.json()["id"]


def test_create_run_rejects_an_unbounded_idempotency_key(client) -> None:
    workspace = _workspace(client)
    refused = client.post(
        f"/api/v1/workspaces/{workspace['id']}/runs",
        json={"title": "long key", "model_profile": "logical/general"},
        headers={"Idempotency-Key": "x" * 201},
    )
    assert refused.status_code == 422


# -- B8: the task state machine --------------------------------------------------------
@pytest.mark.parametrize(
    ("first", "second"),
    [("completed", "running"), ("cancelled", "completed"), ("completed", "queued")],
)
def test_terminal_tasks_refuse_to_move(client, first: str, second: str) -> None:
    workspace = _workspace(client)
    run = _run(client, workspace).json()
    task = client.post(f"/api/v1/runs/{run['id']}/tasks", json={"title": "state machine"}).json()
    assert client.patch(f"/api/v1/tasks/{task['id']}", json={"state": first}).status_code == 200

    refused = client.patch(f"/api/v1/tasks/{task['id']}", json={"state": second})

    assert refused.status_code == 409
    assert client.get(f"/api/v1/runs/{run['id']}/tasks").json()[0]["state"] == first


def test_a_failed_task_may_be_retried(client) -> None:
    workspace = _workspace(client)
    run = _run(client, workspace).json()
    task = client.post(f"/api/v1/runs/{run['id']}/tasks", json={"title": "retry"}).json()
    client.patch(f"/api/v1/tasks/{task['id']}", json={"state": "failed"})

    retried = client.patch(f"/api/v1/tasks/{task['id']}", json={"state": "queued"})

    assert retried.status_code == 200 and retried.json()["state"] == "queued"


def test_tasks_cannot_be_created_or_advanced_on_a_cancelled_run(client) -> None:
    workspace = _workspace(client)
    run = _run(client, workspace).json()
    task = client.post(f"/api/v1/runs/{run['id']}/tasks", json={"title": "before"}).json()
    assert client.post(f"/api/v1/runs/{run['id']}/cancel").json()["state"] == "cancelled"

    created = client.post(f"/api/v1/runs/{run['id']}/tasks", json={"title": "after"})
    advanced = client.patch(f"/api/v1/tasks/{task['id']}", json={"state": "running"})

    assert created.status_code == 409
    assert advanced.status_code == 409
    # The message endpoint already refused this; the task endpoints now agree.
    message = client.post(f"/api/v1/runs/{run['id']}/messages", json={"content": "still there?"})
    assert message.status_code == 422


def test_a_task_cannot_be_created_directly_in_a_terminal_state(client) -> None:
    workspace = _workspace(client)
    run = _run(client, workspace).json()

    refused = client.post(
        f"/api/v1/runs/{run['id']}/tasks", json={"title": "born done", "state": "completed"}
    )

    assert refused.status_code == 409


# -- B9: authority mutations are auditable ---------------------------------------------
def test_repointing_a_runs_model_route_is_journalled(client) -> None:
    workspace = _workspace(client)
    run = _run(client, workspace).json()

    updated = client.patch(
        f"/api/v1/runs/{run['id']}",
        json={"model_profile": "logical/general", "model_selection": "fake:demo-reasoning"},
    )

    assert updated.status_code == 200
    recorded = [
        event for event in _events(client, run["id"]) if event["event_kind"] == "run.updated"
    ]
    assert len(recorded) == 1
    payload = recorded[0]["payload"]
    assert payload["model_selection"] == "fake:demo-reasoning"
    assert payload["previous_model_selection"] is None
    assert recorded[0]["actor"]["type"] == "operator"


def test_schedule_lifecycle_is_journalled(client) -> None:
    app_state = client.app.state.harness
    definition = app_state.agent_registry.by_name("root-architect")
    workspace = _workspace(client)
    body = ScheduleCreate(
        title="Nightly",
        prompt="Prepare the report",
        mode="review",
        agent_definition_id=definition["id"],
        model_profile="logical/general",
        model_selection="fake:demo-reasoning",
        budget_usd=1.0,
        enabled=True,
        schedule=OnceSchedule(
            kind="once", run_at=format_instant(datetime.now(UTC) + timedelta(hours=1))
        ),
    ).model_dump(mode="json")

    schedule = client.post(f"/api/v1/workspaces/{workspace['id']}/schedules", json=body).json()
    client.post(f"/api/v1/schedules/{schedule['id']}/disable")
    client.post(f"/api/v1/schedules/{schedule['id']}/enable")
    client.post(f"/api/v1/schedules/{schedule['id']}/run-now")
    client.delete(f"/api/v1/schedules/{schedule['id']}")

    kinds = [
        event["event_kind"]
        for event in client.get(f"/api/v1/workspaces/{workspace['id']}/events/snapshot").json()
        if event["event_kind"].startswith("schedule.")
    ]
    assert kinds == [
        "schedule.created",
        "schedule.disabled",
        "schedule.enabled",
        "schedule.run_requested",
        "schedule.archived",
    ]


def test_schedule_created_disabled_still_validates_its_timing(client) -> None:
    app_state = client.app.state.harness
    definition = app_state.agent_registry.by_name("root-architect")
    workspace = _workspace(client)
    body = ScheduleCreate(
        title="Never runnable",
        prompt="Prepare the report",
        mode="review",
        agent_definition_id=definition["id"],
        model_profile="logical/general",
        budget_usd=1.0,
        enabled=False,
        schedule=OnceSchedule(
            kind="once", run_at=format_instant(datetime.now(UTC) - timedelta(days=2))
        ),
    ).model_dump(mode="json")

    refused = client.post(f"/api/v1/workspaces/{workspace['id']}/schedules", json=body)

    assert refused.status_code >= 400
    assert client.get(f"/api/v1/workspaces/{workspace['id']}/schedules").json() == []
