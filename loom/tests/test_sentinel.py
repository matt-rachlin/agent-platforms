"""Sentinel — budget kill-switch, stall/error/confirmation alerts, config, CLI.

Everything runs offline: a ``ListSink`` (which satisfies the sentinel's
``RunSource`` protocol exactly like the Postgres ``EventStore``) plus a
fakeredis-backed :class:`~loom.bus.Bus` for the command channel. Alerts go to a
recording notifier — no notify-send / gpuw / labjobs side effects fire.

The two load-bearing proofs:

- **kill-on-budget**: a run over its token/$ ceiling gets EXACTLY ONE
  ``interrupt`` command published onto ``loom:commands:<run_id>`` (asserted by
  draining the real command stream), and that command flows through the normal
  ``Steering``/``CommandHandler`` gate to a terminal ``RunErrored`` — the
  sentinel is just another controller, not a bypass.
- **stall detection**: driven entirely by an injected clock; a stalled run
  alerts once per episode and re-arms on movement.
"""

from __future__ import annotations

import pytest
import typer
from typer.testing import CliRunner

import loom.sentinel as sentinel_mod
from loom.alerts import AlertKind
from loom.commands import CommandKind, Steering, drain_commands
from loom.events import Event, EventType
from loom.sentinel import (
    CONFIG_ENV,
    RunReport,
    Sentinel,
    SentinelConfig,
    budget_violation,
    build_report,
    load_config,
    register,
)
from loom.stats import TokenTally
from loom.store import RunStatus, project
from loom.worker import ListSink


@pytest.fixture
def bus(fake_bus_client: object):  # type: ignore[no-untyped-def]
    from loom.bus import Bus

    return Bus(client=fake_bus_client)  # type: ignore[arg-type]


class RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[AlertKind, str, str]] = []

    def __call__(self, kind: AlertKind, run_id: str, message: str) -> None:
        self.calls.append((kind, run_id, message))

    def kinds(self) -> list[AlertKind]:
        return [k for k, _, _ in self.calls]


class FakeClock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _start(sink: ListSink, run_id: str) -> None:
    sink.append_event(
        Event.new(run_id, EventType.RUN_STARTED, "orchestrator", {"agent": "a", "goal": "g"})
    )


def _llm_request(sink: ListSink, run_id: str, *, chars: int = 400, model: str = "stub") -> None:
    # chars/4 estimated prompt tokens (stats.CHARS_PER_TOKEN)
    sink.append_event(
        Event.new(
            run_id,
            EventType.LLM_REQUESTED,
            "worker:w1",
            {"model": model, "messages": [{"role": "user", "content": "x" * chars}]},
        )
    )


def _last_ts(sink: ListSink) -> float:
    return sink.events[-1].timestamp.timestamp()


# --------------------------------------------------------------------------- #
# Budget enforcement — exactly one interrupt, via the real command channel
# --------------------------------------------------------------------------- #


def test_over_budget_run_gets_exactly_one_interrupt(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-budget"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=400)  # ~100 tokens > ceiling 50

    rec = RecordingNotifier()
    cfg = SentinelConfig(max_tokens=50, stall_timeout_s=None)
    s = Sentinel(sink, bus, cfg, notifier=rec)

    actions = s.poll_once()
    budget_actions = [a for a in actions if a.kind is AlertKind.BUDGET]
    assert len(budget_actions) == 1
    assert budget_actions[0].command_id is not None
    assert "interrupt" in budget_actions[0].message

    # Repeated polls must NOT re-publish (the run hasn't stopped yet — no
    # worker is draining in this test — but the latch holds).
    assert s.poll_once() == []
    assert s.poll_once() == []

    cmds = [c for _, c in drain_commands(bus, run_id)]
    interrupts = [c for c in cmds if c.kind is CommandKind.INTERRUPT]
    assert len(interrupts) == 1
    assert len(cmds) == 1
    assert interrupts[0].source == "controller"
    assert "budget" in str(interrupts[0].payload.get("reason", ""))
    # exactly one budget alert too
    assert rec.kinds() == [AlertKind.BUDGET]


def test_interrupt_flows_through_the_normal_steering_gate(bus) -> None:  # type: ignore[no-untyped-def]
    """Enforcement is JUST a command publish: the worker-side Steering drains it
    through the CommandHandler + policy gate and the run stops with the
    standard terminal ``RunErrored`` fact — auditable like any human interrupt."""
    sink = ListSink()
    run_id = "run-gated"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=400)

    cfg = SentinelConfig(max_tokens=50, stall_timeout_s=None)
    rec = RecordingNotifier()
    s = Sentinel(sink, bus, cfg, notifier=rec)
    s.poll_once()

    steering = Steering.for_run(bus, sink, run_id, poll_interval=0.01)
    steering.drain()
    assert steering.interrupted is True
    state = project(sink.replay(run_id))
    assert state.status is RunStatus.ERRORED
    assert state.error == "interrupted"

    # The next poll folds the terminal fact: an error alert fires (post-attach
    # transition), and no further interrupt is ever published.
    actions = s.poll_once()
    assert [a.kind for a in actions] == [AlertKind.ERROR]
    interrupts = [c for _, c in drain_commands(bus, run_id) if c.kind is CommandKind.INTERRUPT]
    assert len(interrupts) == 1


def test_cost_ceiling_trips_on_response_spend(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-cost"
    _start(sink, run_id)
    # gpt-4o completion: 4000 chars -> ~1000 tokens -> ~$0.01 at $10/1M out
    sink.append_event(
        Event.new(
            run_id,
            EventType.LLM_RESPONDED,
            "worker:w1",
            {"model": "gpt-4o", "text": "y" * 4000},
        )
    )
    cfg = SentinelConfig(max_cost_usd=0.005, stall_timeout_s=None)
    rec = RecordingNotifier()
    s = Sentinel(sink, bus, cfg, notifier=rec)
    actions = s.poll_once()
    assert [a.kind for a in actions] == [AlertKind.BUDGET]
    interrupts = [c for _, c in drain_commands(bus, run_id) if c.kind is CommandKind.INTERRUPT]
    assert len(interrupts) == 1


def test_run_within_budget_is_untouched(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-ok"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=40)  # ~10 tokens, ceiling 1000
    cfg = SentinelConfig(max_tokens=1000, max_cost_usd=100.0, stall_timeout_s=None)
    rec = RecordingNotifier()
    s = Sentinel(sink, bus, cfg, notifier=rec)
    assert s.poll_once() == []
    assert drain_commands(bus, run_id) == []
    assert rec.calls == []


def test_terminal_run_over_budget_is_not_interrupted(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-done"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=4000)
    sink.append_event(Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": "ok"}))
    cfg = SentinelConfig(max_tokens=10, stall_timeout_s=None)
    rec = RecordingNotifier()
    s = Sentinel(sink, bus, cfg, notifier=rec)
    assert s.poll_once() == []
    assert drain_commands(bus, run_id) == []


# --------------------------------------------------------------------------- #
# Stall detection — injected clock, one alert per episode, re-arms on movement
# --------------------------------------------------------------------------- #


def test_stalled_run_alerts_once_and_rearms_on_movement(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-stall"
    _start(sink, run_id)
    started_ts = _last_ts(sink)

    clock = FakeClock(started_ts + 10.0)
    rec = RecordingNotifier()
    cfg = SentinelConfig(stall_timeout_s=60.0)
    s = Sentinel(sink, bus, cfg, notifier=rec, clock=clock)

    assert s.poll_once() == []  # 10s idle < 60s timeout

    clock.t = started_ts + 61.5
    actions = s.poll_once()
    assert [a.kind for a in actions] == [AlertKind.STALL]
    assert run_id == actions[0].run_id
    assert "60" in actions[0].message  # the timeout is named in the alert

    assert s.poll_once() == []  # latched: one alert per stall episode

    # movement re-arms the detector
    sink.append_event(
        Event.new(
            run_id, EventType.MESSAGE_EMITTED, "worker:w1", {"role": "assistant", "text": "hi"}
        )
    )
    moved_ts = _last_ts(sink)
    clock.t = moved_ts + 1.0
    assert s.poll_once() == []  # fresh event folded, not stalled
    clock.t = moved_ts + 61.0
    actions = s.poll_once()
    assert [a.kind for a in actions] == [AlertKind.STALL]
    assert rec.kinds() == [AlertKind.STALL, AlertKind.STALL]
    # stall never publishes a command — it is alert-only
    assert drain_commands(bus, run_id) == []


def test_finished_run_never_stalls(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-fin"
    _start(sink, run_id)
    sink.append_event(Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": "ok"}))
    clock = FakeClock(_last_ts(sink) + 10_000)
    s = Sentinel(
        sink, bus, SentinelConfig(stall_timeout_s=60.0), notifier=RecordingNotifier(), clock=clock
    )
    assert s.poll_once() == []


# --------------------------------------------------------------------------- #
# Confirmation + error alerts
# --------------------------------------------------------------------------- #


def test_pending_confirmation_alerts_once_and_rearms_after_resolve(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-confirm"
    _start(sink, run_id)
    sink.append_event(
        Event.new(
            run_id, EventType.CONFIRMATION_REQUESTED, "worker:w1", {"prompt": "run rm -rf /tmp/x?"}
        )
    )
    rec = RecordingNotifier()
    s = Sentinel(sink, bus, SentinelConfig(stall_timeout_s=None), notifier=rec)

    actions = s.poll_once()  # pending at attach still alerts: human needed NOW
    assert [a.kind for a in actions] == [AlertKind.CONFIRMATION]
    assert "rm -rf /tmp/x" in actions[0].message
    assert s.poll_once() == []  # latched while still pending

    sink.append_event(
        Event.new(run_id, EventType.CONFIRMATION_RESOLVED, "human", {"approved": True, "note": ""})
    )
    assert s.poll_once() == []  # resolved: nothing pending

    sink.append_event(
        Event.new(run_id, EventType.CONFIRMATION_REQUESTED, "worker:w1", {"prompt": "again?"})
    )
    actions = s.poll_once()
    assert [a.kind for a in actions] == [AlertKind.CONFIRMATION]
    assert rec.kinds() == [AlertKind.CONFIRMATION, AlertKind.CONFIRMATION]


def test_error_alerts_only_for_post_attach_transitions(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    dead = "run-dead"
    _start(sink, dead)
    sink.append_event(Event.new(dead, EventType.RUN_ERRORED, "worker:w1", {"error": "old boom"}))

    rec = RecordingNotifier()
    s = Sentinel(sink, bus, SentinelConfig(stall_timeout_s=None), notifier=rec)
    assert s.poll_once() == []  # already-dead at attach: not news

    live = "run-live"
    _start(sink, live)
    assert s.poll_once() == []  # attach while healthy
    sink.append_event(Event.new(live, EventType.RUN_ERRORED, "worker:w1", {"error": "fresh boom"}))
    actions = s.poll_once()
    assert [(a.kind, a.run_id) for a in actions] == [(AlertKind.ERROR, live)]
    assert "fresh boom" in actions[0].message


def test_poll_discovers_runs_via_list_runs(bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    _start(sink, "run-a")
    _llm_request(sink, "run-a", chars=4000)  # over
    _start(sink, "run-b")
    _llm_request(sink, "run-b", chars=4)  # under
    s = Sentinel(
        sink,
        bus,
        SentinelConfig(max_tokens=100, stall_timeout_s=None),
        notifier=RecordingNotifier(),
    )
    actions = s.poll_once()
    assert [(a.kind, a.run_id) for a in actions] == [(AlertKind.BUDGET, "run-a")]
    assert len(drain_commands(bus, "run-a")) == 1
    assert drain_commands(bus, "run-b") == []


# --------------------------------------------------------------------------- #
# Config loading — the yaml shape
# --------------------------------------------------------------------------- #


def test_load_config_full_shape(tmp_path) -> None:  # type: ignore[no-untyped-def]
    p = tmp_path / "sentinel.yaml"
    p.write_text(
        """
# loom sentinel thresholds
max_tokens: 200000
max_cost_usd: 5.0
stall_timeout_s: 120   # two minutes
poll_interval_s: 1.5
discover_limit: 10
channels:
  - stdout
  - notify-send
  - voice
"""
    )
    cfg = load_config(p)
    assert cfg == SentinelConfig(
        max_tokens=200000,
        max_cost_usd=5.0,
        stall_timeout_s=120.0,
        poll_interval_s=1.5,
        discover_limit=10,
        channels=("stdout", "notify-send", "voice"),
    )


def test_load_config_inline_list_and_disabled_ceilings(tmp_path) -> None:  # type: ignore[no-untyped-def]
    p = tmp_path / "sentinel.yaml"
    p.write_text("max_tokens: 0\nstall_timeout_s: null\nchannels: [voice, labjobs]\n")
    cfg = load_config(p)
    assert cfg.max_tokens is None  # 0 = disabled
    assert cfg.stall_timeout_s is None  # null = disabled
    assert cfg.max_cost_usd is None  # absent = disabled
    assert cfg.channels == ("voice", "labjobs")


def test_load_config_missing_file_is_defaults(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = load_config(tmp_path / "nope.yaml")
    assert cfg == SentinelConfig()
    assert cfg.stall_timeout_s == 300.0
    assert cfg.channels == ("stdout",)


def test_load_config_env_override(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    p = tmp_path / "alt.yaml"
    p.write_text("max_tokens: 77\n")
    monkeypatch.setenv(CONFIG_ENV, str(p))
    assert load_config().max_tokens == 77


def test_budget_violation_reasons() -> None:
    cfg = SentinelConfig(max_tokens=100, max_cost_usd=1.0)
    t = TokenTally(tokens_in=150)
    reason = budget_violation(t, cfg)
    assert reason is not None
    assert "150" in reason
    assert budget_violation(TokenTally(tokens_in=10), cfg) is None
    over_cost = TokenTally(cost_usd=2.0)
    reason = budget_violation(over_cost, cfg)
    assert reason is not None
    assert "$" in reason


# --------------------------------------------------------------------------- #
# One-shot report + CLI
# --------------------------------------------------------------------------- #


def test_build_report_over_budget_and_stalled() -> None:
    sink = ListSink()
    run_id = "run-report"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=400)
    clock = FakeClock(_last_ts(sink) + 500.0)
    cfg = SentinelConfig(max_tokens=50, stall_timeout_s=300.0)
    report = build_report(sink, run_id, cfg, clock=clock)
    assert isinstance(report, RunReport)
    assert report.status == "running"
    assert report.total_tokens == 100
    assert report.over_budget is True
    assert report.stalled is True
    assert report.seconds_since_last_event is not None
    assert report.seconds_since_last_event == pytest.approx(500.0, abs=1.0)


def test_build_report_none_for_unknown_run() -> None:
    assert build_report(ListSink(), "run-ghost", SentinelConfig()) is None


def _cli_app(monkeypatch, sink: ListSink, bus) -> typer.Typer:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(sentinel_mod, "_open_bus", lambda: bus)
    monkeypatch.setattr(sentinel_mod, "_open_store", lambda _bus: sink)
    app = typer.Typer()
    register(app)
    return app


def test_cli_check_reports_and_exits_nonzero_when_over_budget(tmp_path, monkeypatch, bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-cli"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=400)
    cfgfile = tmp_path / "s.yaml"
    cfgfile.write_text("max_tokens: 50\nstall_timeout_s: null\n")

    app = _cli_app(monkeypatch, sink, bus)
    result = CliRunner().invoke(app, ["sentinel", "check", run_id, "--config", str(cfgfile)])
    assert result.exit_code == 1
    assert "OVER" in result.output
    assert "~100" in result.output


def test_cli_check_ok_run_exits_zero(tmp_path, monkeypatch, bus) -> None:  # type: ignore[no-untyped-def]
    sink = ListSink()
    run_id = "run-cli-ok"
    _start(sink, run_id)
    sink.append_event(Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": "ok"}))
    app = _cli_app(monkeypatch, sink, bus)
    # missing config file → defaults (no ceilings)
    result = CliRunner().invoke(
        app, ["sentinel", "check", run_id, "--config", str(tmp_path / "none.yaml")]
    )
    assert result.exit_code == 0
    assert "within" in result.output


def test_cli_check_unknown_run_exits_two(tmp_path, monkeypatch, bus) -> None:  # type: ignore[no-untyped-def]
    app = _cli_app(monkeypatch, ListSink(), bus)
    result = CliRunner().invoke(
        app, ["sentinel", "check", "run-ghost", "--config", str(tmp_path / "none.yaml")]
    )
    assert result.exit_code == 2


def test_cli_run_daemon_polls_and_enforces(tmp_path, monkeypatch, bus) -> None:  # type: ignore[no-untyped-def]
    """One daemon iteration end-to-end: poll → interrupt published → clean stop.

    ``time.sleep`` is patched to raise KeyboardInterrupt so the foreground loop
    runs exactly one poll and exits via its normal Ctrl-C path.
    """
    sink = ListSink()
    run_id = "run-daemon"
    _start(sink, run_id)
    _llm_request(sink, run_id, chars=400)
    cfgfile = tmp_path / "s.yaml"
    cfgfile.write_text("max_tokens: 50\nstall_timeout_s: null\nchannels: [log]\n")

    def _interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(sentinel_mod.time, "sleep", _interrupt)
    app = _cli_app(monkeypatch, sink, bus)
    result = CliRunner().invoke(app, ["sentinel", "run", "--config", str(cfgfile)])
    assert result.exit_code == 0
    assert "stopped" in result.output
    assert "budget" in result.output
    interrupts = [c for _, c in drain_commands(bus, run_id) if c.kind is CommandKind.INTERRUPT]
    assert len(interrupts) == 1
