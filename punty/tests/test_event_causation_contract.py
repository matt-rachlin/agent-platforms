"""Canonical-event correctness: causal links, run lifecycle, snapshot pagination.

These cover defects found by live verification of the running service:

* ``causation_id`` was null across the primary lifecycle, so events could be grouped
  by correlation but never traversed causally;
* ``causation_id`` sometimes held an aggregate id (``msg_``/``toolcall_``), a dangling
  reference no consumer can resolve;
* ``run.started`` was re-emitted on every turn, corrupting run start time and duration;
* snapshots silently truncated at 1000 rows and ignored ``limit``;
* chain verification and snapshots answered 200 for a run id that does not exist;
* workspace-scoped chains had no verifier at all.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from punty.domain import RunCreate, WorkspaceCreate
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.ids import event_causation_id, is_typed_id, new_id


def _append(state, workspace_id: str, run_id: str | None, kind: str, **kwargs):
    return state.journal.append_sync(
        EventAppend(
            event_kind=kind,
            workspace_id=workspace_id,
            run_id=run_id,
            aggregate=AggregateRef(type="run", id=run_id or workspace_id),
            actor=Actor(type="system", id="test"),
            payload={},
            correlation_id="corr_test",
            **kwargs,
        )
    )


def _seed(state, name: str = "causation"):
    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(workspace.id, "run", "root-architect", "logical/general", 1.0)
    return workspace, run


# --------------------------------------------------------------------------------------
# F3 — causation_id must be an event id
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value",
    [
        new_id("msg"),
        new_id("toolcall"),
        new_id("approval"),
        new_id("turn"),
        new_id("modelreq"),
        "evt_not_a_ulid",
        "",
    ],
)
def test_event_append_rejects_a_non_event_causation_id(value: str) -> None:
    with pytest.raises(ValueError, match="causation_id"):
        EventAppend(
            event_kind="run.started",
            workspace_id="ws_x",
            aggregate=AggregateRef(type="run", id="run_x"),
            actor=Actor(type="system", id="test"),
            causation_id=value,
        )


def test_event_append_accepts_an_event_id_or_null() -> None:
    event_id = new_id("evt")
    assert (
        EventAppend(
            event_kind="run.started",
            workspace_id="ws_x",
            aggregate=AggregateRef(type="run", id="run_x"),
            actor=Actor(type="system", id="test"),
            causation_id=event_id,
        ).causation_id
        == event_id
    )
    assert (
        EventAppend(
            event_kind="run.started",
            workspace_id="ws_x",
            aggregate=AggregateRef(type="run", id="run_x"),
            actor=Actor(type="system", id="test"),
        ).causation_id
        is None
    )


def test_event_causation_id_filters_non_event_references() -> None:
    event_id = new_id("evt")
    assert event_causation_id(event_id) == event_id
    assert event_causation_id(new_id("toolcall")) is None
    assert event_causation_id(None) is None
    assert event_causation_id(123) is None
    assert is_typed_id(event_id, "evt") is True
    assert is_typed_id(new_id("msg"), "evt") is False


def test_journal_rejects_a_non_event_causation_at_append_time(state) -> None:
    workspace, run = _seed(state, "append-guard")
    with pytest.raises(ValueError, match="causation_id"):
        _append(
            state,
            workspace.id,
            run.id,
            "run.started",
            causation_id=new_id("msg"),
        )


@pytest.mark.asyncio
async def test_message_delivery_points_at_the_send_event_not_the_message_id(
    state,
) -> None:
    """``agent.message_delivered`` carried ``msg_...`` — a reference into no journal."""

    workspace = await state.control.create_workspace(WorkspaceCreate(name="messaging-causation"))
    run = await state.control.create_run(workspace.id, RunCreate(title="messaging"))
    root = await state.runtime._ensure_root(run.id, new_id("corr"))

    from punty.domain import AgentMessageCreate

    await state.messaging.send(
        AgentMessageCreate(
            run_id=run.id,
            sender_agent_instance_id=root.instance.id,
            recipient_agent_instance_id=None,
            message_type="inform",
            content="hello",
        )
    )
    events = state.journal.list(run.id, limit=10_000)
    sent = [item for item in events if item.event_kind == "agent.message_sent"]
    delivered = [item for item in events if item.event_kind == "agent.message_delivered"]
    assert sent and delivered
    assert delivered[-1].causation_id == sent[-1].event_id
    # The message aggregate id is still recoverable, just not as a causal link.
    assert delivered[-1].aggregate.id == sent[-1].aggregate.id
    assert delivered[-1].payload["agent_message_id"] == sent[-1].aggregate.id


@pytest.mark.asyncio
async def test_no_run_event_has_a_dangling_causation_reference(state) -> None:
    """Every causation_id in a real run must resolve to an event in the journal."""

    workspace = await state.control.create_workspace(WorkspaceCreate(name="dangling-scan"))
    run = await state.control.create_run(workspace.id, RunCreate(title="scan"))
    await state.runtime.process_message(run.id, "Do a small thing.", "execute")

    events = state.journal.list(run.id, limit=100_000)
    known = {item.event_id for item in events}
    dangling = [
        (item.event_kind, item.causation_id)
        for item in events
        if item.causation_id is not None and item.causation_id not in known
    ]
    assert dangling == []


# --------------------------------------------------------------------------------------
# F2/F4 — run lifecycle and causal chain
# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_run_started_is_emitted_once_and_later_turns_resume(state) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="lifecycle-once"))
    run = await state.control.create_run(workspace.id, RunCreate(title="lifecycle"))

    await state.runtime.process_message(run.id, "First turn.", "discuss")
    await state.runtime.process_message(run.id, "Second turn.", "discuss")
    await state.runtime.process_message(run.id, "Third turn.", "discuss")

    kinds = [item.event_kind for item in state.journal.list(run.id, limit=10_000)]
    assert kinds.count("run.started") == 1, kinds
    assert kinds.count("run.resumed") == 2, kinds
    assert kinds.index("run.started") < kinds.index("run.resumed")


@pytest.mark.asyncio
async def test_primary_lifecycle_causal_chain_is_traversable(state) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="lifecycle-chain"))
    run = await state.control.create_run(workspace.id, RunCreate(title="chain"))
    await state.runtime.process_message(run.id, "First turn.", "discuss")

    events = state.journal.list(run.id, limit=10_000)
    by_id = {item.event_id: item for item in events}
    first = {}
    for item in events:
        first.setdefault(item.event_kind, item)

    created = first["run.created"]
    started = first["run.started"]
    turn_started = first["turn.started"]

    assert started.causation_id == created.event_id
    assert turn_started.causation_id == started.event_id

    # Every event of the turn descends from turn.started, and the whole chain walks
    # back to run.created without dead-ending.
    for kind in (
        "agent.validated",
        "agent.instance_created",
        "agent.instance_started",
        "context.manifest_created",
        "turn.completed",
    ):
        event = first.get(kind)
        assert event is not None, kind
        assert event.causation_id is not None, kind
        seen: set[str] = set()
        cursor = event
        while cursor.causation_id is not None:
            assert cursor.event_id not in seen, f"causal cycle at {kind}"
            seen.add(cursor.event_id)
            cursor = by_id[cursor.causation_id]
        assert cursor.event_id == created.event_id, kind


@pytest.mark.asyncio
async def test_run_cancelled_points_at_the_cancel_request(state) -> None:
    workspace = await state.control.create_workspace(WorkspaceCreate(name="cancel-chain"))
    run = await state.control.create_run(workspace.id, RunCreate(title="cancel"))
    await state.control.cancel_run(run.id)

    events = state.journal.list(run.id, limit=10_000)
    requested = next(item for item in events if item.event_kind == "run.cancel_requested")
    cancelled = next(item for item in events if item.event_kind == "run.cancelled")
    assert cancelled.causation_id == requested.event_id


# --------------------------------------------------------------------------------------
# F5/F6/F9 — snapshot pagination and existence guards
# --------------------------------------------------------------------------------------
def test_run_snapshot_honours_limit_and_signals_truncation(state, harness_env) -> None:
    from punty.api.app import create_app

    workspace, run = _seed(state, "snapshot-run")
    for index in range(5):
        _append(state, workspace.id, run.id, "run.started", metadata={"i": index})

    with TestClient(create_app()) as client:
        response = client.get(f"/api/v1/runs/{run.id}/events/snapshot", params={"limit": 2})
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 2
        assert response.headers["X-Snapshot-Limit"] == "2"
        assert response.headers["X-Snapshot-Count"] == "2"
        assert response.headers["X-Snapshot-Has-More"] == "true"
        cursor = int(response.headers["X-Snapshot-Next-Cursor"])
        assert cursor == body[-1]["sequence"]

        rest = client.get(
            f"/api/v1/runs/{run.id}/events/snapshot",
            params={"limit": 100, "after_sequence": cursor},
        )
        assert rest.headers["X-Snapshot-Has-More"] == "false"
        assert len(rest.json()) == 3

        # The limit is bounded: the declared page size is the maximum.
        assert (
            client.get(f"/api/v1/runs/{run.id}/events/snapshot", params={"limit": 1001}).status_code
            == 422
        )
        assert (
            client.get(f"/api/v1/runs/{run.id}/events/snapshot", params={"limit": 0}).status_code
            == 422
        )


def test_workspace_snapshot_honours_limit_and_signals_truncation(state, harness_env) -> None:
    from punty.api.app import create_app

    workspace, run = _seed(state, "snapshot-ws")
    for _ in range(4):
        _append(state, workspace.id, run.id, "run.started")

    with TestClient(create_app()) as client:
        response = client.get(
            f"/api/v1/workspaces/{workspace.id}/events/snapshot", params={"limit": 2}
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 2
        assert response.headers["X-Snapshot-Has-More"] == "true"
        assert int(response.headers["X-Snapshot-Next-Cursor"]) == body[-1]["global_sequence"]


def test_run_snapshot_rejects_a_negative_cursor(state, harness_env) -> None:
    from punty.api.app import create_app

    _, run = _seed(state, "negative-cursor")
    with TestClient(create_app()) as client:
        response = client.get(
            f"/api/v1/runs/{run.id}/events/snapshot", params={"after_sequence": -5}
        )
        assert response.status_code == 422


def test_unknown_run_is_not_a_healthy_empty_chain(state, harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        assert client.get("/api/v1/runs/run_DOES_NOT_EXIST/events/snapshot").status_code == 404
        assert client.get("/api/v1/runs/run_DOES_NOT_EXIST/event-chain/verify").status_code == 404
        assert (
            client.get("/api/v1/workspaces/ws_DOES_NOT_EXIST/event-chain/verify").status_code == 404
        )


# --------------------------------------------------------------------------------------
# F7 — workspace chain verification
# --------------------------------------------------------------------------------------
def test_workspace_chain_verifies_and_detects_tampering(state) -> None:
    workspace, run = _seed(state, "ws-chain")
    for _ in range(3):
        state.journal.append_sync(
            EventAppend(
                event_kind="skill.definition_created",
                workspace_id=workspace.id,
                aggregate=AggregateRef(type="skill_definition", id=new_id("skill")),
                actor=Actor(type="system", id="test"),
                payload={},
            )
        )
    # A run-scoped event must not disturb the workspace chain.
    _append(state, workspace.id, run.id, "run.started")

    scoped = state.journal.list_workspace_scoped(workspace.id, limit=1000)
    assert [item.sequence for item in scoped] == [1, 2, 3]
    assert all(item.run_id is None for item in scoped)
    assert state.journal.verify_workspace_chain(workspace.id) == (True, None)
    assert state.journal.latest_workspace_scoped_sequence(workspace.id) == 3
    assert state.journal.verify_chain(run.id) == (True, None)

    with state.store.transaction() as conn:
        conn.execute(
            "UPDATE events SET payload_json=? WHERE workspace_id=? AND run_id IS NULL "
            "AND sequence=2",
            ('{"tampered":true}', workspace.id),
        )
    valid, failed = state.journal.verify_workspace_chain(workspace.id)
    assert valid is False
    assert failed is not None
    # The run chain is independent and still verifies.
    assert state.journal.verify_chain(run.id) == (True, None)


def test_workspace_chain_verify_endpoint(state, harness_env) -> None:
    from punty.api.app import create_app

    workspace, _ = _seed(state, "ws-chain-api")
    state.journal.append_sync(
        EventAppend(
            event_kind="skill.definition_created",
            workspace_id=workspace.id,
            aggregate=AggregateRef(type="skill_definition", id=new_id("skill")),
            actor=Actor(type="system", id="test"),
            payload={},
        )
    )
    with TestClient(create_app()) as client:
        expected = state.journal.latest_workspace_scoped_sequence(workspace.id)
        assert expected >= 1
        response = client.get(f"/api/v1/workspaces/{workspace.id}/event-chain/verify")
        assert response.status_code == 200
        assert response.json() == {
            "valid": True,
            "failed_event_id": None,
            "latest_sequence": expected,
        }
