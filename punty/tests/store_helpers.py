"""Shared helpers for the durable-authority test suites."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from punty.events.hub import EventHub
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.events.vocabulary import EventVocabulary
from punty.store.base import SqlStore

VOCABULARY_PATH = Path.cwd() / "schemas" / "event-vocabulary.json"


def journal_for(store: SqlStore) -> EventJournal:
    return EventJournal(store, EventVocabulary(VOCABULARY_PATH), EventHub())


def append(
    journal: EventJournal,
    *,
    kind: str,
    workspace_id: str,
    run_id: str | None = None,
    payload: dict[str, Any] | None = None,
    task_id: str | None = None,
    aggregate_type: str = "run",
    aggregate_id: str | None = None,
    actor_type: str = "system",
    actor_id: str = "test",
) -> Any:
    return journal.append_sync(
        EventAppend(
            event_kind=kind,
            workspace_id=workspace_id,
            run_id=run_id,
            task_id=task_id,
            aggregate=AggregateRef(type=aggregate_type, id=aggregate_id or run_id or workspace_id),
            actor=Actor(type=actor_type, id=actor_id),
            payload=payload or {},
            correlation_id="corr_test",
        )
    )


def seed_run(store: SqlStore, title: str = "durability run") -> tuple[str, str]:
    workspace = store.create_workspace("durability", "/tmp/durability")
    run = store.create_run(workspace.id, title, "root-architect", "logical/general", 5.0)
    return workspace.id, run.id
