"""Multi-run control-plane dashboard: headless data-layer + a Textual pilot.

The rendered full-screen composite is only truly verifiable in a real terminal;
here we pin the load-bearing data layer (per-run ring/dedup, tree ordering,
roll-up, activity coalescing) and drive a headless ``run_test()`` pilot that
mounts the dashboard against a few fixture runs, exercises selection, and asserts
a steer keybinding publishes a command onto the bus.
"""

from __future__ import annotations

from collections import deque

from loom.dashboard import (
    DashboardApp,
    RunModel,
    banner_text,
    estimate_tokens,
    global_activity_line,
    meters_report,
    order_runs,
    roll_up,
    rollup_report,
    run_color,
    run_priority,
    status_glyph,
)
from loom.events import Event, EventType, worker_source
from loom.store import RunStatus, RunSummary, summarize_run
from loom.tui import dedup_merge

# --------------------------------------------------------------------------- #
# Fixtures — per-run event logs (explicit gap-free seqs, no Postgres)
# --------------------------------------------------------------------------- #


def _ev(run_id: str, seq: int, etype: EventType, payload: dict[str, object] | None = None) -> Event:
    return Event.new(run_id, etype, worker_source("w1"), payload or {}).with_seq(seq)


def _finished_run(run_id: str = "run-fin") -> list[Event]:
    return [
        _ev(run_id, 0, EventType.RUN_STARTED, {"agent": "echo", "goal": "say hi"}),
        _ev(run_id, 1, EventType.LLM_REQUESTED, {"model": "stub", "messages": [{"content": "hi"}]}),
        _ev(run_id, 2, EventType.LLM_RESPONDED, {"model": "stub", "text": "done"}),
        _ev(run_id, 3, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "done"}),
        _ev(run_id, 4, EventType.RUN_FINISHED, {"result": "done"}),
    ]


def _awaiting_run(run_id: str = "run-await") -> list[Event]:
    return [
        _ev(run_id, 0, EventType.RUN_STARTED, {"agent": "shell", "goal": "run a command"}),
        _ev(run_id, 1, EventType.LLM_REQUESTED, {"model": "stub", "messages": [{"content": "go"}]}),
        _ev(run_id, 2, EventType.ACTION_PROPOSED, {"action": "shell_exec", "args": {}}),
        _ev(run_id, 3, EventType.CONFIRMATION_REQUESTED, {"prompt": "Approve shell_exec()?"}),
    ]


def _running_run(run_id: str = "run-live") -> list[Event]:
    return [
        _ev(run_id, 0, EventType.RUN_STARTED, {"agent": "shell", "goal": "think"}),
        _ev(run_id, 1, EventType.LLM_REQUESTED, {"model": "stub", "messages": [{"content": "x"}]}),
    ]


class _FakeStore:
    """Replay + list_runs over in-memory per-run logs (the EventStore read side)."""

    def __init__(self, logs: dict[str, list[Event]]) -> None:
        self._logs = logs

    def replay(self, run_id: str) -> list[Event]:
        return list(self._logs.get(run_id, []))

    def list_runs(self, limit: int = 20) -> list[RunSummary]:
        return [summarize_run(rid, evs) for rid, evs in self._logs.items()][:limit]


def _fake_bus() -> object:
    import fakeredis

    from loom.bus import Bus

    return Bus(client=fakeredis.FakeStrictRedis(decode_responses=True))


# --------------------------------------------------------------------------- #
# Per-run ring buffer + dedup (the decoupled event model)
# --------------------------------------------------------------------------- #


def test_run_model_ingest_dedups_and_projects() -> None:
    m = RunModel("run-fin")
    events = _finished_run()
    for ev in events:
        assert m.ingest(ev) is True
    # A backfill/tail overlap (seq already seen) is dropped, not re-folded.
    assert m.ingest(events[2]) is False
    assert m.state.status is RunStatus.FINISHED
    assert m.state.event_count == 5  # the dup did not inflate the projection
    assert m.turns == 1  # one LLMRequested
    assert list(m.ring)[-1].type is EventType.RUN_FINISHED


def test_run_model_ring_is_bounded() -> None:
    m = RunModel("r", ring_size=3)
    for i in range(10):
        m.ingest(_ev("r", i, EventType.OBSERVATION_RECEIVED, {"observation": str(i)}))
    assert isinstance(m.ring, deque)
    assert len(m.ring) == 3  # bounded — old events fall off the front
    assert [e.seq for e in m.ring] == [7, 8, 9]
    assert m.last_seq == 9  # projection state is unaffected by the ring cap


def test_dedup_merge_per_run_backfill_then_live() -> None:
    # The same seq-monotonic merge the WatchApp uses, applied per run: a run's
    # backfill and its live tail overlap, and the overlap collapses losslessly.
    events = _finished_run()
    replayed = events[:3]
    live = events[1:]  # overlaps seq 1..2
    merged = list(dedup_merge(replayed, live))
    assert [e.seq for e in merged] == [0, 1, 2, 3, 4]
    # And folding that merge through a RunModel matches a straight ingest.
    m = RunModel("run-fin")
    for ev in merged:
        m.ingest(ev)
    assert m.state.status is RunStatus.FINISHED


def test_two_runs_have_independent_dedup() -> None:
    a, b = RunModel("a"), RunModel("b")
    for ev in _finished_run("a"):
        a.ingest(ev)
    for ev in _running_run("b"):
        b.ingest(ev)
    assert a.state.status is RunStatus.FINISHED
    assert b.state.status is RunStatus.RUNNING
    assert a.last_seq == 4
    assert b.last_seq == 1


# --------------------------------------------------------------------------- #
# Tree ordering + status glyphs + roll-up
# --------------------------------------------------------------------------- #


def _models() -> dict[str, RunModel]:
    models: dict[str, RunModel] = {}
    for logs in (_finished_run(), _awaiting_run(), _running_run()):
        m = RunModel(logs[0].run_id)
        for ev in logs:
            m.ingest(ev)
        models[m.run_id] = m
    return models


def test_order_surfaces_awaiting_then_running_first() -> None:
    order = order_runs(_models())
    # Awaiting-confirmation is the human's blocker → first; finished → last.
    assert order[0] == "run-await"
    assert order[1] == "run-live"
    assert order[-1] == "run-fin"


def test_run_priority_ranking() -> None:
    assert run_priority(RunStatus.RUNNING, awaiting=True) == 0  # awaiting outranks all
    assert run_priority(RunStatus.PAUSED, awaiting=False) == 1
    assert run_priority(RunStatus.RUNNING, awaiting=False) == 2
    assert run_priority(RunStatus.FINISHED, awaiting=False) == 5


def test_status_glyphs() -> None:
    assert status_glyph(RunStatus.RUNNING, False)[0] == "●"
    assert status_glyph(RunStatus.RUNNING, True)[0] == "◐"  # awaiting overrides running
    assert status_glyph(RunStatus.FINISHED, False)[0] == "✓"
    assert status_glyph(RunStatus.ERRORED, False)[0] == "✗"


def test_roll_up_counts() -> None:
    rollup = roll_up(_models())
    assert rollup.total == 3
    assert rollup.awaiting == 1
    assert rollup.running == 1
    assert rollup.done == 1  # the finished run
    assert rollup.finished == 1
    assert rollup.errored == 0
    assert rollup.error_rate == 0.0
    # Token totals aggregate every run's tally (fixture logs carry LLM events).
    assert rollup.tokens == sum(m.tokens for m in _models().values())


def test_reports_render() -> None:
    models = _models()
    assert "AWAITING CONFIRMATION" in banner_text(models["run-await"])
    assert "no run selected" in banner_text(None)
    assert "shell" in meters_report(models["run-await"])
    assert "3 runs" in rollup_report(roll_up(models))


def test_estimate_tokens_from_llm_events() -> None:
    req = _ev("r", 0, EventType.LLM_REQUESTED, {"model": "m", "messages": [{"content": "x" * 40}]})
    resp = _ev("r", 1, EventType.LLM_RESPONDED, {"model": "m", "text": "y" * 20})
    assert estimate_tokens(req) == 10  # 40 chars / 4
    assert estimate_tokens(resp) == 5  # 20 chars / 4
    assert estimate_tokens(_ev("r", 2, EventType.OBSERVATION_RECEIVED, {"observation": "z"})) == 0


def test_activity_line_tags_run_and_type() -> None:
    line = global_activity_line("run-live", _running_run()[0]).plain
    assert "run-live" in line
    assert "RunStarted" in line
    # A run keeps a stable color across calls.
    assert run_color("run-live") == run_color("run-live")


# --------------------------------------------------------------------------- #
# Textual pilot smoke — mount against fixtures, select, steer
# --------------------------------------------------------------------------- #


def _fixture_store() -> _FakeStore:
    return _FakeStore(
        {
            "run-fin": _finished_run(),
            "run-await": _awaiting_run(),
            "run-live": _running_run(),
        }
    )


async def test_pilot_mounts_tree_and_selects_awaiting_first() -> None:
    from textual.widgets import Tree

    app = DashboardApp(
        _fixture_store(),  # type: ignore[arg-type]
        _fake_bus(),  # type: ignore[arg-type]
        flush_interval=0.01,
        discover_interval=0.02,
        poll_interval=0.02,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        # All three fixture runs discovered and modeled.
        assert set(app._models) == {"run-fin", "run-await", "run-live"}
        # Selection defaults to the highest-priority run (awaiting the human).
        assert app._selected == "run-await"
        # The tree mounted a node per run.
        tree = app.query_one("#runtree", Tree)
        assert len(tree.root.children) == 3
        # The center stream re-hydrated the selected run (backfilled its ring).
        assert app._stream_run == "run-await"
        assert app._stream_seq >= 0


async def test_pilot_steer_publishes_command_for_selected_run() -> None:
    from loom.commands import CommandKind, drain_commands

    bus = _fake_bus()
    app = DashboardApp(
        _fixture_store(),  # type: ignore[arg-type]
        bus,  # type: ignore[arg-type]
        flush_interval=0.01,
        discover_interval=0.02,
        poll_interval=0.02,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        assert app._selected == "run-await"
        await pilot.press("p")  # pause the selected (awaiting) run
        await pilot.press("a")  # approve its pending confirmation
        await pilot.pause(0.05)

    # Both steering keys published commands onto the SELECTED run's channel.
    cmds = [c for _sid, c in drain_commands(bus, "run-await")]  # type: ignore[arg-type]
    assert [c.kind for c in cmds] == [CommandKind.PAUSE, CommandKind.APPROVE]
    assert all(c.source == "human" for c in cmds)
    # Nothing leaked onto a different run's channel.
    assert drain_commands(bus, "run-fin") == []  # type: ignore[arg-type]


async def test_pilot_navigate_switches_selection_and_stream() -> None:
    bus = _fake_bus()
    app = DashboardApp(
        _fixture_store(),  # type: ignore[arg-type]
        bus,  # type: ignore[arg-type]
        flush_interval=0.01,
        discover_interval=0.02,
        poll_interval=0.02,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        assert app._selected == "run-await"
        await pilot.press("j")  # move the tree cursor down → next run (peek)
        await pilot.pause(0.1)
        assert app._selected == "run-live"  # ordering: await, live, fin
        # The center stream followed the selection switch (re-hydrated).
        assert app._stream_run == "run-live"


async def test_pilot_inject_publishes_message_for_selected() -> None:
    from loom.commands import CommandKind, drain_commands

    bus = _fake_bus()
    app = DashboardApp(
        _fixture_store(),  # type: ignore[arg-type]
        bus,  # type: ignore[arg-type]
        flush_interval=0.01,
        discover_interval=0.02,
        poll_interval=0.02,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        await pilot.press("i")  # arm the inject input
        await pilot.pause(0.05)
        for ch in "halt":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause(0.05)

    cmds = [c for _sid, c in drain_commands(bus, "run-await")]  # type: ignore[arg-type]
    assert [c.kind for c in cmds] == [CommandKind.INJECT]
    assert cmds[0].payload["message"] == "halt"
