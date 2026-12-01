"""Worker: exact event sequence, replayability, tool dispatch, hash stability.

The sequence + hash tests run fully offline (StubLLM + ListSink, no Postgres).
The replay/projection test uses the real store and skips when no `loom` db is
reachable (see conftest). A live-litellm turn is skip-if-unavailable.
"""

from __future__ import annotations

import httpx
import pytest

from loom.events import Event, EventType, content_hash
from loom.store import EventStore, RunStatus
from loom.worker import (
    AgentSpec,
    ListSink,
    LiteLLMClient,
    LLMResult,
    StubLLM,
    ToolCall,
    default_stub_script,
    dispatch_tool,
    litellm_key,
    run_worker,
)

SHELL_SPEC = AgentSpec(
    name="t-shell",
    system_prompt="test",
    tools=("shell_exec",),
    model_id="stub",
)
NO_TOOL_SPEC = AgentSpec(name="t-plain", system_prompt="test", tools=(), model_id="stub")


def _tool_then_final() -> StubLLM:
    return StubLLM(
        [
            LLMResult(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="shell_exec", arguments={"command": "echo hi"}),
                ),
            ),
            LLMResult(content="all done"),
        ]
    )


def test_tool_run_emits_exact_sequence() -> None:
    sink = ListSink()
    run_worker(
        SHELL_SPEC, "go", sink, llm=_tool_then_final(), run_id="r-seq", unattended_confirm="allow"
    )
    types = [e.type for e in sink.events]
    assert types == [
        EventType.RUN_STARTED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.ACTION_PROPOSED,
        EventType.TOOL_REQUESTED,
        EventType.TOOL_RESPONDED,
        EventType.ACTION_EXECUTED,
        EventType.OBSERVATION_RECEIVED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.MESSAGE_EMITTED,
        EventType.RUN_FINISHED,
    ]


def test_triad_is_present_and_ordered() -> None:
    sink = ListSink()
    run_worker(
        SHELL_SPEC, "go", sink, llm=_tool_then_final(), run_id="r-triad", unattended_confirm="allow"
    )
    types = [e.type for e in sink.events]
    triad = [
        types.index(EventType.ACTION_PROPOSED),
        types.index(EventType.ACTION_EXECUTED),
        types.index(EventType.OBSERVATION_RECEIVED),
    ]
    assert triad == sorted(triad)


def test_no_tool_run_sequence() -> None:
    sink = ListSink()
    run_worker(NO_TOOL_SPEC, "hi", sink, llm=StubLLM([LLMResult(content="hello back")]))
    assert [e.type for e in sink.events] == [
        EventType.RUN_STARTED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.MESSAGE_EMITTED,
        EventType.RUN_FINISHED,
    ]


def test_seqs_are_gap_free() -> None:
    sink = ListSink()
    run_worker(SHELL_SPEC, "go", sink, llm=_tool_then_final(), unattended_confirm="allow")
    assert [e.seq for e in sink.events] == list(range(len(sink.events)))


def test_observation_carries_tool_output() -> None:
    sink = ListSink()
    run_worker(SHELL_SPEC, "go", sink, llm=_tool_then_final(), unattended_confirm="allow")
    tool_resp = next(e for e in sink.events if e.type is EventType.TOOL_RESPONDED)
    obs = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert tool_resp.payload["result"] == "hi"
    assert obs.payload["observation"] == "hi"


def test_lineage_links_are_set() -> None:
    sink = ListSink()
    run_worker(
        SHELL_SPEC, "go", sink, llm=_tool_then_final(), run_id="r-lin", unattended_confirm="allow"
    )
    by_type = {e.type: e for e in sink.events}
    # response points back to its request; observation back to executed action.
    assert by_type[EventType.LLM_RESPONDED].caused_by == by_type[EventType.LLM_REQUESTED].id
    assert by_type[EventType.TOOL_RESPONDED].caused_by == by_type[EventType.TOOL_REQUESTED].id
    assert (
        by_type[EventType.OBSERVATION_RECEIVED].caused_by == by_type[EventType.ACTION_EXECUTED].id
    )


def test_response_carries_request_hash() -> None:
    sink = ListSink()
    run_worker(SHELL_SPEC, "go", sink, llm=_tool_then_final(), unattended_confirm="allow")
    req = next(e for e in sink.events if e.type is EventType.LLM_REQUESTED)
    resp = next(e for e in sink.events if e.type is EventType.LLM_RESPONDED)
    treq = next(e for e in sink.events if e.type is EventType.TOOL_REQUESTED)
    tresp = next(e for e in sink.events if e.type is EventType.TOOL_RESPONDED)
    assert req.request_hash is not None
    assert resp.request_hash == req.request_hash
    assert tresp.request_hash == treq.request_hash


def test_content_hash_is_stable() -> None:
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    assert content_hash(payload) == content_hash(dict(payload))
    ev1 = Event.new("r", EventType.LLM_REQUESTED, "w", payload)
    ev2 = Event.new("r", EventType.LLM_REQUESTED, "w", payload)
    assert ev1.request_hash == ev2.request_hash == content_hash(payload)


def test_max_turns_errors_out() -> None:
    # A stub that always asks for a tool never terminates on its own.
    always_tool = StubLLM(
        [
            LLMResult(
                content="",
                tool_calls=(ToolCall(id="c", name="shell_exec", arguments={"command": "echo x"}),),
            )
        ]
    )
    sink = ListSink()
    state = run_worker(
        SHELL_SPEC, "go", sink, llm=always_tool, max_turns=2, unattended_confirm="allow"
    )
    assert state.status is RunStatus.ERRORED
    assert sink.events[-1].type is EventType.RUN_ERRORED


def test_dispatch_rejects_undeclared_tool() -> None:
    out = dispatch_tool("read_file", {"path": "/etc/hostname"}, allowed=("shell_exec",))
    assert "not permitted" in out


def test_dispatch_unknown_tool() -> None:
    out = dispatch_tool("nope", {}, allowed=("nope",))
    assert "unknown tool" in out


def test_shell_exec_deterministic() -> None:
    out = dispatch_tool("shell_exec", {"command": "echo hello from loom"}, allowed=("shell_exec",))
    assert out == "hello from loom"


def test_default_stub_script_shapes() -> None:
    script = default_stub_script(SHELL_SPEC)
    assert script[0].tool_calls
    assert script[0].tool_calls[0].name == "shell_exec"
    assert not script[1].tool_calls
    plain = default_stub_script(NO_TOOL_SPEC)
    assert len(plain) == 1
    assert not plain[0].tool_calls


def test_emit_via_store_false_does_not_touch_sink() -> None:
    sink = ListSink()
    state = run_worker(
        NO_TOOL_SPEC, "hi", sink, emit_via_store=False, llm=StubLLM([LLMResult("x")])
    )
    assert sink.events == []  # dry run: nothing persisted
    assert state.status is RunStatus.FINISHED


# --- store round-trip (needs Postgres; skips otherwise) --------------------- #


def test_run_is_replayable_and_projects_finished(store: EventStore, run_id: str) -> None:
    state = run_worker(
        SHELL_SPEC, "go", store, llm=_tool_then_final(), run_id=run_id, unattended_confirm="allow"
    )
    assert state.status is RunStatus.FINISHED
    replayed = store.replay(run_id)
    assert [e.type for e in replayed] == [e.type for e in _expected_types()]
    reprojected = store.project(run_id)
    assert reprojected.status is RunStatus.FINISHED
    assert reprojected.last_observation == "hi"
    assert reprojected.result == "all done"


def _expected_types() -> list[Event]:
    # helper: build a dummy list whose types match the tool-run sequence.
    order = [
        EventType.RUN_STARTED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.ACTION_PROPOSED,
        EventType.TOOL_REQUESTED,
        EventType.TOOL_RESPONDED,
        EventType.ACTION_EXECUTED,
        EventType.OBSERVATION_RECEIVED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.MESSAGE_EMITTED,
        EventType.RUN_FINISHED,
    ]
    return [Event.new("x", t, "w") for t in order]


# --- live litellm (skip-if-unavailable) ------------------------------------- #


def _litellm_up() -> bool:
    key = litellm_key()
    try:
        r = httpx.get(
            "http://127.0.0.1:4000/v1/models",
            headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=3.0,
        )
        return r.status_code == 200
    except Exception:
        return False


@pytest.mark.skipif(not _litellm_up(), reason="litellm proxy not reachable at :4000")
def test_live_litellm_one_turn() -> None:
    spec = AgentSpec(
        name="t-live",
        system_prompt="Answer in one short sentence. Do not call any tools.",
        tools=(),
        model_id="qwen3-4b",
    )
    sink = ListSink()
    state = run_worker(spec, "Say the word ready.", sink, llm=LiteLLMClient(), max_turns=3)
    assert state.status in {RunStatus.FINISHED, RunStatus.ERRORED}
    assert any(e.type is EventType.LLM_RESPONDED for e in sink.events)
