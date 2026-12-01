from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator

from punty.domain import StrictModel
from punty.ids import validate_id


class Actor(StrictModel):
    type: Literal["operator", "agent", "system", "tool", "provider", "worker"]
    id: str


class AggregateRef(StrictModel):
    type: str
    id: str


class EventAppend(StrictModel):
    event_kind: str
    workspace_id: str
    aggregate: AggregateRef
    actor: Actor
    payload: dict[str, Any] = Field(default_factory=dict)
    run_id: str | None = None
    turn_id: str | None = None
    task_id: str | None = None
    agent_instance_id: str | None = None
    correlation_id: str | None = None
    causation_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    event_version: int = 1

    @field_validator("causation_id")
    @classmethod
    def _causation_is_an_event_id(cls, value: str | None) -> str | None:
        """``causation_id`` links to the causing event, never to a domain aggregate.

        A ``msg_``/``toolcall_``/``approval_`` value here is a dangling reference:
        traversal into the journal fails and the causal graph silently breaks. Producers
        holding only an aggregate id must put it in the payload and pass the ``evt_`` id
        of the event that recorded it — see :func:`punty.ids.event_causation_id`.
        """

        if value is None:
            return None
        try:
            return validate_id(value, "evt")
        except ValueError as error:
            raise ValueError(
                "causation_id must be the evt_ id of the causing canonical event, "
                f"received {value!r}"
            ) from error


class EventEnvelope(StrictModel):
    event_id: str
    event_kind: str
    event_version: int
    sequence: int
    global_sequence: int
    occurred_at: str
    workspace_id: str
    run_id: str | None
    turn_id: str | None
    task_id: str | None
    agent_instance_id: str | None
    aggregate: AggregateRef
    actor: Actor
    correlation_id: str
    causation_id: str | None
    payload: dict[str, Any]
    metadata: dict[str, Any]
    previous_hash: str | None
    event_hash: str
