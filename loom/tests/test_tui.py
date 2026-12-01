"""TUI data layer: backfill+tail dedup merge, line/summary formatting, and a
headless Textual pilot smoke test (bonus).

The rendered widgets are not asserted pixel-for-pixel; we test the merge/format
logic that feeds them (the load-bearing part) plus that the app mounts, backfills
a replay, and writes lines without touching the real store/bus.
"""

from __future__ import annotations

from loom.events import Event, EventType, worker_source
from loom.tui import (
    WatchApp,
    banner_text,
    dedup_merge,
    event_line,
    event_summary,
    source_style,
    state_report,
)


def _ev(seq: int, etype: EventType, payload: dict[str, object] | None = None) -> Event:
    return Event.new("r", etype, worker_source("w1"), payload or {}).with_seq(seq)


def _run_events() -> list[Event]:
    return [
        _ev(0, EventType.RUN_STARTED, {"agent": "echo", "goal": "hi"}),
        _ev(1, EventType.LLM_REQUESTED, {"model": "stub", "messages": []}),
        _ev(2, EventType.LLM_RESPONDED, {"model": "stub", "text": ""}),
        _ev(3, EventType.ACTION_PROPOSED, {"action": "shell_exec", "args": {"command": "echo hi"}}),
        _ev(4, EventType.TOOL_REQUESTED, {"tool": "shell_exec", "args": {"command": "echo hi"}}),
        _ev(5, EventType.TOOL_RESPONDED, {"tool": "shell_exec", "result": "hi"}),
        _ev(6, EventType.ACTION_EXECUTED, {"action": "shell_exec", "args": {"command": "echo hi"}}),
        _ev(7, EventType.OBSERVATION_RECEIVED, {"observation": "hi"}),
        _ev(8, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "done"}),
        _ev(9, EventType.RUN_FINISHED, {"result": "done"}),
    ]


def test_dedup_merge_drops_overlap() -> None:
    events = _run_events()
    replayed = events[:6]  # backfill through seq 5
    live = events[3:]  # bus tail overlaps 3..5, then 6..9
    merged = list(dedup_merge(replayed, live))
    assert [e.seq for e in merged] == list(range(10))


def test_dedup_merge_empty_replay() -> None:
    events = _run_events()
    merged = list(dedup_merge([], events))
    assert [e.seq for e in merged] == list(range(10))


def test_dedup_merge_live_only_new() -> None:
    events = _run_events()
    # replay already has everything; live re-sends a prefix -> nothing new.
    merged = list(dedup_merge(events, events[:4]))
    assert [e.seq for e in merged] == list(range(10))


def test_event_summary_variants() -> None:
    ev = _run_events()
    assert "echo" in event_summary(ev[0])
    assert event_summary(ev[5]) == "shell_exec → hi"
    assert event_summary(ev[7]) == "hi"


def test_event_line_contains_source_and_type() -> None:
    line = event_line(_run_events()[0]).plain
    assert "worker:w1" in line
    assert "RunStarted" in line


def test_source_style() -> None:
    assert source_style("worker:w1") == "green"
    assert source_style("orchestrator") == "bold cyan"
    assert source_style("human") == "bold magenta"


def test_state_report_renders() -> None:
    from loom.store import project

    state = project(_run_events())
    report = state_report(state, turns=1)
    assert "finished" in report
    assert "echo" in report


# --- Textual pilot smoke (bonus) -------------------------------------------- #


class _FakeStore:
    """Minimal store: replay returns a canned log; no Postgres."""

    def __init__(self, events: list[Event]) -> None:
        self._events = events

    def replay(self, run_id: str) -> list[Event]:
        return list(self._events)


class _FakeBus:
    """Minimal bus: disabled + empty tail so the poll loop ends cleanly."""

    enabled = False

    def read_since(
        self, run_id: str, *, last_id: str = "0", count: int = 1000
    ) -> list[tuple[str, Event]]:
        return []


async def test_pilot_backfills_and_flushes() -> None:
    events = _run_events()
    app = WatchApp(
        "r",
        _FakeStore(events),  # type: ignore[arg-type]
        _FakeBus(),  # type: ignore[arg-type]
        exit_when_finished=True,
        flush_interval=0.01,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        assert app._last_seq == 9
        assert app._turns == 1
        from loom.store import project

        assert project(app._events).status.value == "finished"


# --- steering banners + keybinding → command publish ------------------------ #


def test_banner_text_states() -> None:
    from loom.store import RunState, RunStatus

    assert banner_text(RunState(run_id="r")) == ""
    paused = RunState(run_id="r", status=RunStatus.PAUSED)
    assert "PAUSED" in banner_text(paused)
    awaiting = RunState(run_id="r", awaiting_confirmation=True, confirmation_prompt="Approve x?")
    banner = banner_text(awaiting)
    assert "AWAITING CONFIRMATION" in banner
    assert "Approve x?" in banner
    # Awaiting outranks paused.
    both = RunState(run_id="r", status=RunStatus.PAUSED, awaiting_confirmation=True)
    assert "AWAITING CONFIRMATION" in banner_text(both)


def _cmd_bus() -> object:
    """A Bus backed by fakeredis so keybindings can publish commands headlessly."""
    import fakeredis

    from loom.bus import Bus

    return Bus(client=fakeredis.FakeStrictRedis(decode_responses=True))


async def test_keybindings_publish_commands() -> None:
    from loom.commands import CommandKind, drain_commands

    bus = _cmd_bus()
    app = WatchApp(
        "r-steer",
        _FakeStore(_run_events()),  # type: ignore[arg-type]
        bus,  # type: ignore[arg-type]
        flush_interval=0.01,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        await pilot.press("p")  # pause
        await pilot.press("r")  # resume
        await pilot.press("x")  # interrupt
        await pilot.press("a")  # approve
        await pilot.press("d")  # deny
        await pilot.pause(0.05)

    kinds = [c.kind for _sid, c in drain_commands(bus, "r-steer")]  # type: ignore[arg-type]
    assert kinds == [
        CommandKind.PAUSE,
        CommandKind.RESUME,
        CommandKind.INTERRUPT,
        CommandKind.APPROVE,
        CommandKind.DENY,
    ]


async def test_inject_keybinding_publishes_message() -> None:
    from loom.commands import CommandKind, drain_commands

    bus = _cmd_bus()
    app = WatchApp(
        "r-inj",
        _FakeStore(_run_events()),  # type: ignore[arg-type]
        bus,  # type: ignore[arg-type]
        flush_interval=0.01,
    )
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        await pilot.press("i")  # arm the inject input
        await pilot.pause(0.05)
        for ch in "focus":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause(0.05)

    cmds = [c for _sid, c in drain_commands(bus, "r-inj")]  # type: ignore[arg-type]
    assert [c.kind for c in cmds] == [CommandKind.INJECT]
    assert cmds[0].payload["message"] == "focus"
