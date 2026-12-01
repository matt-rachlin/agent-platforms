"""Slice 6 — compaction: token accounting, the pure compact_context fold, the
worker's turn-boundary hook (Compacted fact emitted, log untouched), and resume
coherence for a compacted run. Fully offline: ListSink + StubLLM + an injected
fake summarizer — no Postgres, no LLM.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loom.compaction import (
    SUMMARY_MARKER,
    CompactionConfig,
    cap_tool_output,
    compact_context,
    context_tokens,
    effective_history,
    estimate_tokens,
    message_tokens,
    summary_message,
)
from loom.events import Event, EventType
from loom.store import RunStatus
from loom.worker import (
    AgentSpec,
    ListSink,
    LLMResult,
    StubLLM,
    ToolCall,
    rebuild_messages,
    resume_run,
    run_worker,
)

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def fake_summarizer(messages: list[dict[str, Any]]) -> str:
    """Deterministic no-LLM summarizer recording what it was fed."""
    return f"FAKE-SUMMARY of {len(messages)} messages"


def _ev(sink: ListSink, run_id: str, etype: EventType, payload: dict[str, Any]) -> Event:
    return sink.append_event(Event.new(run_id, etype, "worker:w", payload))


def _conversation_log(run_id: str = "r-c", n_obs: int = 6, obs_chars: int = 400) -> ListSink:
    """RunStarted + alternating assistant text / observations — no terminal."""
    sink = ListSink()
    _ev(sink, run_id, EventType.RUN_STARTED, {"agent": "a", "goal": "do the long thing"})
    for i in range(n_obs):
        _ev(sink, run_id, EventType.LLM_RESPONDED, {"model": "m", "text": f"thought {i}"})
        _ev(
            sink,
            run_id,
            EventType.OBSERVATION_RECEIVED,
            {"observation": f"obs-{i} " + "x" * obs_chars},
        )
    return sink


# --------------------------------------------------------------------------- #
# token accounting
# --------------------------------------------------------------------------- #


def test_estimate_tokens_is_ceil_chars_over_4() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_message_tokens_counts_tool_call_framing() -> None:
    bare = {"role": "assistant", "content": "hi"}
    with_calls = {"role": "assistant", "content": "hi", "tool_calls": [{"id": "c1", "x": "y" * 40}]}
    assert message_tokens(with_calls) > message_tokens(bare)


def test_cap_tool_output_caps_and_marks() -> None:
    text = "a" * 1000
    capped = cap_tool_output(text, max_tokens=10)  # 40 chars kept
    assert capped.startswith("a" * 40)
    assert "[compaction: truncated" in capped
    assert len(capped) < len(text)
    assert cap_tool_output("short", max_tokens=10) == "short"


# --------------------------------------------------------------------------- #
# compact_context — the pure fold
# --------------------------------------------------------------------------- #


def test_no_compaction_under_ceiling() -> None:
    sink = _conversation_log(n_obs=2, obs_chars=40)
    view = compact_context(sink.events, model_window=100_000, summarize=fake_summarizer)
    assert view.compacted is False
    assert view.tokens_before == view.tokens_after
    assert all(SUMMARY_MARKER not in str(m.get("content", "")) for m in view.messages)
    # the projection is the plain effective history
    assert view.messages == [
        m for _, m in effective_history(sink.events, tool_output_tokens=16_000)
    ]


def test_compaction_fires_at_ceiling() -> None:
    sink = _conversation_log(n_obs=6, obs_chars=400)  # ~700+ tokens of conversation
    view = compact_context(
        sink.events, model_window=500, summarize=fake_summarizer, recent_tokens=150
    )
    assert view.compacted is True
    assert "FAKE-SUMMARY" in view.summary
    assert view.tokens_after < view.tokens_before
    assert view.tokens_before > int(500 * 0.9)


def test_summary_plus_recent_window_invariant() -> None:
    sink = _conversation_log(n_obs=6, obs_chars=400)
    recent = 150
    view = compact_context(
        sink.events, model_window=500, summarize=fake_summarizer, recent_tokens=recent
    )
    assert view.compacted
    # exactly one summary message, first, then the verbatim recent tail
    assert view.messages[0] == summary_message(view.summary)
    assert all(SUMMARY_MARKER not in str(m["content"]) for m in view.messages[1:])
    # the tail is the MOST RECENT history, verbatim
    items = effective_history(sink.events, tool_output_tokens=16_000)
    n_tail = len(view.messages) - 1
    assert view.messages[1:] == [m for _, m in items[-n_tail:]]
    # tail fits the recent-token window (first tail item is always kept)
    assert context_tokens(view.messages[2:]) <= recent
    # seq bookkeeping: replaced range covers exactly the summarized head
    assert view.replaced_from_seq == items[0][0]
    assert view.replaced_to_seq == items[len(items) - n_tail - 1][0]
    assert all(seq > view.replaced_to_seq for seq, _ in items[-n_tail:])


def test_single_tool_output_capped_in_view() -> None:
    sink = ListSink()
    _ev(sink, "r-cap", EventType.RUN_STARTED, {"agent": "a", "goal": "g"})
    _ev(sink, "r-cap", EventType.OBSERVATION_RECEIVED, {"observation": "y" * 4000})
    view = compact_context(
        sink.events, model_window=400, summarize=fake_summarizer, tool_output_tokens=50
    )
    obs_msgs = [m for m in view.messages if "[tool observation]" in str(m.get("content", ""))]
    assert obs_msgs, "capped observation should survive in the view"
    assert all("[compaction: truncated" in str(m["content"]) for m in obs_msgs)
    assert all(message_tokens(m) < 100 for m in obs_msgs)


def test_event_payload_shape() -> None:
    sink = _conversation_log()
    view = compact_context(
        sink.events, model_window=500, summarize=fake_summarizer, recent_tokens=150
    )
    payload = view.event_payload()
    assert set(payload) == {
        "summary_hash",
        "replaced_from_seq",
        "replaced_to_seq",
        "tokens_before",
        "tokens_after",
        "summary",
    }
    assert len(payload["summary_hash"]) == 64  # sha256 hex
    assert payload["tokens_after"] < payload["tokens_before"]


def test_recompaction_folds_prior_summary() -> None:
    """A second compaction summarizes the prior summary, never stacking two."""
    sink = _conversation_log(n_obs=4, obs_chars=400)
    first = compact_context(
        sink.events, model_window=400, summarize=fake_summarizer, recent_tokens=120
    )
    assert first.compacted
    _ev(sink, "r-c", EventType.COMPACTED, first.event_payload())
    # run grows again
    for i in range(4):
        _ev(sink, "r-c", EventType.OBSERVATION_RECEIVED, {"observation": f"late-{i} " + "z" * 400})

    seen: list[list[dict[str, Any]]] = []

    def spy(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return "SECOND-SUMMARY"

    second = compact_context(sink.events, model_window=400, summarize=spy, recent_tokens=120)
    assert second.compacted
    # the prior summary was part of what got re-summarized (or replaced range
    # still reaches back to the original earliest seq)
    assert second.replaced_from_seq == first.replaced_from_seq
    fed = "\n".join(str(m.get("content", "")) for m in seen[0])
    assert first.summary in fed
    # exactly one summary message in the new view
    marks = [m for m in second.messages if SUMMARY_MARKER in str(m.get("content", ""))]
    assert len(marks) == 1
    assert "SECOND-SUMMARY" in str(marks[0]["content"])


# --------------------------------------------------------------------------- #
# worker wiring — the turn-boundary hook
# --------------------------------------------------------------------------- #


def _reader_spec() -> AgentSpec:
    return AgentSpec(name="c-reader", system_prompt="sys", tools=("read_file",), model_id="stub")


def _reader_script(path: str) -> StubLLM:
    return StubLLM(
        [
            LLMResult("", (ToolCall(id="c1", name="read_file", arguments={"path": path}),)),
            LLMResult("", (ToolCall(id="c2", name="read_file", arguments={"path": path}),)),
            LLMResult(content="final answer"),
        ]
    )


def _run_big(tmp_path: Path, compaction: CompactionConfig | None) -> ListSink:
    big = tmp_path / "big.txt"
    big.write_text("b" * 6000)
    sink = ListSink()
    state = run_worker(
        _reader_spec(),
        "summarize the file",
        sink,
        llm=_reader_script(str(big)),
        run_id="r-comp",
        compaction=compaction,
    )
    assert state.status is RunStatus.FINISHED
    return sink


def test_worker_emits_compacted_and_shrinks_prompt(tmp_path: Path) -> None:
    config = CompactionConfig(
        model_window=600, recent_tokens=100, tool_output_tokens=50, summarize=fake_summarizer
    )
    sink = _run_big(tmp_path, config)
    compacted = [e for e in sink.events if e.type is EventType.COMPACTED]
    assert len(compacted) >= 1
    payload = compacted[0].payload
    assert payload["summary_hash"]
    assert payload["tokens_before"] > payload["tokens_after"]
    assert payload["replaced_to_seq"] >= payload["replaced_from_seq"]
    assert "FAKE-SUMMARY" in payload["summary"]
    # the log is append-only: the full pre-compaction history is still there
    types = [e.type for e in sink.events]
    assert types[0] is EventType.RUN_STARTED
    assert EventType.TOOL_RESPONDED in types
    assert all(a.seq < b.seq for a, b in zip(sink.events, sink.events[1:], strict=False))
    # the first model call AFTER the Compacted fact ran on the compacted view
    comp_seq = compacted[0].seq
    later_reqs = [e for e in sink.events if e.type is EventType.LLM_REQUESTED and e.seq > comp_seq]
    assert later_reqs, "the loop should keep calling the model after compaction"
    msgs = later_reqs[0].payload["messages"]
    assert msgs[0] == {"role": "system", "content": "sys"}  # system prompt preserved
    assert any(SUMMARY_MARKER in str(m.get("content", "")) for m in msgs)
    assert context_tokens(msgs) < config.ceiling()
    # the raw 4000-char tool dump is gone from the live prompt
    assert all(len(str(m.get("content", ""))) < 2000 for m in msgs)


def test_no_compaction_when_flag_off(tmp_path: Path) -> None:
    sink = _run_big(tmp_path, compaction=None)  # the default — existing behavior
    assert all(e.type is not EventType.COMPACTED for e in sink.events)


def test_compaction_noop_when_under_ceiling(tmp_path: Path) -> None:
    config = CompactionConfig(model_window=1_000_000, summarize=fake_summarizer)
    sink = _run_big(tmp_path, config)
    assert all(e.type is not EventType.COMPACTED for e in sink.events)


# --------------------------------------------------------------------------- #
# resume coherence — the event log is still the checkpoint
# --------------------------------------------------------------------------- #


def _compacted_unfinished_log() -> ListSink:
    """A run that compacted mid-flight and then stopped (crash) — resumable."""
    sink = ListSink()
    rid = "r-res"
    _ev(sink, rid, EventType.RUN_STARTED, {"agent": "a", "goal": "long goal"})  # seq 0
    _ev(sink, rid, EventType.LLM_RESPONDED, {"model": "m", "text": "early step"})  # seq 1
    _ev(sink, rid, EventType.OBSERVATION_RECEIVED, {"observation": "kept obs"})  # seq 2
    _ev(
        sink,
        rid,
        EventType.COMPACTED,
        {
            "summary_hash": "h" * 64,
            "replaced_from_seq": 0,
            "replaced_to_seq": 1,
            "tokens_before": 1000,
            "tokens_after": 100,
            "summary": "the run so far, condensed",
        },
    )  # seq 3
    _ev(sink, rid, EventType.MESSAGE_EMITTED, {"role": "user", "text": "post-compaction note"})
    return sink


def test_rebuild_messages_honors_compacted() -> None:
    sink = _compacted_unfinished_log()
    spec = AgentSpec(name="a", system_prompt="sys", model_id="stub")
    msgs = rebuild_messages(spec, sink.events)
    joined = "\n".join(str(m["content"]) for m in msgs)
    assert msgs[0]["role"] == "system"
    assert msgs[1] == summary_message("the run so far, condensed")
    assert "long goal" not in joined  # replaced range dropped
    assert "early step" not in joined
    assert "kept obs" in joined  # tail kept, in order
    assert "post-compaction note" in joined
    assert joined.index("kept obs") < joined.index("post-compaction note")


def test_compacted_run_resumes_coherently() -> None:
    sink = _compacted_unfinished_log()
    spec = AgentSpec(name="a", system_prompt="sys", model_id="stub")
    state = resume_run("r-res", sink, spec=spec, llm=StubLLM([LLMResult("resumed and done")]))
    assert state.status is RunStatus.FINISHED
    assert state.result == "resumed and done"
    # the continuation's first model call ran on the compacted view
    req = next(e for e in sink.events if e.type is EventType.LLM_REQUESTED)
    contents = [str(m.get("content", "")) for m in req.payload["messages"]]
    assert any(SUMMARY_MARKER in c and "condensed" in c for c in contents)
    assert all("early step" not in c for c in contents)
    assert any("kept obs" in c for c in contents)


def test_rebuild_messages_unchanged_without_compacted_event() -> None:
    """A log with no Compacted fact rebuilds exactly as pre-Slice-6."""
    sink = ListSink()
    _ev(sink, "r-p", EventType.RUN_STARTED, {"agent": "p", "goal": "do the thing"})
    _ev(sink, "r-p", EventType.LLM_RESPONDED, {"model": "m", "text": "thinking"})
    _ev(sink, "r-p", EventType.OBSERVATION_RECEIVED, {"observation": "saw output"})
    _ev(sink, "r-p", EventType.MESSAGE_EMITTED, {"role": "user", "text": "redirect"})
    spec = AgentSpec(name="p", system_prompt="sys", model_id="stub")
    msgs = rebuild_messages(spec, sink.events)
    assert msgs == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "do the thing"},
        {"role": "assistant", "content": "thinking"},
        {"role": "user", "content": "[tool observation] saw output"},
        {"role": "user", "content": "redirect"},
    ]
