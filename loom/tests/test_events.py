"""Event model: immutability, content-addressing, typed payloads."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.events import (
    ActionProposed,
    Event,
    EventType,
    LLMRequested,
    ToolRequested,
    content_hash,
    typed_payload,
    worker_source,
)


def test_event_is_frozen() -> None:
    ev = Event.new("r1", EventType.RUN_STARTED, "orchestrator", {"agent": "a", "goal": "g"})
    with pytest.raises(ValidationError):
        ev.seq = 5  # type: ignore[misc]


def test_new_generates_ulid_and_timestamp() -> None:
    ev = Event.new("r1", EventType.MESSAGE_EMITTED, "human", {"role": "user", "text": "hi"})
    assert len(ev.id) == 26  # canonical ULID string
    assert ev.timestamp.tzinfo is not None
    assert ev.seq == 0  # draft placeholder; the store assigns the real seq


def test_with_seq_returns_new_frozen_copy() -> None:
    ev = Event.new("r1", EventType.RUN_RESUMED, "orchestrator")
    stamped = ev.with_seq(7)
    assert stamped.seq == 7
    assert ev.seq == 0  # original untouched
    assert stamped.id == ev.id


def test_worker_source() -> None:
    assert worker_source("w1") == "worker:w1"


def test_llm_request_is_content_addressed() -> None:
    payload = {"model": "kimi", "messages": [{"role": "user", "content": "hi"}]}
    a = Event.new("r1", EventType.LLM_REQUESTED, "orchestrator", payload)
    b = Event.new("r2", EventType.LLM_REQUESTED, "worker:w1", dict(payload))
    assert a.request_hash is not None
    assert a.request_hash == b.request_hash == content_hash(payload)
    assert a.request_hash == content_hash({"messages": payload["messages"], "model": "kimi"})


def test_content_hash_is_order_independent() -> None:
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})


def test_tool_request_hash_differs_by_args() -> None:
    a = Event.new("r1", EventType.TOOL_REQUESTED, "worker:w1", {"tool": "ls", "args": {"p": "/a"}})
    b = Event.new("r1", EventType.TOOL_REQUESTED, "worker:w1", {"tool": "ls", "args": {"p": "/b"}})
    assert a.request_hash != b.request_hash


def test_non_request_events_have_no_hash() -> None:
    ev = Event.new("r1", EventType.RUN_FINISHED, "orchestrator", {"result": "ok"})
    assert ev.request_hash is None


def test_response_carries_request_hash_link() -> None:
    req = Event.new("r1", EventType.LLM_REQUESTED, "orchestrator", {"model": "kimi"})
    resp = Event.new(
        "r1",
        EventType.LLM_RESPONDED,
        "orchestrator",
        {"model": "kimi", "text": "hello"},
        request_hash=req.request_hash,
    )
    assert resp.request_hash == req.request_hash


def test_typed_payload_parses_by_type() -> None:
    ev = Event.new(
        "r1", EventType.ACTION_PROPOSED, "worker:w1", {"action": "echo", "args": {"t": "x"}}
    )
    p = typed_payload(ev)
    assert isinstance(p, ActionProposed)
    assert p.action == "echo"
    assert p.args == {"t": "x"}


def test_typed_payload_discriminates() -> None:
    llm = typed_payload(Event.new("r1", EventType.LLM_REQUESTED, "o", {"model": "m"}))
    tool = typed_payload(Event.new("r1", EventType.TOOL_REQUESTED, "o", {"tool": "t"}))
    assert isinstance(llm, LLMRequested)
    assert isinstance(tool, ToolRequested)


def test_typed_payload_rejects_bad_payload() -> None:
    # RUN_ERRORED requires `error`.
    ev = Event.new("r1", EventType.RUN_ERRORED, "orchestrator", {})
    with pytest.raises(ValidationError):
        typed_payload(ev)


def test_event_json_round_trip() -> None:
    ev = Event.new(
        "r1", EventType.MESSAGE_EMITTED, "human", {"role": "user", "text": "hi"}
    ).with_seq(3)
    again = Event.model_validate_json(ev.model_dump_json())
    assert again == ev
