"""Canonical events for operator-driven workspace file mutations.

Every workspace file create/update/delete/upload is a state mutation, so it emits the
declared ``file.changed`` kind through the ordinary journal append path (the same
hash-chained, outbox-backed transaction every other canonical event uses). The event is
workspace-scoped: file mutations from the operator file surface have no owning run, and
the store already supports run-less workspace events.
"""

from __future__ import annotations

from typing import Any, Literal

from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.ids import new_id

FileOperation = Literal["created", "updated", "deleted"]

FILE_CHANGED = "file.changed"


async def emit_file_changed(
    journal: EventJournal,
    *,
    workspace_id: str,
    path: str,
    operation: FileOperation,
    source: str,
    size_bytes: int | None = None,
    sha256: str | None = None,
    run_id: str | None = None,
    actor: Actor | None = None,
    correlation_id: str | None = None,
) -> None:
    """Append one correlated ``file.changed`` event for a workspace file mutation."""

    payload: dict[str, Any] = {
        "path": path,
        "operation": operation,
        "source": source,
    }
    if size_bytes is not None:
        payload["size_bytes"] = size_bytes
    if sha256 is not None:
        payload["sha256"] = sha256
    await journal.append(
        EventAppend(
            event_kind=FILE_CHANGED,
            workspace_id=workspace_id,
            run_id=run_id,
            # The file path is the aggregate: it is what a reader wants a history for.
            aggregate=AggregateRef(type="file", id=path),
            actor=actor or Actor(type="operator", id="user_local"),
            payload=payload,
            correlation_id=correlation_id or new_id("corr"),
        )
    )


__all__ = ["FILE_CHANGED", "FileOperation", "emit_file_changed"]
