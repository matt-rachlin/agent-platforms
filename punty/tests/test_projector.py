"""Read-model projector: consumption, idempotent redelivery, and rebuild."""

from __future__ import annotations

import pytest

from punty.store.base import OUTBOX_PENDING, OUTBOX_PUBLISHED, SqlStore
from punty.store.projector import PROJECTION_TABLES, ReadModelProjector
from tests.store_helpers import append, journal_for, seed_run


def _seed_activity(store: SqlStore) -> tuple[str, str, str]:
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    task_id = "task_00000000000000000000000001"
    append(
        journal,
        kind="run.created",
        workspace_id=workspace_id,
        run_id=run_id,
        payload={"title": "durability run"},
    )
    append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)
    append(
        journal,
        kind="agent.instance_created",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="agent_instance",
        aggregate_id="agentinst_1",
        payload={"name": "root"},
    )
    append(
        journal,
        kind="task.created",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "prove atomicity"},
    )
    append(
        journal,
        kind="approval.requested",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="approval",
        aggregate_id="approval_1",
        payload={"kind": "tool", "title": "run shell"},
    )
    append(
        journal,
        kind="model.usage_recorded",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="model_request",
        aggregate_id="modelreq_1",
        payload={
            "input_tokens": 120,
            "output_tokens": 40,
            "total_tokens": 160,
            "estimated_cost_usd": 0.0025,
        },
    )
    append(
        journal,
        kind="model.request_completed",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="model_request",
        aggregate_id="modelreq_1",
        payload={"model": "demo"},
    )
    append(
        journal,
        kind="task.completed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"evidence": ["log.txt"]},
    )
    append(
        journal,
        kind="approval.decided",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="approval",
        aggregate_id="approval_1",
        payload={"state": "approved"},
    )
    append(
        journal,
        kind="run.completed",
        workspace_id=workspace_id,
        run_id=run_id,
        payload={"status": "completed"},
    )
    return workspace_id, run_id, task_id


def test_projector_builds_every_read_model(any_store: SqlStore) -> None:
    store = any_store
    _, run_id, task_id = _seed_activity(store)
    projector = ReadModelProjector(store)

    assert store.count_outbox(OUTBOX_PENDING) == 10
    assert projector.drain() == 10
    assert store.count_outbox(OUTBOX_PENDING) == 0
    assert store.count_outbox(OUTBOX_PUBLISHED) == 10

    summary = projector.run_summary(run_id)
    assert summary is not None
    assert summary["state"] == "completed"
    assert summary["event_count"] == 10
    assert summary["task_total"] == 1
    assert summary["task_completed"] == 1
    assert summary["agent_count"] == 1
    assert summary["model_calls"] == 1
    assert summary["approvals_pending"] == 0
    assert summary["last_event_kind"] == "run.completed"
    assert round(float(summary["cost_usd"]), 6) == 0.0025

    transcript = projector.transcript(run_id)
    assert [row["sequence"] for row in transcript] == list(range(1, 11))
    assert transcript[3]["summary"] == "prove atomicity"

    board = projector.task_board(run_id)
    assert len(board) == 1
    assert board[0]["task_id"] == task_id
    assert board[0]["state"] == "completed"
    assert board[0]["title"] == "prove atomicity"

    approvals = projector.approvals(run_id)
    assert [row["state"] for row in approvals] == ["approved"]
    assert approvals[0]["decided_at"] is not None

    cost = projector.cost(run_id)
    assert cost is not None
    assert cost["input_tokens"] == 120
    assert cost["output_tokens"] == 40

    assert projector.offset() == max(event.global_sequence for event in store.list_events(run_id))


def test_redelivery_does_not_double_count(any_store: SqlStore) -> None:
    """Re-projecting the same outbox rows must be a no-op, not a double increment."""
    store = any_store
    _, run_id, _ = _seed_activity(store)
    projector = ReadModelProjector(store)
    projector.drain()
    first = projector.run_summary(run_id)

    assert store.requeue_outbox() == 10
    assert projector.drain() == 10
    assert projector.run_summary(run_id) == first
    assert len(projector.transcript(run_id)) == 10
    assert len(projector.task_board(run_id)) == 1


def test_projections_rebuild_from_the_events_table_alone(any_store: SqlStore) -> None:
    store = any_store
    _, run_id, _ = _seed_activity(store)
    projector = ReadModelProjector(store)
    projector.drain()
    expected = {
        "summary": projector.run_summary(run_id),
        "transcript": projector.transcript(run_id),
        "board": projector.task_board(run_id),
        "approvals": projector.approvals(run_id),
        "cost": projector.cost(run_id),
    }

    # Wipe every derived table, keeping only the canonical journal.
    with store.transaction() as conn:
        for table in PROJECTION_TABLES:
            store.execute(conn, f"DELETE FROM {table}")
    assert projector.run_summary(run_id) is None

    assert projector.rebuild() == 10
    assert projector.run_summary(run_id) == expected["summary"]
    assert projector.transcript(run_id) == expected["transcript"]
    assert projector.task_board(run_id) == expected["board"]
    assert projector.approvals(run_id) == expected["approvals"]
    assert projector.cost(run_id) == expected["cost"]


def test_task_removal_tombstone_survives_redelivery_and_rebuild(any_store: SqlStore) -> None:
    store = any_store
    workspace_id, run_id, task_id = _seed_activity(store)
    journal = journal_for(store)
    append(
        journal,
        kind="task.removed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "prove atomicity", "state": "completed", "removed": True},
    )
    # A delayed lifecycle writer must not resurrect an ID after its tombstone.
    append(
        journal,
        kind="task.completed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "prove atomicity", "state": "completed"},
    )
    projector = ReadModelProjector(store)

    assert journal.verify_chain(run_id) == (True, None)
    assert projector.drain() == 12
    assert projector.task_board(run_id) == []
    summary = projector.run_summary(run_id)
    assert summary is not None
    assert summary["event_count"] == 12
    assert summary["task_total"] == 0
    assert summary["task_completed"] == 0
    assert [row["event_kind"] for row in projector.transcript(run_id)[-2:]] == [
        "task.removed",
        "task.completed",
    ]

    # Full outbox redelivery must not let the older task.created event resurrect it.
    assert store.requeue_outbox() == 12
    assert projector.drain(batch_size=1) == 12
    assert projector.task_board(run_id) == []
    assert projector.run_summary(run_id) == summary

    # A clean rebuild reads only the canonical journal and reaches the same tombstoned state.
    assert projector.rebuild(batch_size=1) == 12
    assert projector.task_board(run_id) == []
    assert projector.run_summary(run_id) == summary


def test_task_completion_counter_tracks_transitions_before_removal(
    any_store: SqlStore,
) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    task_id = "task_00000000000000000000000002"
    append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    append(
        journal,
        kind="task.created",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "transition task", "state": "queued"},
    )
    append(
        journal,
        kind="task.completed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "transition task", "state": "completed"},
    )
    append(
        journal,
        kind="task.failed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "transition task", "state": "failed"},
    )
    append(
        journal,
        kind="task.removed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "transition task", "state": "failed", "removed": True},
    )
    projector = ReadModelProjector(store)

    assert projector.drain() == 5
    summary = projector.run_summary(run_id)
    assert summary is not None
    assert summary["task_total"] == 0
    assert summary["task_completed"] == 0
    assert projector.task_board(run_id) == []

    assert projector.rebuild(batch_size=1) == 5
    rebuilt = projector.run_summary(run_id)
    assert rebuilt is not None
    assert rebuilt["task_total"] == 0
    assert rebuilt["task_completed"] == 0
    assert projector.task_board(run_id) == []


def test_reopened_task_is_no_longer_counted_completed_before_removal(
    any_store: SqlStore,
) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    task_id = "task_00000000000000000000000003"
    append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    for kind, state in (
        ("task.created", "queued"),
        ("task.completed", "completed"),
        ("task.queued", "queued"),
    ):
        append(
            journal,
            kind=kind,
            workspace_id=workspace_id,
            run_id=run_id,
            task_id=task_id,
            aggregate_type="task",
            aggregate_id=task_id,
            payload={"title": "reopened task", "state": state},
        )
    projector = ReadModelProjector(store)

    assert projector.drain() == 4
    summary = projector.run_summary(run_id)
    assert summary is not None
    assert summary["task_total"] == 1
    assert summary["task_completed"] == 0
    assert projector.task_board(run_id)[0]["state"] == "queued"

    append(
        journal,
        kind="task.removed",
        workspace_id=workspace_id,
        run_id=run_id,
        task_id=task_id,
        aggregate_type="task",
        aggregate_id=task_id,
        payload={"title": "reopened task", "state": "queued", "removed": True},
    )
    assert projector.drain() == 1
    removed_summary = projector.run_summary(run_id)
    assert removed_summary is not None
    assert removed_summary["task_total"] == 0
    assert removed_summary["task_completed"] == 0
    assert projector.task_board(run_id) == []

    assert projector.rebuild(batch_size=1) == 5
    assert projector.task_board(run_id) == []
    rebuilt = projector.run_summary(run_id)
    assert rebuilt is not None
    assert rebuilt["task_total"] == 0
    assert rebuilt["task_completed"] == 0


def test_a_failing_projection_leaves_the_outbox_pending(any_store: SqlStore) -> None:
    """A crash mid-batch must not consume the batch."""
    store = any_store
    _, run_id, _ = _seed_activity(store)
    projector = ReadModelProjector(store)

    class Boom(RuntimeError):
        pass

    original = projector._apply
    calls = {"n": 0}

    def exploding(conn: object, record: object) -> None:
        calls["n"] += 1
        if calls["n"] == 3:
            raise Boom("projection handler crashed")
        original(conn, record)  # type: ignore[arg-type]

    projector._apply = exploding  # type: ignore[method-assign]
    with pytest.raises(Boom):
        projector.run_once()

    assert store.count_outbox(OUTBOX_PENDING) == 10
    assert store.count_outbox(OUTBOX_PUBLISHED) == 0
    assert projector.run_summary(run_id) is None
    assert projector.offset() == 0

    projector._apply = original  # type: ignore[method-assign]
    assert projector.drain() == 10
    assert projector.run_summary(run_id) is not None
