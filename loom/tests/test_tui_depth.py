"""Observability deepening (2026-07-11): the pure data layer behind the watch
TUI's detail pane / tool-I/O inspector / filter box / token-cost accounting, the
dashboard's drill-down / roll-up / sparklines, and the stats estimators they
share. Everything here is headless — pure functions over the frozen event model
— plus one pilot test pinning the new keybinding wiring.
"""

from __future__ import annotations

from loom.dashboard import (
    RunModel,
    activity_sparkline,
    meters_report,
    recent_event_labels,
    roll_up,
    rollup_report,
    run_sparkline,
)
from loom.events import Event, EventType, worker_source
from loom.stats import (
    DEFAULT_PRICE,
    TokenTally,
    activity_buckets,
    estimate_completion_tokens,
    estimate_cost_usd,
    estimate_prompt_tokens,
    estimate_text_tokens,
    price_for_model,
    sparkline,
    tally_events,
)
from loom.tui import (
    EventFilter,
    WatchApp,
    event_detail,
    event_summary,
    event_type_style,
    find_tool_pair,
    format_payload,
    matches_filter,
    parse_filter,
    select_neighbor,
    state_report,
    tool_io_report,
)


def _ev(
    seq: int,
    etype: EventType,
    payload: dict[str, object] | None = None,
    *,
    source: str | None = None,
    request_hash: str | None = None,
) -> Event:
    return Event.new(
        "r", etype, source or worker_source("w1"), payload or {}, request_hash=request_hash
    ).with_seq(seq)


# --------------------------------------------------------------------------- #
# stats — token estimators
# --------------------------------------------------------------------------- #


def test_estimate_text_tokens() -> None:
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("x" * 40) == 10


def test_estimate_prompt_tokens_sums_message_content() -> None:
    ev = _ev(
        0,
        EventType.LLM_REQUESTED,
        {"model": "stub", "messages": [{"content": "a" * 20}, {"content": "b" * 20}]},
    )
    assert estimate_prompt_tokens(ev) == 10  # 40 chars / 4
    assert estimate_prompt_tokens(_ev(1, EventType.LLM_RESPONDED, {"model": "s", "text": "x"})) == 0


def test_estimate_completion_tokens_counts_text_and_tool_calls() -> None:
    ev = _ev(
        0,
        EventType.LLM_RESPONDED,
        {
            "model": "stub",
            "text": "y" * 20,
            "tool_calls": [{"id": "1", "name": "grep", "arguments": '{"q":"x"}'}],
        },
    )
    # 20 text chars + 4 name chars + 9 argument chars = 33 // 4 = 8
    assert estimate_completion_tokens(ev) == 8
    assert (
        estimate_completion_tokens(_ev(1, EventType.OBSERVATION_RECEIVED, {"observation": "z"}))
        == 0
    )


# --------------------------------------------------------------------------- #
# stats — pricing / cost
# --------------------------------------------------------------------------- #


def test_price_for_model_prefix_rules() -> None:
    assert price_for_model("stub") == (0.0, 0.0)
    assert price_for_model("stub-fast-v2") == (0.0, 0.0)  # prefix match
    # Longest prefix wins: claude-opus-4 hits "claude-opus", not bare "claude".
    assert price_for_model("claude-opus-4") == (15.00, 75.00)
    assert price_for_model("claude-9-experimental") == (3.00, 15.00)
    assert price_for_model("mystery-model-x") == DEFAULT_PRICE
    assert price_for_model("STUB") == (0.0, 0.0)  # case-insensitive


def test_estimate_cost_usd() -> None:
    assert estimate_cost_usd("stub", 1_000_000, 1_000_000) == 0.0
    # claude-sonnet: $3/M in + $15/M out.
    assert estimate_cost_usd("claude-sonnet-4", 1_000_000, 0) == 3.0
    assert estimate_cost_usd("claude-sonnet-4", 0, 1_000_000) == 15.0


def test_token_tally_folds_llm_events() -> None:
    events = [
        _ev(0, EventType.RUN_STARTED, {"agent": "echo", "goal": "hi"}),
        _ev(
            1,
            EventType.LLM_REQUESTED,
            {"model": "claude-sonnet-4", "messages": [{"content": "x" * 400}]},
        ),
        _ev(2, EventType.LLM_RESPONDED, {"model": "claude-sonnet-4", "text": "y" * 400}),
        _ev(3, EventType.TOOL_RESPONDED, {"tool": "t", "result": "ignored"}),
    ]
    tally = tally_events(events)
    assert tally.tokens_in == 100
    assert tally.tokens_out == 100
    assert tally.requests == 1
    assert tally.responses == 1
    assert tally.cached_responses == 0
    # 100 tok in @ $3/M + 100 tok out @ $15/M.
    assert abs(tally.cost_usd - (100 * 3 + 100 * 15) / 1e6) < 1e-12
    assert tally.total_tokens == 200
    # Incremental add() matches the whole-log fold.
    inc = TokenTally()
    for ev in events:
        inc.add(ev)
    assert inc == tally


def test_token_tally_cached_response_counts_tokens_but_no_cost() -> None:
    tally = TokenTally()
    tally.add(
        _ev(
            0,
            EventType.LLM_RESPONDED,
            {"model": "claude-sonnet-4", "text": "y" * 400, "cached": True},
        )
    )
    assert tally.tokens_out == 100
    assert tally.cached_responses == 1
    assert tally.cost_usd == 0.0


# --------------------------------------------------------------------------- #
# stats — activity buckets + sparkline
# --------------------------------------------------------------------------- #


def test_activity_buckets_windows_and_orders() -> None:
    now = 1000.0
    times = [999.0, 998.0, 940.0, 850.0, 1500.0]  # 850 + 1500 fall outside
    buckets = activity_buckets(times, now=now, window_s=120.0, n_buckets=12)
    assert len(buckets) == 12
    assert sum(buckets) == 3
    assert buckets[-1] == 2  # 999 + 998 land in the newest bucket
    assert activity_buckets(times, now=now, window_s=0, n_buckets=12) == []
    assert activity_buckets(times, now=now, window_s=60, n_buckets=0) == []


def test_activity_buckets_edge_lands_in_last_bucket() -> None:
    # t == now must not index past the end.
    assert activity_buckets([1000.0], now=1000.0, window_s=10.0, n_buckets=5)[-1] == 1


def test_sparkline_scales() -> None:
    assert sparkline([]) == ""
    assert sparkline([0, 0, 0]) == "▁▁▁"
    line = sparkline([0, 1, 8])
    assert len(line) == 3
    assert line[0] == "▁"
    assert line[2] == "█"  # the peak maps to the top glyph
    assert line[1] != "▁"  # any non-zero count is visibly above the baseline


# --------------------------------------------------------------------------- #
# tui — filter parse + match
# --------------------------------------------------------------------------- #


def test_parse_filter_grammar() -> None:
    f = parse_filter("type:tool source:worker grep it")
    assert f.types == ("tool",)
    assert f.sources == ("worker",)
    assert f.text == "grep it"
    assert f.active
    assert not parse_filter("").active
    assert parse_filter("type: source:").types == ()  # empty prefixes dropped


def test_matches_filter() -> None:
    tool = _ev(0, EventType.TOOL_REQUESTED, {"tool": "grep", "args": {"q": "x"}})
    msg = _ev(1, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "hello"}, source="human")
    assert matches_filter(EventFilter(), tool)  # empty filter passes all
    assert matches_filter(parse_filter("type:tool"), tool)
    assert not matches_filter(parse_filter("type:tool"), msg)
    assert matches_filter(parse_filter("source:human"), msg)
    assert not matches_filter(parse_filter("source:human"), tool)
    assert matches_filter(parse_filter("grep"), tool)  # free text hits the summary
    assert matches_filter(parse_filter("HELLO"), msg)  # case-insensitive
    assert not matches_filter(parse_filter("type:tool source:human"), tool)  # conjunction


# --------------------------------------------------------------------------- #
# tui — the six build-out event types render
# --------------------------------------------------------------------------- #


def test_new_event_type_summaries() -> None:
    cases: list[tuple[EventType, dict[str, object], list[str]]] = [
        (
            EventType.COMPACTED,
            {
                "replaced_from_seq": 3,
                "replaced_to_seq": 40,
                "tokens_before": 900,
                "tokens_after": 90,
            },
            ["3..40", "900", "90"],
        ),
        (
            EventType.RUN_FORKED,
            {"parent_run_id": "run-parent", "forked_at_seq": 7},
            ["run-parent", "@7"],
        ),
        (
            EventType.ACTION_EDITED,
            {"name": "shell_exec", "args": {"command": "ls"}, "source": "human"},
            ["shell_exec", "edited by human", "ls"],
        ),
        (
            EventType.MODEL_CHANGED,
            {"old_model": "stub", "new_model": "claude-sonnet-4", "source": "controller"},
            ["stub", "claude-sonnet-4", "controller"],
        ),
        (
            EventType.SUBTREE_KILLED,
            {"root_worker": "worker:w7", "source": "human"},
            ["worker:w7", "human"],
        ),
        (
            EventType.COMMAND_REJECTED,
            {
                "command_kind": "approve",
                "source": "controller",
                "reason": "policy: controller may not approve",
            },
            ["approve", "controller", "policy"],
        ),
    ]
    for etype, payload, needles in cases:
        summary = event_summary(_ev(0, etype, payload))
        for needle in needles:
            assert needle in summary, f"{etype}: {needle!r} not in {summary!r}"


def test_new_event_types_have_accent_styles() -> None:
    assert event_type_style(EventType.COMMAND_REJECTED) == "bold red"
    assert event_type_style(EventType.SUBTREE_KILLED) == "bold red"
    assert event_type_style(EventType.COMPACTED) == "bold blue"
    assert event_type_style(EventType.RUN_FORKED) == "bold magenta"
    assert event_type_style(EventType.ACTION_EDITED) == "bold yellow"
    assert event_type_style(EventType.MODEL_CHANGED) == "bold yellow"
    assert event_type_style(EventType.MESSAGE_EMITTED) == "bold"  # default unchanged


# --------------------------------------------------------------------------- #
# tui — event detail + tool-I/O inspector
# --------------------------------------------------------------------------- #


def test_event_detail_shows_envelope_and_payload() -> None:
    ev = _ev(5, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "the full text"})
    detail = event_detail(ev).plain
    for needle in (
        ev.id,
        "MessageEmitted",
        "worker:w1",
        '"role": "assistant"',
        "the full text",
        "5",
    ):
        assert needle in detail
    # Payload is the pretty canonical form.
    assert format_payload(ev.payload) in detail


def test_find_tool_pair_by_request_hash() -> None:
    req = _ev(1, EventType.TOOL_REQUESTED, {"tool": "grep", "args": {"q": "x"}})
    assert req.request_hash is not None  # auto-derived for request types
    decoy = _ev(
        2, EventType.TOOL_RESPONDED, {"tool": "grep", "result": "wrong"}, request_hash="other"
    )
    resp = _ev(
        3,
        EventType.TOOL_RESPONDED,
        {"tool": "grep", "result": "right"},
        request_hash=req.request_hash,
    )
    events = [req, decoy, resp]
    assert find_tool_pair(events, req) is resp  # hash beats the nearer name match
    assert find_tool_pair(events, resp) is req


def test_find_tool_pair_falls_back_to_tool_name() -> None:
    req = _ev(1, EventType.TOOL_REQUESTED, {"tool": "grep", "args": {}})
    other = _ev(2, EventType.TOOL_RESPONDED, {"tool": "ls", "result": "no"})
    resp = Event.new(
        "r", EventType.TOOL_RESPONDED, worker_source("w1"), {"tool": "grep", "result": "hi"}
    ).with_seq(3)
    events = [req, other, resp]
    assert find_tool_pair(events, resp) is req  # response→request by name
    assert find_tool_pair(events, other) is None  # no ls request exists
    assert (
        find_tool_pair(events, _ev(4, EventType.MESSAGE_EMITTED, {"role": "a", "text": "b"}))
        is None
    )


def test_tool_io_report_pairs_args_and_result() -> None:
    req = _ev(1, EventType.TOOL_REQUESTED, {"tool": "grep", "args": {"q": "x"}})
    resp = _ev(
        2,
        EventType.TOOL_RESPONDED,
        {"tool": "grep", "result": "match: x"},
        request_hash=req.request_hash,
    )
    body = tool_io_report(req, resp).plain
    assert "grep" in body
    assert '"q": "x"' in body
    assert "match: x" in body
    pending = tool_io_report(req, None).plain
    assert "(pending)" in pending
    orphan = tool_io_report(None, resp).plain
    assert "(not found)" in orphan


def test_event_detail_embeds_tool_io_for_tool_events() -> None:
    req = _ev(1, EventType.TOOL_REQUESTED, {"tool": "grep", "args": {"q": "x"}})
    resp = _ev(
        2,
        EventType.TOOL_RESPONDED,
        {"tool": "grep", "result": "match"},
        request_hash=req.request_hash,
    )
    detail = event_detail(req, [req, resp]).plain
    assert "tool i/o" in detail
    assert "match" in detail  # the response's result is visible from the request


# --------------------------------------------------------------------------- #
# tui — detail selection navigation
# --------------------------------------------------------------------------- #


def test_select_neighbor() -> None:
    events = [_ev(s, EventType.OBSERVATION_RECEIVED, {"observation": str(s)}) for s in (2, 5, 9)]
    assert select_neighbor([], None, 1) is None
    assert select_neighbor(events, None, -1) == 9  # first selection = newest
    assert select_neighbor(events, 9, -1) == 5
    assert select_neighbor(events, 5, -1) == 2
    assert select_neighbor(events, 2, -1) == 2  # clamps at the oldest
    assert select_neighbor(events, 2, 1) == 5
    assert select_neighbor(events, 9, 1) == 9  # clamps at the newest
    # A selection that vanished under a filter change snaps to a survivor.
    assert select_neighbor(events, 6, 1) in {5, 9}


# --------------------------------------------------------------------------- #
# tui — token/cost lines in the state pane
# --------------------------------------------------------------------------- #


def test_state_report_includes_tally_lines() -> None:
    from loom.store import project

    events = [
        _ev(0, EventType.RUN_STARTED, {"agent": "echo", "goal": "hi"}),
        _ev(
            1,
            EventType.LLM_REQUESTED,
            {"model": "claude-sonnet-4", "messages": [{"content": "x" * 400}]},
        ),
        _ev(
            2,
            EventType.LLM_RESPONDED,
            {"model": "claude-sonnet-4", "text": "y" * 400, "cached": True},
        ),
    ]
    report = state_report(project(events), turns=1, tally=tally_events(events))
    assert "100 in / 100 out" in report
    assert "~cost" in report
    # Only the request spent (100 tok in @ $3/M); the cached response was free.
    assert "$0.0003" in report
    assert "(1 cached)" in report
    # Without a tally the report stays the Slice-2 shape.
    assert "~cost" not in state_report(project(events), turns=1)


# --------------------------------------------------------------------------- #
# dashboard — RunModel accumulators for the new event types
# --------------------------------------------------------------------------- #


def _rev(
    run_id: str, seq: int, etype: EventType, payload: dict[str, object] | None = None
) -> Event:
    return Event.new(run_id, etype, worker_source("w1"), payload or {}).with_seq(seq)


def test_run_model_tracks_model_fork_and_rejections() -> None:
    m = RunModel("run-x")
    m.ingest(_rev("run-x", 0, EventType.RUN_STARTED, {"agent": "shell", "goal": "g"}))
    m.ingest(
        _rev("run-x", 1, EventType.RUN_FORKED, {"parent_run_id": "run-parent", "forked_at_seq": 4})
    )
    m.ingest(
        _rev(
            "run-x", 2, EventType.LLM_REQUESTED, {"model": "stub", "messages": [{"content": "hi"}]}
        )
    )
    m.ingest(
        _rev(
            "run-x",
            3,
            EventType.MODEL_CHANGED,
            {"old_model": "stub", "new_model": "claude-sonnet-4"},
        )
    )
    m.ingest(
        _rev("run-x", 4, EventType.COMMAND_REJECTED, {"command_kind": "approve", "reason": "no"})
    )
    m.ingest(_rev("run-x", 5, EventType.SUBTREE_KILLED, {"root_worker": "worker:w2"}))
    m.ingest(_rev("run-x", 6, EventType.COMPACTED, {"replaced_from_seq": 0, "replaced_to_seq": 3}))
    assert m.model == "claude-sonnet-4"
    assert m.forked_from == "run-parent"
    assert m.rejected_commands == 1
    assert m.state.status.value == "running"  # audit facts don't move the projection
    assert len(m.event_times) == 7
    report = meters_report(m)
    assert "claude-sonnet-4" in report
    assert "run-parent" in report
    assert "rejected" in report


def test_run_model_tally_matches_stats() -> None:
    m = RunModel("run-t")
    events = [
        _rev(
            "run-t",
            0,
            EventType.LLM_REQUESTED,
            {"model": "stub", "messages": [{"content": "x" * 40}]},
        ),
        _rev("run-t", 1, EventType.LLM_RESPONDED, {"model": "stub", "text": "y" * 20}),
    ]
    for ev in events:
        m.ingest(ev)
    assert m.tally == tally_events(events)
    assert m.tokens == m.tally.total_tokens  # the coarse figure is the tally's sum


def test_recent_event_labels_tail_oldest_first() -> None:
    m = RunModel("run-x")
    for i in range(8):
        m.ingest(_rev("run-x", i, EventType.OBSERVATION_RECEIVED, {"observation": f"obs-{i}"}))
    labels = [label.plain for label in recent_event_labels(m, n=3)]
    assert len(labels) == 3
    assert "obs-5" in labels[0]
    assert "obs-7" in labels[-1]
    assert all("ObservationReceived" in label for label in labels)
    assert recent_event_labels(RunModel("empty")) == []


def test_rollup_report_renders_tokens_cost_and_errors() -> None:
    models: dict[str, RunModel] = {}
    fin = RunModel("run-fin")
    fin.ingest(_rev("run-fin", 0, EventType.RUN_STARTED, {"agent": "a", "goal": "g"}))
    fin.ingest(_rev("run-fin", 1, EventType.RUN_FINISHED, {"result": "ok"}))
    err = RunModel("run-err")
    err.ingest(_rev("run-err", 0, EventType.RUN_STARTED, {"agent": "a", "goal": "g"}))
    err.ingest(_rev("run-err", 1, EventType.RUN_ERRORED, {"error": "boom"}))
    err.ingest(
        _rev("run-err", 2, EventType.COMMAND_REJECTED, {"command_kind": "approve", "reason": "no"})
    )
    models["run-fin"], models["run-err"] = fin, err
    rollup = roll_up(models)
    assert rollup.errored == 1
    assert rollup.finished == 1
    assert rollup.error_rate == 0.5
    assert rollup.rejected_commands == 1
    report = rollup_report(rollup, spark="▁▂▃")
    assert "2 runs" in report
    assert "err" in report
    assert "50%" in report
    assert "rejected cmds: 1" in report
    assert "▁▂▃" in report


def test_sparklines_from_models() -> None:
    m = RunModel("run-x")
    for i in range(4):
        m.ingest(_rev("run-x", i, EventType.OBSERVATION_RECEIVED, {"observation": str(i)}))
    now = max(m.event_times) + 1.0
    spark = run_sparkline(m, now=now)
    assert len(spark) == 16
    assert any(ch != "▁" for ch in spark)  # activity registers
    global_spark = activity_sparkline({"run-x": m}, now=now)
    assert len(global_spark) == 24
    assert activity_sparkline({}, now=now) == "▁" * 24  # no runs → flat baseline


# --------------------------------------------------------------------------- #
# pilot — the new keybindings wire up (detail toggle, selection, filter)
# --------------------------------------------------------------------------- #


class _FakeStore:
    def __init__(self, events: list[Event]) -> None:
        self._events = events

    def replay(self, run_id: str) -> list[Event]:
        return list(self._events)


class _FakeBus:
    enabled = False

    def read_since(
        self, run_id: str, *, last_id: str = "0", count: int = 1000
    ) -> list[tuple[str, Event]]:
        return []


def _watch_events() -> list[Event]:
    return [
        _ev(0, EventType.RUN_STARTED, {"agent": "echo", "goal": "hi"}),
        _ev(1, EventType.TOOL_REQUESTED, {"tool": "grep", "args": {"q": "x"}}),
        _ev(2, EventType.TOOL_RESPONDED, {"tool": "grep", "result": "match"}),
        _ev(3, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "done"}),
    ]


async def test_pilot_detail_and_filter_keys() -> None:
    from textual.widgets import Input, RichLog

    app = WatchApp(
        "r",
        _FakeStore(_watch_events()),  # type: ignore[arg-type]
        _FakeBus(),  # type: ignore[arg-type]
        flush_interval=0.01,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        assert app._last_seq == 3
        # v opens the detail pane on the newest event; k walks backwards.
        await pilot.press("v")
        assert app._detail_open
        assert app._detail_seq == 3
        await pilot.press("k")
        assert app._detail_seq == 2
        detail = app.query_one("#detail", RichLog)
        assert detail.has_class("open")
        # / arms the filter box; submitting narrows the stream to tool events.
        await pilot.press("slash")
        box = app.query_one("#filterbox", Input)
        assert not box.disabled
        for ch in "type:tool":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert app._filter.active
        assert len(app._filtered_events()) == 2
        # escape clears the filter entirely.
        await pilot.press("escape")
        assert not app._filter.active
