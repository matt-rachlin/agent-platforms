"""Transactional outbox atomicity.

The contract under test: a state mutation, its canonical event, and the outbox
row that will publish that event either all commit or none of them do. Failures
are injected at each seam — after the mutation and before the event, and after
the outbox row and before the commit — and in both cases nothing lands.
"""

from __future__ import annotations

import pytest

from punty.domain import RunState, TaskState
from punty.store.base import OUTBOX_PENDING, OUTBOX_PUBLISHED, SqlStore
from tests.store_helpers import append, journal_for, seed_run


class InjectedFailure(RuntimeError):
    """Stand-in for a crash between two writes inside one unit of work."""


def _counts(store: SqlStore, run_id: str) -> tuple[str, int, int]:
    return (
        store.get_run(run_id).state.value,
        len(store.list_events(run_id, limit=1000)),
        store.count_outbox(),
    )


def test_mutation_event_and_outbox_row_commit_together(any_store: SqlStore) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)

    with store.unit_of_work():
        store.update_run_state(run_id, RunState.RUNNING, expected_version=1)
        append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)

    assert _counts(store, run_id) == ("running", 1, 1)
    outbox = store.list_outbox()
    assert outbox[0].event_id == store.list_events(run_id)[0].event_id
    assert outbox[0].state == OUTBOX_PENDING
    assert outbox[0].topic == "harness.events.run.started"


def test_failure_between_the_mutation_and_the_event_lands_neither(any_store: SqlStore) -> None:
    store = any_store
    _, run_id = seed_run(store)

    with pytest.raises(InjectedFailure), store.unit_of_work():
        store.update_run_state(run_id, RunState.RUNNING, expected_version=1)
        # Crash here: the row is dirty in the transaction, the event is not written yet.
        raise InjectedFailure("process died before the event was appended")

    assert _counts(store, run_id) == ("created", 0, 0)
    assert store.get_run(run_id).version == 1


def test_failure_after_the_outbox_row_but_before_commit_lands_neither(any_store: SqlStore) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)

    with pytest.raises(InjectedFailure), store.unit_of_work() as unit:
        store.update_run_state(run_id, RunState.RUNNING, expected_version=1)
        append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)
        # Both the event row and its outbox row are visible inside the transaction...
        visible = store.execute(
            unit.connection, "SELECT COUNT(*) AS total FROM event_outbox"
        ).fetchone()
        assert int(visible["total"]) == 1
        raise InjectedFailure("process died before commit")

    # ...and neither is visible after the rollback.
    assert _counts(store, run_id) == ("created", 0, 0)


def test_a_failing_event_append_rolls_the_mutation_back(any_store: SqlStore) -> None:
    """A rejected event kind must not leave a committed state change behind."""
    store = any_store
    _, run_id = seed_run(store)
    journal = journal_for(store)

    with (
        pytest.raises(ValueError, match="unknown closed-vocabulary event kind"),
        store.unit_of_work(),
    ):
        store.update_run_state(run_id, RunState.RUNNING, expected_version=1)
        journal.append_sync(_bad_event(run_id, store.get_run(run_id).workspace_id))

    assert _counts(store, run_id) == ("created", 0, 0)


def test_outbox_has_exactly_one_row_per_event(any_store: SqlStore) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)

    kinds = ["run.created", "run.started", "task.created", "task.completed", "run.completed"]
    with store.unit_of_work():
        store.update_run_state(run_id, RunState.RUNNING)
        task = store.create_task(run_id, "atomic task", "", 1)
        store.update_task_state(task.id, TaskState.COMPLETED)
        for kind in kinds:
            append(journal, kind=kind, workspace_id=workspace_id, run_id=run_id, task_id=task.id)

    events = store.list_events(run_id, limit=1000)
    outbox = store.list_outbox()
    assert len(events) == len(kinds)
    assert [record.event_id for record in outbox] == [event.event_id for event in events]
    assert [record.global_sequence for record in outbox] == [
        event.global_sequence for event in events
    ]


def test_publishing_marks_rows_and_is_not_repeated(any_store: SqlStore) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    for kind in ("run.created", "run.started"):
        append(journal, kind=kind, workspace_id=workspace_id, run_id=run_id)

    claimed = store.claim_outbox_batch()
    assert len(claimed) == 2
    assert store.mark_outbox_published([record.id for record in claimed]) == 2
    assert store.count_outbox(OUTBOX_PENDING) == 0
    assert store.count_outbox(OUTBOX_PUBLISHED) == 2
    # Re-marking an already published row is a no-op, not a double publish.
    assert store.mark_outbox_published([record.id for record in claimed]) == 0
    assert store.claim_outbox_batch() == []


def _bad_event(run_id: str, workspace_id: str):
    from punty.events.models import Actor, AggregateRef, EventAppend

    return EventAppend(
        event_kind="run.definitely_not_a_real_kind",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate=AggregateRef(type="run", id=run_id),
        actor=Actor(type="system", id="test"),
    )
