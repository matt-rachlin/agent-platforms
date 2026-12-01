"""Loom sentinel — the autonomic layer over interactive runs.

Control was entirely reactive-human before this module: a confirmation-gated
run blocks silently until someone notices, and an interactive run has no spend
ceiling. The sentinel closes both gaps with a small poll daemon that

1. **discovers** active runs via ``store.list_runs`` (the same index the
   dashboard uses),
2. **folds** each run's event log incrementally — a :class:`~loom.stats.TokenTally`
   plus the coarse :class:`~loom.store.RunState` projection, per run, advancing
   by ``seq`` so each event is folded exactly once,
3. **enforces** the configured budgets by publishing an ``interrupt`` command
   onto ``loom:commands:<run_id>`` — kill-on-budget goes through the *normal*
   :class:`~loom.commands.CommandHandler` + policy gate, exactly like a human
   pressing ``x``, so it is auditable (the command → ``RunErrored`` fact chain)
   and policy-governable (a policy can deny the sentinel like any controller),
4. **alerts** (via :mod:`loom.alerts`) on the four attention-worthy conditions:
   budget trip, stall (no event for longer than the stall timeout), a
   ``RunErrored`` fact, and a pending ``ConfirmationRequested`` (a human is
   needed NOW).

Thresholds come from ``~/.config/loom/sentinel.yaml`` (override with
``$LOOM_SENTINEL_CONFIG`` or ``--config``)::

    max_tokens: 200000       # per-run total-token ceiling (estimate; null/0 = off)
    max_cost_usd: 5.0        # per-run $ ceiling (estimate; null/0 = off)
    stall_timeout_s: 300     # seconds since last event => stalled (null/0 = off)
    poll_interval_s: 5.0     # daemon poll cadence
    discover_limit: 50       # how many recent runs to watch
    channels: [stdout, notify_send, voice, labjobs]   # see loom.alerts

The file is parsed with a deliberately tiny flat-YAML reader (scalars +
one list, comments) so loom takes no new dependency; the config above is the
full supported shape.

Alert-vs-enforce semantics, precisely:

- **budget** — tripped when the folded tally exceeds either ceiling while the
  run is still active (running/paused). Exactly one interrupt command is
  published per run (re-published only if the bus was down for the first
  attempt); exactly one budget alert fires.
- **stall** — active runs only; one alert per stall episode (a new event
  re-arms the detector). Purely an alert — a stalled run may be mid-tool-call.
- **error** — fires for ``RunErrored`` facts observed *after* the sentinel
  attached to the run (attaching to a long-dead errored run is not news).
- **confirmation** — state-based, not edge-based: a run awaiting confirmation
  alerts once (even if the request predates the sentinel), and re-arms when
  the confirmation resolves.

CLI (mounted by ``cli.py`` calling :func:`register`):

- ``loom sentinel run [--config path]`` — the foreground daemon.
- ``loom sentinel check <run_id> [--config path]`` — one-shot budget/stall
  report; exits 1 when the run is over budget or stalled (script-friendly).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import typer

from loom.alerts import AlertKind, Notifier
from loom.bus import Bus
from loom.commands import Command, CommandKind, publish_command
from loom.events import Event, EventType
from loom.stats import TokenTally
from loom.store import RunState, RunStatus, RunSummary, apply_event

logger = logging.getLogger("loom.sentinel")

CONFIG_ENV = "LOOM_SENTINEL_CONFIG"

#: Statuses the sentinel considers "still spending / still steerable".
_ACTIVE_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.PAUSED})


class RunSource(Protocol):
    """What the sentinel needs from a store: the run index + per-run replay.

    :class:`loom.store.EventStore` satisfies it against Postgres;
    :class:`loom.worker.ListSink` satisfies it in-memory, so every sentinel
    test runs the identical code path offline.
    """

    def list_runs(self, limit: int = 20) -> list[RunSummary]: ...

    def replay(self, run_id: str) -> list[Event]: ...


# --------------------------------------------------------------------------- #
# Config — ~/.config/loom/sentinel.yaml
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SentinelConfig:
    """Thresholds + channels. ``None`` disables the corresponding check."""

    max_tokens: int | None = None
    max_cost_usd: float | None = None
    stall_timeout_s: float | None = 300.0
    poll_interval_s: float = 5.0
    discover_limit: int = 50
    channels: tuple[str, ...] = ("stdout",)


_KNOWN_KEYS = frozenset(
    {
        "max_tokens",
        "max_cost_usd",
        "stall_timeout_s",
        "poll_interval_s",
        "discover_limit",
        "channels",
    }
)


def _coerce_scalar(raw: str) -> Any:
    s = raw.strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    low = s.lower()
    if low in {"", "null", "none", "~"}:
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def parse_config_text(text: str) -> dict[str, Any]:
    """Parse the sentinel config's flat YAML subset into a plain dict.

    Supported: ``key: scalar`` lines, one level of block lists (``- item``),
    inline lists (``[a, b]``), quotes, and ``#`` comments. That is the entire
    documented config shape — no new dependency for one small file.
    """
    data: dict[str, Any] = {}
    current_list: str | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        body = line.split("#", 1)[0].rstrip()
        if not body.strip():
            continue
        stripped = body.strip()
        if stripped.startswith("- ") or stripped == "-":
            if current_list is None:
                raise ValueError(f"sentinel config line {lineno}: list item outside a list")
            data[current_list].append(_coerce_scalar(stripped.removeprefix("-")))
            continue
        if ":" not in stripped:
            raise ValueError(f"sentinel config line {lineno}: expected 'key: value', got {line!r}")
        key, _, value = stripped.partition(":")
        key, value = key.strip(), value.strip()
        if not value:
            data[key] = []
            current_list = key
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            data[key] = [_coerce_scalar(v) for v in inner.split(",")] if inner else []
            current_list = None
        else:
            data[key] = _coerce_scalar(value)
            current_list = None
    return data


def _ceiling_int(value: Any) -> int | None:
    """A positive int ceiling, or ``None`` (null/0/negative/bool = disabled)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float) and value > 0:
        return int(value)
    return None


def _ceiling_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float) and value > 0:
        return float(value)
    return None


def default_config_path() -> Path:
    """``$LOOM_SENTINEL_CONFIG`` if set, else ``~/.config/loom/sentinel.yaml``."""
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env).expanduser()
    return Path("~/.config/loom/sentinel.yaml").expanduser()


def load_config(path: Path | None = None) -> SentinelConfig:
    """Load :class:`SentinelConfig` from ``path`` (default: :func:`default_config_path`).

    A missing file yields the defaults (no ceilings, 300 s stall timeout,
    stdout alerts) — the sentinel is safe to start before any config exists.
    Unknown keys are warned about and ignored (forward-compatible).
    """
    p = path if path is not None else default_config_path()
    if not p.exists():
        return SentinelConfig()
    data = parse_config_text(p.read_text())
    for key in sorted(set(data) - _KNOWN_KEYS):
        logger.warning("sentinel config %s: ignoring unknown key %r", p, key)

    defaults = SentinelConfig()
    stall = (
        _ceiling_float(data["stall_timeout_s"])
        if "stall_timeout_s" in data
        else defaults.stall_timeout_s
    )
    poll = _ceiling_float(data.get("poll_interval_s")) or defaults.poll_interval_s
    limit = _ceiling_int(data.get("discover_limit")) or defaults.discover_limit
    raw_channels = data.get("channels")
    channels = (
        tuple(str(c) for c in raw_channels if c is not None)
        if isinstance(raw_channels, list) and raw_channels
        else defaults.channels
    )
    return SentinelConfig(
        max_tokens=_ceiling_int(data.get("max_tokens")),
        max_cost_usd=_ceiling_float(data.get("max_cost_usd")),
        stall_timeout_s=stall,
        poll_interval_s=poll,
        discover_limit=limit,
        channels=channels,
    )


def budget_violation(tally: TokenTally, config: SentinelConfig) -> str | None:
    """Human-readable reason the tally trips a ceiling, or ``None`` if within."""
    if config.max_tokens is not None and tally.total_tokens > config.max_tokens:
        return f"~{tally.total_tokens} tokens > ceiling {config.max_tokens}"
    if config.max_cost_usd is not None and tally.cost_usd > config.max_cost_usd:
        return f"~${tally.cost_usd:.4f} > ceiling ${config.max_cost_usd:.4f}"
    return None


# --------------------------------------------------------------------------- #
# The sentinel — discover → fold → enforce → alert
# --------------------------------------------------------------------------- #


@dataclass
class RunWatch:
    """Per-run incremental fold state (tally + projection + latch flags)."""

    run_id: str
    state: RunState
    tally: TokenTally = field(default_factory=TokenTally)
    last_event_ts: float | None = None
    interrupted: bool = False  # a budget interrupt was successfully published
    budget_alerted: bool = False
    stall_alerted: bool = False
    confirmation_alerted: bool = False
    attached: bool = False  # first fold done (pre-attach history is not news)


@dataclass(frozen=True)
class SentinelAction:
    """One thing the sentinel did on a poll — an alert, plus the interrupt id
    when the action enforced a budget (``command_id`` of the published command)."""

    kind: AlertKind
    run_id: str
    message: str
    command_id: str | None = None


class Sentinel:
    """The autonomic supervisor. Pure fold + two injected effects.

    Effects are (a) ``publish_command`` on the shared bus — enforcement is JUST
    publishing an ``interrupt``, the run stops via the normal handler/policy
    gate — and (b) ``notifier(kind, run_id, message)`` — default
    :class:`loom.alerts.Notifier` over the configured channels. ``clock`` is
    injectable (wall-clock seconds) so stall detection is testable without
    sleeping.
    """

    def __init__(
        self,
        store: RunSource,
        bus: Bus,
        config: SentinelConfig | None = None,
        *,
        notifier: Callable[[AlertKind, str, str], object] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.bus = bus
        self.config = config if config is not None else SentinelConfig()
        self.notifier: Callable[[AlertKind, str, str], object] = (
            notifier if notifier is not None else Notifier(self.config.channels)
        )
        self.clock = clock
        self.watches: dict[str, RunWatch] = {}

    # -- polling ------------------------------------------------------------ #

    def poll_once(self) -> list[SentinelAction]:
        """One supervision pass over the ``discover_limit`` most recent runs."""
        actions: list[SentinelAction] = []
        for summary in self.store.list_runs(self.config.discover_limit):
            actions.extend(self.check_run(summary.run_id))
        return actions

    def check_run(self, run_id: str) -> list[SentinelAction]:
        """Fold a run's new events and enforce/alert. Idempotent per event."""
        watch = self.watches.get(run_id)
        if watch is None:
            watch = RunWatch(run_id=run_id, state=RunState(run_id=run_id))
            self.watches[run_id] = watch
        first = not watch.attached

        newly_errored = False
        new_events = [e for e in self.store.replay(run_id) if e.seq > watch.state.last_seq]
        for ev in new_events:
            apply_event(watch.state, ev)
            watch.tally.add(ev)
            if ev.type is EventType.RUN_ERRORED:
                newly_errored = True
        if new_events:
            watch.last_event_ts = new_events[-1].timestamp.timestamp()
            watch.stall_alerted = False  # movement re-arms the stall detector
        watch.attached = True

        state = watch.state
        active = state.status in _ACTIVE_STATUSES
        actions: list[SentinelAction] = []

        # RunErrored — edge-based, post-attach only (old corpses are not news).
        if newly_errored and not first:
            actions.append(
                self._alert(AlertKind.ERROR, run_id, f"run errored: {state.error or 'unknown'}")
            )

        # Pending confirmation — state-based: a human is needed NOW.
        if state.awaiting_confirmation and not watch.confirmation_alerted:
            watch.confirmation_alerted = True
            prompt = state.confirmation_prompt or "(no prompt)"
            actions.append(
                self._alert(AlertKind.CONFIRMATION, run_id, f"awaiting confirmation: {prompt}")
            )
        if not state.awaiting_confirmation:
            watch.confirmation_alerted = False  # re-arm for the next request

        # Budget — enforce (exactly one interrupt) + alert (exactly once).
        reason = budget_violation(watch.tally, self.config)
        if active and reason is not None and not watch.interrupted:
            command_id = self._publish_interrupt(watch, reason)
            if not watch.budget_alerted:
                watch.budget_alerted = True
                actions.append(
                    self._alert(
                        AlertKind.BUDGET,
                        run_id,
                        f"budget tripped ({reason}) — interrupt published",
                        command_id=command_id,
                    )
                )

        # Stall — active runs with a configured timeout, once per episode.
        timeout = self.config.stall_timeout_s
        if (
            active
            and timeout is not None
            and watch.last_event_ts is not None
            and not watch.stall_alerted
        ):
            idle = self.clock() - watch.last_event_ts
            if idle > timeout:
                watch.stall_alerted = True
                actions.append(
                    self._alert(
                        AlertKind.STALL,
                        run_id,
                        f"no event for {idle:.0f}s (stall timeout {timeout:.0f}s)",
                    )
                )
        return actions

    # -- effects ------------------------------------------------------------ #

    def _publish_interrupt(self, watch: RunWatch, reason: str) -> str | None:
        """Kill-on-budget via the normal steering path: publish one ``interrupt``.

        The command flows through the same :class:`~loom.commands.CommandHandler`
        + policy gate as a human's — the handler appends the terminal
        ``RunErrored`` fact (or a ``CommandRejected`` audit fact if policy says
        no). The ``interrupted`` latch is set only on a *successful* publish, so
        a bus outage retries next poll instead of silently dropping enforcement.
        """
        cmd = Command.new(
            watch.run_id,
            CommandKind.INTERRUPT,
            source="controller",
            payload={"reason": f"loom-sentinel budget: {reason}"},
        )
        stream_id = publish_command(self.bus, cmd)
        if stream_id is None:
            logger.warning("bus down — interrupt for %s not published, will retry", watch.run_id)
            return None
        watch.interrupted = True
        logger.info("published interrupt %s for %s (%s)", cmd.id, watch.run_id, reason)
        return cmd.id

    def _alert(
        self, kind: AlertKind, run_id: str, message: str, *, command_id: str | None = None
    ) -> SentinelAction:
        try:
            self.notifier(kind, run_id, message)
        except Exception:  # a notifier must never crash supervision
            logger.warning("notifier failed for %s %s", kind, run_id, exc_info=True)
        return SentinelAction(kind=kind, run_id=run_id, message=message, command_id=command_id)


# --------------------------------------------------------------------------- #
# One-shot report — `loom sentinel check <run_id>`
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RunReport:
    """A one-shot budget/stall snapshot of a single run."""

    run_id: str
    status: str
    total_tokens: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    requests: int
    responses: int
    cached_responses: int
    awaiting_confirmation: bool
    seconds_since_last_event: float | None
    budget_reason: str | None  # None = within budget
    stalled: bool

    @property
    def over_budget(self) -> bool:
        return self.budget_reason is not None


def build_report(
    store: RunSource,
    run_id: str,
    config: SentinelConfig,
    *,
    clock: Callable[[], float] = time.time,
) -> RunReport | None:
    """Fold ``run_id``'s full log into a :class:`RunReport` (``None`` if no events)."""
    events = store.replay(run_id)
    if not events:
        return None
    state = RunState(run_id=run_id)
    tally = TokenTally()
    for ev in events:
        apply_event(state, ev)
        tally.add(ev)
    idle = max(0.0, clock() - events[-1].timestamp.timestamp())
    timeout = config.stall_timeout_s
    stalled = state.status in _ACTIVE_STATUSES and timeout is not None and idle > timeout
    return RunReport(
        run_id=run_id,
        status=state.status.value,
        total_tokens=tally.total_tokens,
        tokens_in=tally.tokens_in,
        tokens_out=tally.tokens_out,
        cost_usd=tally.cost_usd,
        requests=tally.requests,
        responses=tally.responses,
        cached_responses=tally.cached_responses,
        awaiting_confirmation=state.awaiting_confirmation,
        seconds_since_last_event=idle,
        budget_reason=budget_violation(tally, config),
        stalled=stalled,
    )


# --------------------------------------------------------------------------- #
# CLI — `loom sentinel run` / `loom sentinel check` (wired via register(app))
# --------------------------------------------------------------------------- #


def _open_store(bus: Bus) -> RunSource:
    """Build the production store (seam — tests monkeypatch this)."""
    from loom.store import EventStore

    store = EventStore(bus=bus)
    store.ensure_schema()
    return store


def _open_bus() -> Bus:
    """Build the production bus (seam — tests monkeypatch this)."""
    return Bus()


def register(app: typer.Typer) -> None:
    """Attach the ``loom sentinel`` sub-commands to ``app`` (call from cli.py)."""
    sentinel_app = typer.Typer(
        no_args_is_help=True,
        help="Autonomic supervisor: budget kill, stall/error/confirmation alerts.",
    )

    @sentinel_app.command("run")
    def run_daemon(
        config: str = typer.Option(
            "",
            "--config",
            "-c",
            help=f"Config path (default: ${CONFIG_ENV} or ~/.config/loom/sentinel.yaml).",
        ),
    ) -> None:
        """Foreground daemon: discover runs, enforce budgets, fire alerts."""
        from loom.job import Job

        cfg = load_config(Path(config).expanduser() if config else None)
        bus = _open_bus()
        store = _open_store(bus)
        sentinel = Sentinel(store, bus, cfg)
        ceilings = (
            f"tokens<={cfg.max_tokens if cfg.max_tokens is not None else 'off'}  "
            f"cost<=${cfg.max_cost_usd if cfg.max_cost_usd is not None else 'off'}  "
            f"stall>{cfg.stall_timeout_s if cfg.stall_timeout_s is not None else 'off'}s"
        )
        typer.echo(
            f"loom sentinel  poll={cfg.poll_interval_s}s  {ceilings}  "
            f"channels={','.join(cfg.channels)}  bus={'up' if bus.enabled else 'DOWN'}"
        )
        with Job("loom sentinel") as job:
            bar = job.bar("polls", total=1_000_000)
            polls = 0
            try:
                while True:
                    actions = sentinel.poll_once()
                    polls += 1
                    bar.update(polls, message=f"{len(sentinel.watches)} runs watched")
                    for a in actions:
                        suffix = f"  (interrupt {a.command_id})" if a.command_id else ""
                        typer.echo(f"{a.kind.value:12} {a.run_id}  {a.message}{suffix}")
                    time.sleep(cfg.poll_interval_s)
            except KeyboardInterrupt:
                typer.echo("\nstopped")

    @sentinel_app.command("check")
    def check(
        run_id: str = typer.Argument(..., help="Run to report budget/stall status for."),
        config: str = typer.Option(
            "",
            "--config",
            "-c",
            help=f"Config path (default: ${CONFIG_ENV} or ~/.config/loom/sentinel.yaml).",
        ),
    ) -> None:
        """One-shot budget/stall report. Exits 1 if over budget or stalled."""
        cfg = load_config(Path(config).expanduser() if config else None)
        store = _open_store(_open_bus())
        report = build_report(store, run_id, cfg)
        if report is None:
            typer.echo(f"no events for run {run_id!r}", err=True)
            raise typer.Exit(code=2)
        idle = report.seconds_since_last_event
        typer.echo(f"run        = {report.run_id}")
        typer.echo(f"status     = {report.status}")
        typer.echo(
            f"tokens     = ~{report.total_tokens} (in={report.tokens_in} out={report.tokens_out})"
            + (f"  ceiling={cfg.max_tokens}" if cfg.max_tokens is not None else "")
        )
        typer.echo(
            f"cost       = ~${report.cost_usd:.4f}"
            + (f"  ceiling=${cfg.max_cost_usd:.4f}" if cfg.max_cost_usd is not None else "")
        )
        typer.echo(
            f"llm        = {report.requests} requests / {report.responses} responses "
            f"({report.cached_responses} cached)"
        )
        typer.echo(f"idle       = {idle:.0f}s since last event" if idle is not None else "idle = ?")
        typer.echo(
            f"confirm    = {'PENDING — human needed' if report.awaiting_confirmation else 'none pending'}"
        )
        typer.echo(
            f"budget     = {'OVER: ' + report.budget_reason if report.budget_reason else 'within'}"
        )
        typer.echo(f"stalled    = {'YES' if report.stalled else 'no'}")
        if report.over_budget or report.stalled:
            raise typer.Exit(code=1)

    app.add_typer(sentinel_app, name="sentinel")
