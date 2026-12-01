from __future__ import annotations

import pytest

from punty.domain import TaskState
from punty.errors import Conflict, NotFound


async def test_delete_task_keeps_a_canonical_tombstone_and_run_ownership(
    state,
) -> None:
    from punty.api.routers.core import delete_task

    workspace = state.store.create_workspace("task-delete", "/tmp/task-delete")
    run = state.store.create_run(
        workspace.id, "Task deletion", "root-architect", "logical/general", 1.0
    )
    task = state.store.create_task(run.id, "Remove me", "Not handed off", 1)

    response = await delete_task(task.id, app=state)

    assert response == task
    assert state.store.list_tasks(run.id) == []
    events = state.journal.list(run.id)
    removed = [event for event in events if event.event_kind == "task.removed"]
    assert len(removed) == 1
    assert removed[0].workspace_id == workspace.id
    assert removed[0].run_id == run.id
    assert removed[0].task_id == task.id
    assert removed[0].aggregate.model_dump() == {"type": "task", "id": task.id}
    assert removed[0].payload["state"] == "queued"
    assert removed[0].payload["removed"] is True
    assert state.journal.verify_chain(run.id) == (True, None)

    tombstone_outbox = [
        record for record in state.store.list_outbox() if record.event_kind == "task.removed"
    ]
    assert len(tombstone_outbox) == 1
    assert tombstone_outbox[0].event_id == removed[0].event_id


async def test_delete_task_conflicts_for_active_work_then_allows_terminal_task(
    state,
) -> None:
    from punty.api.routers.core import delete_task

    workspace = state.store.create_workspace("task-delete-conflict", "/tmp/task-delete-conflict")
    run = state.store.create_run(
        workspace.id,
        "Task deletion conflicts",
        "root-architect",
        "logical/general",
        1.0,
    )
    task = state.store.create_task(run.id, "Active work", "", 1, state=TaskState.RUNNING)

    with pytest.raises(Conflict) as refused:
        await delete_task(task.id, app=state)

    assert refused.value.status_code == 409
    assert "cancel or finish active work" in refused.value.detail
    assert state.store.list_tasks(run.id) == [task]
    assert not any(event.event_kind == "task.removed" for event in state.journal.list(run.id))

    await state.control.update_task(task.id, {"state": "cancelled"})
    assert (await delete_task(task.id, app=state)).id == task.id
    assert [event.event_kind for event in state.journal.list(run.id)] == [
        "task.cancelled",
        "task.removed",
    ]
    with pytest.raises(NotFound) as missing:
        await delete_task(task.id, app=state)
    assert missing.value.status_code == 404


async def test_delete_rolls_back_if_the_tombstone_cannot_be_appended(
    state,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("rollback", "/tmp/rollback")
    run = state.store.create_run(
        workspace.id,
        "rollback",
        "root-architect",
        "logical/general",
        1.0,
    )
    task = state.store.create_task(run.id, "must survive", "", 1)

    def reject_tombstone(_request):
        raise ValueError("tombstone rejected")

    monkeypatch.setattr(state.journal, "append_sync", reject_tombstone)

    with pytest.raises(ValueError, match="tombstone rejected"):
        await state.control.delete_task(task.id)

    assert state.store.get_task(task.id).id == task.id
    assert state.store.list_events(run.id) == []
    assert state.store.count_outbox() == 0


async def test_task_lifecycle_update_rolls_back_if_its_event_cannot_be_appended(
    state,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = state.store.create_workspace("update-rollback", "/tmp/update-rollback")
    run = state.store.create_run(
        workspace.id,
        "update rollback",
        "root-architect",
        "logical/general",
        1.0,
    )
    task = state.store.create_task(run.id, "still running", "", 1, state=TaskState.RUNNING)

    def reject_lifecycle(_request):
        raise ValueError("lifecycle rejected")

    monkeypatch.setattr(state.journal, "append_sync", reject_lifecycle)

    with pytest.raises(ValueError, match="lifecycle rejected"):
        await state.control.update_task(task.id, {"state": "completed"})

    unchanged = state.store.get_task(task.id)
    assert unchanged.state is TaskState.RUNNING
    assert unchanged.version == task.version
    assert state.store.list_events(run.id) == []
    assert state.store.count_outbox() == 0
