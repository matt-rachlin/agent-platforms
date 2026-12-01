"""Loom event model — the immutable fact records that are the platform's
single source of truth (context-package §2).

An agent run is an append-only log of :class:`Event` facts. Everything else
(live UI state, checkpoints, the replay cache) is a deterministic projection of
this log. Events are immutable ("this happened"); commands (requests) live in a
separate channel and never enter the log directly.

The envelope is fixed (``id``, ``run_id``, ``seq``, ``type``, ``source``,
``caused_by``, ``request_hash``, ``timestamp``, ``payload``). ``seq`` is
gap-free per run and is assigned by the store at append time — see
:mod:`loom.store`. LLM/tool request events are *content-addressed*: their
``request_hash`` is the SHA-256 of the canonical payload, so a replay can serve
a cached response instead of re-spending tokens.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from ulid import ULID


class EventType(StrEnum):
    """The ~8 core fact types the backbone ships with (context-package §2)."""

    RUN_STARTED = "RunStarted"
    RUN_FINISHED = "RunFinished"
    RUN_PAUSED = "RunPaused"
    RUN_RESUMED = "RunResumed"
    RUN_ERRORED = "RunErrored"
    MESSAGE_EMITTED = "MessageEmitted"
    ACTION_PROPOSED = "ActionProposed"
    ACTION_EXECUTED = "ActionExecuted"
    OBSERVATION_RECEIVED = "ObservationReceived"
    LLM_REQUESTED = "LLMRequested"
    LLM_RESPONDED = "LLMResponded"
    TOOL_REQUESTED = "ToolRequested"
    TOOL_RESPONDED = "ToolResponded"
    CONFIRMATION_REQUESTED = "ConfirmationRequested"
    CONFIRMATION_RESOLVED = "ConfirmationResolved"
    # --- observability/control build-out vocabulary (2026-07-11) ---
    COMPACTED = "Compacted"  # Slice 6: history compaction (summary + recent window)
    RUN_FORKED = "RunForked"  # Slice 6: a run forked from a parent event prefix
    ACTION_EDITED = "ActionEdited"  # steering: operator changed the next proposed action
    MODEL_CHANGED = "ModelChanged"  # steering: operator swapped the worker's model mid-run
    SUBTREE_KILLED = "SubtreeKilled"  # steering: kill-subtree cancelled a worker group
    COMMAND_REJECTED = "CommandRejected"  # policy denied a steering command (audit fact)


#: Event types whose ``request_hash`` is derived from the request payload.
#: A replay of an identical request can be served from the content-addressed
#: cache without re-spending tokens (context-package §2).
REQUEST_TYPES: frozenset[EventType] = frozenset({EventType.LLM_REQUESTED, EventType.TOOL_REQUESTED})

#: Response types that carry back the ``request_hash`` of the request they
#: answer, closing the content-addressed request→response link.
RESPONSE_TYPES: frozenset[EventType] = frozenset(
    {EventType.LLM_RESPONDED, EventType.TOOL_RESPONDED}
)


# --- source helpers (source ∈ orchestrator|worker:<id>|human|controller) ---

SOURCE_ORCHESTRATOR = "orchestrator"
SOURCE_HUMAN = "human"
SOURCE_CONTROLLER = "controller"


def worker_source(worker_id: str) -> str:
    """Canonical ``worker:<id>`` source string for a worker agent."""
    return f"worker:{worker_id}"


def content_hash(payload: dict[str, Any]) -> str:
    """SHA-256 of the canonical JSON form of ``payload`` (sorted keys).

    Deterministic across processes — the content address used to dedupe/replay
    LLM and tool requests.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Event(BaseModel):
    """An immutable fact appended to a run's log.

    Frozen: once constructed it never changes. The store reassigns ``seq`` at
    append time (a draft built by :meth:`new` carries a placeholder ``seq`` of
    ``0`` that the store overwrites with the gap-free next value).
    """

    model_config = ConfigDict(frozen=True)

    id: str
    run_id: str
    seq: int
    type: EventType
    source: str
    caused_by: str | None = None
    request_hash: str | None = None
    timestamp: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def new(
        cls,
        run_id: str,
        type: EventType,
        source: str,
        payload: dict[str, Any] | None = None,
        *,
        caused_by: str | None = None,
        request_hash: str | None = None,
    ) -> Event:
        """Build a draft event (``seq=0``, fresh ULID id, UTC timestamp).

        For :data:`REQUEST_TYPES` the ``request_hash`` is auto-derived from the
        payload when not supplied. The store assigns the real ``seq`` on append.
        """
        body = dict(payload or {})
        rhash = request_hash
        if rhash is None and type in REQUEST_TYPES:
            rhash = content_hash(body)
        return cls(
            id=str(ULID()),
            run_id=run_id,
            seq=0,
            type=type,
            source=source,
            caused_by=caused_by,
            request_hash=rhash,
            timestamp=datetime.now(UTC),
            payload=body,
        )

    def with_seq(self, seq: int) -> Event:
        """Return a copy with ``seq`` set (used by the store on append)."""
        return self.model_copy(update={"seq": seq})


# --- Typed payloads: a discriminated union over the core event types ---
#
# The envelope keeps ``payload: dict`` (jsonb-friendly, forward-compatible),
# but these models give callers a Literal-typed, validated view. Parse an
# event's payload with :func:`typed_payload`.


class _Payload(BaseModel):
    # ``extra="ignore"`` (not ``forbid``): the typed payloads are a *read-time*
    # projection of an append-only log that must stay replayable across its own
    # schema evolution. A field retired in a later version (e.g. the old
    # ``ConfirmationResolved.by`` → ``note`` rename) still sits in historical
    # rows; ``forbid`` made ``typed_payload`` — and thus ``project``/``list_runs``
    # — crash on that history. The store never validates payloads on append, so
    # ``forbid`` bought no write-time safety anyway; required-field and type
    # checks (the guards tests actually rely on) are unaffected by this. The raw
    # ``event.payload`` dict is untouched — only the validated view drops unknowns.
    model_config = ConfigDict(frozen=True, extra="ignore")


class RunStarted(_Payload):
    kind: Literal[EventType.RUN_STARTED] = EventType.RUN_STARTED
    agent: str
    goal: str = ""
    #: Pipeline-run provenance (additive; replay-safe defaults). ``pipeline`` /
    #: ``version`` / ``job_input`` / ``stub`` are recorded by ``run_pipeline`` so
    #: a crashed job is resumable from its log alone (gap #10); ``resumed_from``
    #: links a resume run back to the run it re-derives.
    pipeline: str | None = None
    version: str | None = None
    job_input: dict[str, Any] | None = None
    stub: bool | None = None
    resumed_from: str | None = None


class RunFinished(_Payload):
    kind: Literal[EventType.RUN_FINISHED] = EventType.RUN_FINISHED
    result: str = ""


class RunPaused(_Payload):
    kind: Literal[EventType.RUN_PAUSED] = EventType.RUN_PAUSED
    reason: str = ""


class RunResumed(_Payload):
    kind: Literal[EventType.RUN_RESUMED] = EventType.RUN_RESUMED


class RunErrored(_Payload):
    kind: Literal[EventType.RUN_ERRORED] = EventType.RUN_ERRORED
    error: str


class MessageEmitted(_Payload):
    kind: Literal[EventType.MESSAGE_EMITTED] = EventType.MESSAGE_EMITTED
    role: str
    text: str


class ActionProposed(_Payload):
    kind: Literal[EventType.ACTION_PROPOSED] = EventType.ACTION_PROPOSED
    action: str
    args: dict[str, Any] = Field(default_factory=dict)


class ActionExecuted(_Payload):
    kind: Literal[EventType.ACTION_EXECUTED] = EventType.ACTION_EXECUTED
    action: str
    args: dict[str, Any] = Field(default_factory=dict)


class ObservationReceived(_Payload):
    kind: Literal[EventType.OBSERVATION_RECEIVED] = EventType.OBSERVATION_RECEIVED
    observation: str


class LLMRequested(_Payload):
    kind: Literal[EventType.LLM_REQUESTED] = EventType.LLM_REQUESTED
    model: str
    messages: list[dict[str, Any]] = Field(default_factory=list)


class LLMResponded(_Payload):
    kind: Literal[EventType.LLM_RESPONDED] = EventType.LLM_RESPONDED
    model: str
    text: str
    #: Serialized tool calls of the answered turn (``[{id, name, arguments}, …]``).
    #: Additive — old events predate this key; a missing value replays as ``[]``,
    #: so the content-addressed cache can reconstruct the full turn (content +
    #: tool calls), never silently dropping a tool-call turn on a cache hit.
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    #: ``True`` when this response was *served from the cache* rather than the
    #: model — the event log stays the complete source of truth about what ran.
    cached: bool = False
    #: ``run_id`` of the original response this one was served from (``None`` for
    #: a freshly-computed, non-cache-served turn).
    cache_source_run: str | None = None


class ToolRequested(_Payload):
    kind: Literal[EventType.TOOL_REQUESTED] = EventType.TOOL_REQUESTED
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ToolResponded(_Payload):
    kind: Literal[EventType.TOOL_RESPONDED] = EventType.TOOL_RESPONDED
    tool: str
    result: str


class ConfirmationRequested(_Payload):
    kind: Literal[EventType.CONFIRMATION_REQUESTED] = EventType.CONFIRMATION_REQUESTED
    prompt: str


class ConfirmationResolved(_Payload):
    kind: Literal[EventType.CONFIRMATION_RESOLVED] = EventType.CONFIRMATION_RESOLVED
    approved: bool
    note: str = ""


class _OpenPayload(_Payload):
    """Base for the 2026-07-11 build-out event payloads. ``extra="allow"`` so a
    feature package can attach its own fields without editing this shared file
    (keeps the parallel build fully decoupled on the event vocabulary)."""

    model_config = ConfigDict(frozen=True, extra="allow")


class Compacted(_OpenPayload):
    kind: Literal[EventType.COMPACTED] = EventType.COMPACTED
    summary_hash: str = ""
    replaced_from_seq: int = 0
    replaced_to_seq: int = 0
    tokens_before: int = 0
    tokens_after: int = 0


class RunForked(_OpenPayload):
    kind: Literal[EventType.RUN_FORKED] = EventType.RUN_FORKED
    parent_run_id: str = ""
    forked_at_seq: int = 0


class ActionEdited(_OpenPayload):
    kind: Literal[EventType.ACTION_EDITED] = EventType.ACTION_EDITED
    name: str = ""
    args: dict[str, Any] = Field(default_factory=dict)
    source: str = ""


class ModelChanged(_OpenPayload):
    kind: Literal[EventType.MODEL_CHANGED] = EventType.MODEL_CHANGED
    old_model: str = ""
    new_model: str = ""
    source: str = ""


class SubtreeKilled(_OpenPayload):
    kind: Literal[EventType.SUBTREE_KILLED] = EventType.SUBTREE_KILLED
    root_worker: str = ""
    source: str = ""


class CommandRejected(_OpenPayload):
    kind: Literal[EventType.COMMAND_REJECTED] = EventType.COMMAND_REJECTED
    command_kind: str = ""
    source: str = ""
    reason: str = ""


AnyPayload = Annotated[
    RunStarted
    | RunFinished
    | RunPaused
    | RunResumed
    | RunErrored
    | MessageEmitted
    | ActionProposed
    | ActionExecuted
    | ObservationReceived
    | LLMRequested
    | LLMResponded
    | ToolRequested
    | ToolResponded
    | ConfirmationRequested
    | ConfirmationResolved
    | Compacted
    | RunForked
    | ActionEdited
    | ModelChanged
    | SubtreeKilled
    | CommandRejected,
    Field(discriminator="kind"),
]

_PAYLOAD_ADAPTER: TypeAdapter[Any] = TypeAdapter(AnyPayload)


def typed_payload(event: Event) -> Any:
    """Validate & parse ``event.payload`` into its typed model.

    The event ``type`` supplies the discriminator, so a payload dict missing
    ``kind`` (the normal on-disk shape) still parses correctly.
    """
    data = dict(event.payload)
    data.setdefault("kind", event.type.value)
    return _PAYLOAD_ADAPTER.validate_python(data)
