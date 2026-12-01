"""Canonical hash-chain arithmetic for the event journal.

The chain semantics are storage independent: the SQLite adapter and the
PostgreSQL adapter both build the exact same canonical body and derive the
exact same digest from it. Keeping the arithmetic here is what makes
``verify_chain`` behave identically over either backend, and what lets a
journal written under SQLite be verified after a restore into PostgreSQL.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope


def canonical_bytes(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def build_body(
    request: EventAppend,
    *,
    event_id: str,
    sequence: int,
    occurred_at: str,
    correlation_id: str,
    previous_hash: str | None,
) -> dict[str, Any]:
    """Build the canonical, hashable body of one event.

    Field order is irrelevant (the canonical encoder sorts keys), but the field
    *set* is part of the contract: it is exactly ``EventEnvelope`` minus
    ``global_sequence`` and ``event_hash``.
    """
    return {
        "event_id": event_id,
        "event_kind": request.event_kind,
        "event_version": request.event_version,
        "sequence": sequence,
        "occurred_at": occurred_at,
        "workspace_id": request.workspace_id,
        "run_id": request.run_id,
        "turn_id": request.turn_id,
        "task_id": request.task_id,
        "agent_instance_id": request.agent_instance_id,
        "aggregate": request.aggregate.model_dump(mode="json"),
        "actor": request.actor.model_dump(mode="json"),
        "correlation_id": correlation_id,
        "causation_id": request.causation_id,
        "payload": request.payload,
        "metadata": request.metadata,
        "previous_hash": previous_hash,
    }


def compute_hash(previous_hash: str | None, body: dict[str, Any]) -> str:
    return hashlib.sha256((previous_hash or "").encode("ascii") + canonical_bytes(body)).hexdigest()


def envelope_from_row(row: Any) -> EventEnvelope:
    """Rehydrate an envelope from a row-mapping of the ``events`` table.

    Both adapters expose rows that support ``row["column"]``; JSON columns may
    arrive already decoded (PostgreSQL ``jsonb``) or as text (SQLite).
    """
    return EventEnvelope(
        event_id=row["event_id"],
        event_kind=row["event_kind"],
        event_version=int(row["event_version"]),
        sequence=int(row["sequence"]),
        global_sequence=int(row["global_sequence"]),
        occurred_at=row["occurred_at"],
        workspace_id=row["workspace_id"],
        run_id=row["run_id"],
        turn_id=row["turn_id"],
        task_id=row["task_id"],
        agent_instance_id=row["agent_instance_id"],
        aggregate=AggregateRef(type=row["aggregate_type"], id=row["aggregate_id"]),
        actor=Actor(type=row["actor_type"], id=row["actor_id"]),
        correlation_id=row["correlation_id"],
        causation_id=row["causation_id"],
        payload=_json_column(row["payload_json"]),
        metadata=_json_column(row["metadata_json"]),
        previous_hash=row["previous_hash"],
        event_hash=row["event_hash"],
    )


def _json_column(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        loaded = json.loads(value)
        return dict(loaded) if isinstance(loaded, dict) else {}
    return dict(value)


def verify_chain(events: Iterable[EventEnvelope]) -> tuple[bool, str | None]:
    """Re-derive every digest in order; return ``(False, event_id)`` on the first break."""
    previous: str | None = None
    for event in events:
        body = event.model_dump(mode="json")
        event_hash = body.pop("event_hash")
        body.pop("global_sequence")
        expected = compute_hash(previous, body)
        if event.previous_hash != previous or event_hash != expected:
            return False, event.event_id
        previous = event_hash
    return True, None
