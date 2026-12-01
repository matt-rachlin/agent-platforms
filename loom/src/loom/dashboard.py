"""Loom control-plane dashboard — watch and steer ALL runs from one screen.

Where :mod:`loom.tui` (``loom watch <run_id>``) is a single-run view, this is
the *control plane* the platform vision names (context-package §5): the k9s/
kubectl split, not a chat window. One human supervises every live Loom agent,
sees the whole run/agent tree, and steers any of them through the SAME command
channel Slice 2/3 use — steering is a command, never a direct state mutation.

Layout (§5's recommended IA)::

    ┌ run/agent tree ┐┌──── focused run stream ────┐┌ run meters ┐
    │ ◐ run-A  goal  ││ ts [src] TYPE summary       ││ status …   │
    │   └ worker:a   ││ …                           ││ turns …    │
    │ ● run-B  goal  │└────────────────────────────┘│ tokens …   │
    │ ✓ run-C  goal  │┌──── global activity ───────┐│ banner …   │
    │ ✗ run-D  goal  ││ ts [run/src] TYPE summary   ││ roll-up …  │
    └────────────────┘└────────────────────────────┘└────────────┘
    [footer: inject input + keybind hints]

The load-bearing concurrency rules (§5 — the difference between smooth at 10
agents and a choked UI):

- **Decoupled event model / widgets.** Each run owns a bounded ring buffer
  (:class:`RunModel.ring`, a ``deque``). Only the SELECTED run's events are
  written to the center stream ``RichLog``; every other run's events accumulate
  in its ring and *re-hydrate* the stream on selection switch.
- **One Textual thread worker per watched run** for its bus subscription
  (replay backfill → poll-tail). The subscriber never touches a widget — it
  marshals every event to the UI thread via :meth:`post_message`.
- **Per-frame coalesced flush.** A single ``set_interval(~0.03)`` drains all
  rings → one coalesced ``write`` per visible pane per frame. Never one write
  per event/token.
- **Bounded everything.** ``max_lines`` on every ``RichLog``; the global
  activity stream is a *sampled interleave* (one line per event) in a bounded
  ``deque`` — lossy for the firehose (ephemera), never for the focused stream.
- The per-run dedup reuses :func:`loom.tui.dedup_merge`'s rule (drop any ``seq``
  not strictly greater than the max seen) applied incrementally as events land.

Steering (identical to Slice 2, targeting the SELECTED run): ``p`` pause,
``r`` resume, ``i`` inject, ``x`` interrupt, ``a``/``d`` approve/deny, ``enter``/
``space`` attach (live-follow) the highlighted run, ``f`` follow-mode on the
activity stream, ``j``/``k`` / arrows navigate the tree, ``n`` launch a stub run.
Every steering key **publishes a command** onto ``loom:commands:<run_id>`` — it
cannot bypass the confirmation/authz gates (there is no second write path).
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.message import Message
from textual.widgets import Footer, Header, Input, RichLog, Static, Tree
from textual.worker import get_current_worker

from loom.commands import Command, CommandKind, publish_command
from loom.events import Event, EventType
from loom.stats import TokenTally, activity_buckets, sparkline
from loom.store import RunState, RunStatus, apply_event
from loom.tui import _clip, event_line, event_summary, event_type_style, source_style

if TYPE_CHECKING:
    from textual.widgets.tree import TreeNode

    from loom.bus import Bus
    from loom.store import EventStore, RunSummary

# --------------------------------------------------------------------------- #
# Data layer — pure, headless-testable
# --------------------------------------------------------------------------- #

#: Tree/meters ordering priority — the runs that need the human come first
#: (context-package §5: "attention is the scarce resource"). Lower sorts first.
_STATUS_PRIORITY: dict[str, int] = {
    "awaiting": 0,  # blocked on a confirmation — most urgent
    "paused": 1,
    "running": 2,
    "idle": 3,
    "errored": 4,
    "finished": 5,
}

#: Glyph + Rich style per coarse run status (context-package §5 status glyphs).
_STATUS_GLYPH: dict[str, tuple[str, str]] = {
    "awaiting": ("◐", "bold yellow"),
    "paused": ("‖", "bold cyan"),
    "running": ("●", "bold green"),
    "errored": ("✗", "bold red"),
    "finished": ("✓", "green"),
    "idle": ("○", "dim"),
}

#: Per-run color palette for the activity stream / tree tags. Self-chosen (no
#: dataviz spec was supplied for this TUI); distinct hues that read on a dark
#: terminal, cycled by a stable hash of the run id so a run keeps its color.
_RUN_PALETTE: tuple[str, ...] = (
    "cyan",
    "magenta",
    "green",
    "yellow",
    "blue",
    "bright_cyan",
    "bright_magenta",
    "bright_green",
    "bright_yellow",
    "bright_blue",
)


def status_label(status: RunStatus, awaiting: bool) -> str:
    """Coarse status label used for glyphs/ordering (awaiting outranks paused)."""
    if awaiting:
        return "awaiting"
    return status.value


def status_glyph(status: RunStatus, awaiting: bool) -> tuple[str, str]:
    """``(glyph, style)`` for a run's coarse status."""
    return _STATUS_GLYPH.get(status_label(status, awaiting), ("○", "dim"))


def run_priority(status: RunStatus, awaiting: bool) -> int:
    """Sort priority for a run (awaiting/running first, finished last)."""
    return _STATUS_PRIORITY.get(status_label(status, awaiting), 3)


def run_color(run_id: str) -> str:
    """A stable palette color for ``run_id`` (deterministic across processes)."""
    return _RUN_PALETTE[sum(run_id.encode()) % len(_RUN_PALETTE)]


def estimate_tokens(ev: Event) -> int:
    """A coarse token estimate for an LLM event (≈4 chars/token).

    No usage field is on the event yet, so this sums the character length of an
    ``LLMRequested``'s messages / an ``LLMResponded``'s text and divides by four.
    An estimate, surfaced as ``~tokens`` in the meters — not a billing figure.
    (The richer per-direction/cost accounting lives in :mod:`loom.stats`.)
    """
    if ev.type is EventType.LLM_REQUESTED:
        chars = sum(len(str(m.get("content", ""))) for m in ev.payload.get("messages", []))
        return chars // 4
    if ev.type is EventType.LLM_RESPONDED:
        return len(str(ev.payload.get("text", ""))) // 4
    return 0


@dataclass
class RunModel:
    """Per-run live model: a bounded ring + an incremental projection.

    Decouples the event model from the widgets (context-package §5). Events land
    here (off the UI's hot path) via :meth:`ingest`; the app's per-frame flush
    reads :attr:`ring` for the selected run and :attr:`state` for the meters.
    Nothing here touches a widget — it is pure data, unit-testable headless.

    Beyond the projection it keeps the observability accumulators: a
    :class:`loom.stats.TokenTally` (per-direction tokens + estimated cost), a
    bounded timestamp trail for the activity sparkline, the current model (from
    ``LLMRequested``/``ModelChanged``), fork provenance (``RunForked``), and a
    ``CommandRejected`` audit counter.
    """

    run_id: str
    ring_size: int = 2000
    state: RunState = field(init=False)
    ring: deque[Event] = field(init=False)
    last_seq: int = -1
    turns: int = 0
    agents: dict[str, None] = field(default_factory=dict)  # ordered set of sources
    updated_at: float = 0.0
    tally: TokenTally = field(default_factory=TokenTally)
    event_times: deque[float] = field(init=False)
    model: str = ""
    forked_from: str = ""
    rejected_commands: int = 0

    def __post_init__(self) -> None:
        self.state = RunState(run_id=self.run_id)
        self.ring = deque(maxlen=self.ring_size)
        self.event_times = deque(maxlen=1024)

    @property
    def tokens(self) -> int:
        """Total estimated tokens (in + out) — the coarse meters/tree figure."""
        return self.tally.total_tokens

    def ingest(self, ev: Event) -> bool:
        """Fold ``ev`` in if new. Returns ``True`` when accepted, ``False`` if a dup.

        The per-run form of :func:`loom.tui.dedup_merge`'s contract: ``seq`` is
        gap-free and monotonic, so an event whose ``seq`` is not strictly greater
        than the max already seen is a backfill/tail overlap and is dropped. Kept
        events fold into the incremental projection, the ring buffer, and the
        observability accumulators (tally / timeline / provenance / audit).
        """
        if ev.seq <= self.last_seq:
            return False
        self.last_seq = ev.seq
        apply_event(self.state, ev)
        self.ring.append(ev)
        if ev.type is EventType.LLM_REQUESTED:
            self.turns += 1
            self.model = str(ev.payload.get("model", "")) or self.model
        elif ev.type is EventType.MODEL_CHANGED:
            self.model = str(ev.payload.get("new_model", "")) or self.model
        elif ev.type is EventType.RUN_FORKED:
            self.forked_from = str(ev.payload.get("parent_run_id", ""))
        elif ev.type is EventType.COMMAND_REJECTED:
            self.rejected_commands += 1
        self.tally.add(ev)
        if ev.source.startswith("worker:"):
            self.agents.setdefault(ev.source, None)
        self.updated_at = ev.timestamp.timestamp()
        self.event_times.append(self.updated_at)
        return True

    def priority(self) -> int:
        return run_priority(self.state.status, self.state.awaiting_confirmation)

    def sort_key(self) -> tuple[int, float]:
        """(priority asc, recency desc) — needs-attention + most-recent first."""
        return (self.priority(), -self.updated_at)


def order_runs(models: dict[str, RunModel]) -> list[str]:
    """Run ids sorted awaiting/running-first, then most-recently-active."""
    return sorted(models, key=lambda rid: models[rid].sort_key())


@dataclass(frozen=True)
class RollUp:
    """Global roll-up across all runs — counts by status + tokens/cost/audit."""

    total: int = 0
    running: int = 0
    awaiting: int = 0
    paused: int = 0
    finished: int = 0
    errored: int = 0
    idle: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    rejected_commands: int = 0

    @property
    def done(self) -> int:
        """Terminal runs (finished + errored)."""
        return self.finished + self.errored

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def error_rate(self) -> float:
        """Errored fraction of all runs (0.0 when there are no runs)."""
        return self.errored / self.total if self.total else 0.0


def roll_up(models: dict[str, RunModel]) -> RollUp:
    """Fold every run's model into the global :class:`RollUp` metrics."""
    running = awaiting = paused = finished = errored = idle = 0
    tokens_in = tokens_out = rejected = 0
    cost = 0.0
    for m in models.values():
        if m.state.awaiting_confirmation:
            awaiting += 1
        elif m.state.status is RunStatus.RUNNING:
            running += 1
        elif m.state.status is RunStatus.PAUSED:
            paused += 1
        elif m.state.status is RunStatus.FINISHED:
            finished += 1
        elif m.state.status is RunStatus.ERRORED:
            errored += 1
        else:
            idle += 1
        tokens_in += m.tally.tokens_in
        tokens_out += m.tally.tokens_out
        cost += m.tally.cost_usd
        rejected += m.rejected_commands
    return RollUp(
        total=len(models),
        running=running,
        awaiting=awaiting,
        paused=paused,
        finished=finished,
        errored=errored,
        idle=idle,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost,
        rejected_commands=rejected,
    )


def activity_sparkline(
    models: dict[str, RunModel],
    *,
    now: float,
    window_s: float = 120.0,
    n_buckets: int = 24,
) -> str:
    """Compact timeline of ALL runs' event activity over the trailing window."""
    times: list[float] = [t for m in models.values() for t in m.event_times]
    return sparkline(activity_buckets(times, now=now, window_s=window_s, n_buckets=n_buckets))


def run_sparkline(m: RunModel, *, now: float, window_s: float = 120.0, n_buckets: int = 16) -> str:
    """Compact timeline of ONE run's event activity over the trailing window."""
    return sparkline(
        activity_buckets(list(m.event_times), now=now, window_s=window_s, n_buckets=n_buckets)
    )


def run_node_label(m: RunModel) -> Text:
    """Tree label for a run node: ``glyph run-id  goal``."""
    glyph, style = status_glyph(m.state.status, m.state.awaiting_confirmation)
    label = Text()
    label.append(f"{glyph} ", style=style)
    label.append(_short_id(m.run_id), style=run_color(m.run_id))
    goal = m.state.goal or m.state.agent or ""
    if goal:
        label.append(f"  {_clip(goal, 28)}", style="dim")
    return label


def agent_node_label(m: RunModel, source: str) -> Text:
    """Tree child label for an agent within a run: ``⤷ worker:id  (turns/tokens)``."""
    label = Text()
    label.append("⤷ ", style="dim")
    label.append(source, style=source_style(source))
    label.append(f"  {m.turns}t ~{m.tokens}tok", style="dim")
    return label


def recent_event_labels(m: RunModel, n: int = 5) -> list[Text]:
    """Drill-down leaves for a run node: its ``n`` most recent events, oldest first.

    The per-run drill-down — expanding a run in the tree shows its tail without
    switching the center stream. One compact line per event, same summary/style
    tables as the streams.
    """
    labels: list[Text] = []
    ring = list(m.ring)[-n:]
    for ev in ring:
        label = Text()
        label.append(f"{ev.timestamp.strftime('%H:%M:%S')} ", style="dim")
        label.append(f"{ev.type.value} ", style=event_type_style(ev.type))
        label.append(_clip(event_summary(ev), 36), style="dim")
        labels.append(label)
    return labels


def _short_id(run_id: str, keep: int = 14) -> str:
    return run_id if len(run_id) <= keep else "…" + run_id[-(keep - 1) :]


def global_activity_line(run_id: str, ev: Event) -> Text:
    """One sampled activity-stream line: ``ts [run/source] TYPE summary``.

    The interleaved firehose across ALL runs — one line per event (never a raw
    token merge), color-tagged by run so ten agents stay legible.
    """
    ts = ev.timestamp.strftime("%H:%M:%S")
    line = Text()
    line.append(f"{ts} ", style="dim")
    line.append(f"[{_short_id(run_id, 10)}/{ev.source}] ", style=run_color(run_id))
    line.append(f"{ev.type.value:20}", style=event_type_style(ev.type))
    line.append(event_summary(ev))
    return line


def meters_report(m: RunModel, spark: str = "") -> str:
    """Right-rail meters for the selected run (Rich markup).

    ``spark`` (when given) is the run's activity sparkline — computed by the
    caller (:func:`run_sparkline` needs a clock) so this stays pure.
    """
    st = m.state
    status_color = {
        "running": "green",
        "finished": "green",
        "errored": "red",
        "paused": "cyan",
        "idle": "dim",
    }.get(st.status.value, "white")
    action = st.last_action["action"] if st.last_action else "—"
    obs = _clip(st.last_observation, 40) if st.last_observation else "—"
    cached = f" ({m.tally.cached_responses}c)" if m.tally.cached_responses else ""
    lines = [
        f"[bold]run[/bold]     {_short_id(m.run_id)}",
        f"[bold]agent[/bold]   {st.agent or '—'}",
        f"[bold]status[/bold]  [{status_color}]{st.status.value}[/{status_color}]",
        f"[bold]model[/bold]   {m.model or '—'}",
        f"[bold]turns[/bold]   {m.turns}",
        f"[bold]~tokens[/bold] {m.tally.tokens_in}→{m.tally.tokens_out}{cached}",
        f"[bold]~cost[/bold]   ${m.tally.cost_usd:.4f}",
        f"[bold]events[/bold]  {st.event_count}",
        f"[bold]action[/bold]  {action}",
        f"[bold]obs[/bold]     {obs}",
    ]
    if spark:
        lines.append(f"[bold]activity[/bold] {spark}")
    if m.forked_from:
        lines.append(f"[bold]fork of[/bold] {_short_id(m.forked_from)}")
    if m.rejected_commands:
        lines.append(f"[bold red]rejected[/bold red] {m.rejected_commands} cmds")
    if st.result:
        lines.append(f"[bold]result[/bold]  {_clip(st.result, 40)}")
    if st.error:
        lines.append(f"[bold red]error[/bold red]   {_clip(st.error, 40)}")
    return "\n".join(lines)


def rollup_report(rollup: RollUp, spark: str = "") -> str:
    """The global roll-up block under the per-run meters.

    Line 1: run counts by status. Line 2: total tokens/cost + error rate (+ the
    ``CommandRejected`` audit count when non-zero). Line 3 (optional): the
    all-runs activity sparkline, supplied by the caller.
    """
    lines = [
        f"[bold]{rollup.total} runs[/bold]  "
        f"[green]●{rollup.running}[/green] "
        f"[yellow]◐{rollup.awaiting}[/yellow] "
        f"[cyan]‖{rollup.paused}[/cyan] "
        f"[dim]✓{rollup.finished}[/dim] "
        f"[red]✗{rollup.errored}[/red]",
        f"[bold]~tok[/bold] {rollup.tokens_in}→{rollup.tokens_out}  "
        f"[bold]~$[/bold]{rollup.cost_usd:.4f}  "
        f"[bold]err[/bold] {rollup.error_rate:.0%}",
    ]
    if rollup.rejected_commands:
        lines.append(f"[red]rejected cmds: {rollup.rejected_commands}[/red]")
    if spark:
        lines.append(spark)
    return "\n".join(lines)


def banner_text(m: RunModel | None) -> str:
    """Steering banner for the selected run (awaiting outranks paused), else ``""``."""
    if m is None:
        return "[dim]no run selected — j/k to navigate the tree[/dim]"
    st = m.state
    if st.awaiting_confirmation:
        prompt = _clip(st.confirmation_prompt, 56) if st.confirmation_prompt else ""
        return (
            f"[bold black on yellow] AWAITING CONFIRMATION [/] "
            f"{_short_id(m.run_id)}: {prompt}  (a)pprove / (d)eny"
        )
    if st.status is RunStatus.PAUSED:
        return (
            f"[bold black on cyan] PAUSED [/] {_short_id(m.run_id)}  (r)esume / (i)nject / (x)stop"
        )
    return f"[dim]{_short_id(m.run_id)} · {st.status.value} · steer: p r i x a d[/dim]"


# --------------------------------------------------------------------------- #
# UI-thread messages (marshaled from the subscriber threads)
# --------------------------------------------------------------------------- #


class _EventArrived(Message):
    """A bus/replay event for ``run_id``, marshaled off the subscriber thread."""

    def __init__(self, run_id: str, event: Event) -> None:
        self.run_id = run_id
        self.event = event
        super().__init__()


class _RunsListed(Message):
    """A fresh ``list_runs`` snapshot from the discovery worker."""

    def __init__(self, run_ids: list[str]) -> None:
        self.run_ids = run_ids
        super().__init__()


# --------------------------------------------------------------------------- #
# The dashboard app
# --------------------------------------------------------------------------- #


class DashboardApp(App[None]):
    """Multi-run control plane: tree + focused stream + activity firehose + meters."""

    CSS = """
    #banner { height: 1; dock: top; padding: 0 1; background: $panel; }
    #body { height: 1fr; }
    #runtree { width: 32; border: round $primary; }
    #center { width: 3fr; }
    #stream { height: 2fr; border: round $primary; }
    #activity { height: 1fr; border: round $secondary; }
    #right { width: 30; }
    #meters { height: 1fr; border: round $accent; padding: 0 1; }
    #rollup { height: auto; border: round $accent; padding: 0 1; }
    #inject { dock: bottom; display: none; }
    #inject.armed { display: block; }
    """
    BINDINGS: ClassVar = [
        ("q", "quit", "Quit"),
        ("j", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("enter", "attach", "Attach"),
        ("space", "attach", "Attach"),
        ("p", "pause", "Pause"),
        ("r", "resume", "Resume"),
        ("i", "inject", "Inject"),
        ("x", "interrupt", "Stop"),
        ("a", "approve", "Approve"),
        ("d", "deny", "Deny"),
        ("f", "follow", "Follow"),
        ("n", "new_run", "New"),
    ]

    def __init__(
        self,
        store: EventStore,
        bus: Bus,
        *,
        run_filter: str | None = None,
        ring_size: int = 2000,
        max_lines: int = 4000,
        activity_max: int = 3000,
        flush_interval: float = 0.03,
        poll_interval: float = 0.2,
        discover_interval: float = 1.0,
    ) -> None:
        super().__init__()
        self._store = store
        self._bus = bus
        self._run_filter = run_filter
        self._ring_size = ring_size
        self._max_lines = max_lines
        self._flush_interval = flush_interval
        self._poll_interval = poll_interval
        self._discover_interval = discover_interval

        self._models: dict[str, RunModel] = {}
        self._watched: set[str] = set()
        self._selected: str | None = None
        #: Flips once the human navigates/clicks/attaches; until then selection
        #: auto-follows the neediest run (:meth:`_auto_select`).
        self._user_selected: bool = False
        self._activity_pending: deque[tuple[str, Event]] = deque(maxlen=activity_max)
        # Which run the center stream currently renders, and how far it is written.
        self._stream_run: str | None = None
        self._stream_seq: int = -1
        self._tree_sig: tuple[tuple[str, str, tuple[str, ...], int], ...] = ()
        self._run_nodes: dict[str, TreeNode[str]] = {}
        self._follow_activity: bool = True

    # --- layout ------------------------------------------------------------- #

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="banner")
        with Horizontal(id="body"):
            tree: Tree[str] = Tree("runs", id="runtree")
            tree.show_root = False
            tree.guide_depth = 2
            yield tree
            with Vertical(id="center"):
                yield RichLog(id="stream", max_lines=self._max_lines, wrap=False, markup=False)
                yield RichLog(id="activity", max_lines=self._max_lines, wrap=False, markup=False)
            with Vertical(id="right"):
                yield Static("no run selected", id="meters")
                yield Static("", id="rollup")
        yield Input(
            placeholder="inject a steering message, Enter to send…", id="inject", disabled=True
        )
        yield Footer()

    def on_mount(self) -> None:
        self.title = "loom"
        self.sub_title = "control plane" + (
            f" · filter={self._run_filter}" if self._run_filter else ""
        )
        self.set_interval(self._flush_interval, self._frame)
        self.query_one("#runtree", Tree).focus()
        # Discovery runs off the UI thread (a blocking list_runs round-trip).
        self.run_worker(self._discover, thread=True, name="discover", group="discover")

    # --- subscriber threads (never touch a widget) -------------------------- #

    def _discover(self) -> None:
        """Poll ``store.list_runs`` and marshal the run id list to the UI thread."""
        worker = get_current_worker()
        while not worker.is_cancelled:
            try:
                summaries: list[RunSummary] = self._store.list_runs(limit=50)
            except Exception:
                summaries = []
            run_ids = [s.run_id for s in summaries if self._passes_filter(s.run_id)]
            self.post_message(_RunsListed(run_ids))
            time.sleep(self._discover_interval)

    def _passes_filter(self, run_id: str) -> bool:
        return self._run_filter is None or self._run_filter in run_id

    def _watch_run(self, run_id: str) -> None:
        """Backfill (replay) then poll-tail the bus for ``run_id`` — thread only.

        The Slice-1 ``WatchApp._attach_run`` pattern, one worker per run: every
        event is marshaled via ``post_message``; the UI applies the per-run dedup
        (:meth:`RunModel.ingest`). Terminal runs skip the tail after backfill.
        """
        worker = get_current_worker()
        try:
            events = self._store.replay(run_id)
        except Exception:
            events = []
        terminal = False
        for ev in events:
            if ev.type in {EventType.RUN_FINISHED, EventType.RUN_ERRORED}:
                terminal = True
            self.post_message(_EventArrived(run_id, ev))
        if terminal:
            return
        cursor = "0"
        while not worker.is_cancelled:
            try:
                batch = self._bus.read_since(run_id, last_id=cursor)
            except Exception:
                break
            for stream_id, ev in batch:
                cursor = stream_id
                self.post_message(_EventArrived(run_id, ev))
                if ev.type in {EventType.RUN_FINISHED, EventType.RUN_ERRORED}:
                    return
            if not self._bus.enabled:
                break
            time.sleep(self._poll_interval)

    # --- UI-thread message handlers ----------------------------------------- #

    @on(_RunsListed)
    def _on_runs_listed(self, message: _RunsListed) -> None:
        for run_id in message.run_ids:
            if run_id not in self._models:
                self._models[run_id] = RunModel(run_id, ring_size=self._ring_size)
            if run_id not in self._watched:
                self._watched.add(run_id)
                self.run_worker(
                    lambda rid=run_id: self._watch_run(rid),
                    thread=True,
                    name=f"watch-{run_id}",
                    group="watch",
                )

    @on(_EventArrived)
    def _on_event(self, message: _EventArrived) -> None:
        model = self._models.get(message.run_id)
        if model is None:
            model = self._models[message.run_id] = RunModel(
                message.run_id, ring_size=self._ring_size
            )
        if model.ingest(message.event):
            self._activity_pending.append((message.run_id, message.event))

    # --- per-frame coalesced flush ------------------------------------------ #

    def _frame(self) -> None:
        """Drain all rings → one coalesced write per visible pane, per frame."""
        # The interval can fire once while the app is tearing down, after the
        # widgets are gone; a missing pane then is benign, not an error.
        try:
            self._auto_select()
            self._flush_stream()
            self._flush_activity()
            self._refresh_detail()
            self._maybe_rebuild_tree()
        except NoMatches:
            return

    def _flush_stream(self) -> None:
        """Write only the SELECTED run's new events; re-hydrate on switch."""
        run_id = self._selected
        stream = self.query_one("#stream", RichLog)
        if run_id is None or run_id not in self._models:
            return
        model = self._models[run_id]
        if self._stream_run != run_id:
            # Selection switched — re-hydrate from this run's ring buffer.
            stream.clear()
            self._stream_run = run_id
            self._stream_seq = -1
            for ev in model.ring:
                stream.write(event_line(ev))
                self._stream_seq = ev.seq
            return
        if model.last_seq <= self._stream_seq:
            return
        for ev in model.ring:
            if ev.seq > self._stream_seq:
                stream.write(event_line(ev))
                self._stream_seq = ev.seq

    def _flush_activity(self) -> None:
        if not self._activity_pending:
            return
        activity = self.query_one("#activity", RichLog)
        activity.auto_scroll = self._follow_activity
        batch = list(self._activity_pending)
        self._activity_pending.clear()
        for run_id, ev in batch:
            activity.write(global_activity_line(run_id, ev))

    def _refresh_detail(self) -> None:
        now = time.time()
        model = self._models.get(self._selected) if self._selected else None
        if model is not None:
            spark = run_sparkline(model, now=now)
            self.query_one("#meters", Static).update(meters_report(model, spark))
        self.query_one("#rollup", Static).update(
            rollup_report(roll_up(self._models), activity_sparkline(self._models, now=now))
        )
        self.query_one("#banner", Static).update(banner_text(model))

    #: Recent-event leaves per run node (the tree drill-down depth).
    _RECENT_LEAVES = 5

    def _maybe_rebuild_tree(self) -> None:
        """Rebuild the tree only when its structure/ordering changed.

        The signature covers order + coarse status + agents + the drill-down
        leaf count (which saturates at :attr:`_RECENT_LEAVES` after a run's first
        few events), so a rebuild fires on a status change or a new run/agent —
        rare relative to 30fps — never on every event. Selection is preserved by
        id; per-event label drift is refreshed in place.
        """
        order = order_runs(self._models)
        sig = tuple(
            (
                rid,
                status_label(
                    self._models[rid].state.status, self._models[rid].state.awaiting_confirmation
                ),
                tuple(self._models[rid].agents),
                min(len(self._models[rid].ring), self._RECENT_LEAVES),
            )
            for rid in order
        )
        if sig == self._tree_sig:
            # Labels can still drift (turns/tokens/recent events) — refresh cheaply.
            self._refresh_node_labels()
            return
        self._tree_sig = sig
        tree = self.query_one("#runtree", Tree)
        tree.clear()
        self._run_nodes.clear()
        for rid in order:
            model = self._models[rid]
            # Collapsed by default → a compact run list (k9s-style); j/k moves
            # run-to-run, and the operator expands a run to drill into its
            # agent(s) + recent events.
            node = tree.root.add(run_node_label(model), data=rid, expand=False)
            self._run_nodes[rid] = node
            for label in self._node_child_labels(model):
                node.add_leaf(label, data=rid)
        # Restore the visual cursor to the selected run.
        if self._selected in self._run_nodes:
            tree.move_cursor(self._run_nodes[self._selected])

    def _node_child_labels(self, model: RunModel) -> list[Text]:
        """Drill-down child labels for a run node: agents, then recent events."""
        labels = [agent_node_label(model, source) for source in model.agents]
        labels.extend(recent_event_labels(model, self._RECENT_LEAVES))
        return labels

    def _refresh_node_labels(self) -> None:
        """Update in-place child labels (turns/tokens/recent events) sans rebuild."""
        for rid, node in self._run_nodes.items():
            model = self._models.get(rid)
            if model is None:
                continue
            for child, label in zip(node.children, self._node_child_labels(model), strict=False):
                child.set_label(label)

    # --- tree navigation / selection ---------------------------------------- #

    def _auto_select(self) -> None:
        """Until the human navigates, keep the neediest run selected (§5).

        Before any interaction the control plane surfaces the run that blocks the
        human — awaiting-confirmation, then running (see :func:`order_runs`). The
        first ``j``/``k``/click/attach flips :attr:`_user_selected` and locks the
        selection to the operator's choice.
        """
        if not self._user_selected and self._models:
            self._selected = order_runs(self._models)[0]

    def _select_cursor(self) -> None:
        """Adopt the tree cursor's run as the (user-locked) selection."""
        node = self.query_one("#runtree", Tree).cursor_node
        rid = node.data if node is not None else None
        if rid is not None and rid in self._models:
            self._selected = rid
            self._user_selected = True

    def action_cursor_down(self) -> None:
        self.query_one("#runtree", Tree).action_cursor_down()
        self._select_cursor()

    def action_cursor_up(self) -> None:
        self.query_one("#runtree", Tree).action_cursor_up()
        self._select_cursor()

    @on(Tree.NodeSelected)
    def _on_node_selected(self, message: Tree.NodeSelected[str]) -> None:
        """Mouse click on a node selects (and locks) that run."""
        rid = message.node.data
        if rid is not None and rid in self._models:
            self._selected = rid
            self._user_selected = True

    def action_attach(self) -> None:
        """Attach = commit to live-follow: ensure a subscriber + follow the stream."""
        rid = self._selected
        if rid is None:
            return
        self._user_selected = True
        self.query_one("#stream", RichLog).auto_scroll = True
        if rid not in self._watched:
            self._watched.add(rid)
            self.run_worker(
                lambda: self._watch_run(rid), thread=True, name=f"watch-{rid}", group="watch"
            )
        self.notify(f"attached · following {_short_id(rid)}", timeout=2)

    def action_follow(self) -> None:
        """Toggle follow-mode (auto-scroll) on the global activity stream."""
        self._follow_activity = not self._follow_activity
        self.query_one("#activity", RichLog).auto_scroll = self._follow_activity
        self.notify(f"activity follow {'on' if self._follow_activity else 'off'}", timeout=2)

    # --- steering: publish a command for the SELECTED run ------------------- #

    def _steer(self, kind: CommandKind, payload: dict[str, object] | None = None) -> None:
        rid = self._selected
        if rid is None:
            self.notify("no run selected", severity="warning", timeout=2)
            return
        cmd = Command.new(rid, kind, source="human", payload=payload or {})
        publish_command(self._bus, cmd)

    def action_pause(self) -> None:
        self._steer(CommandKind.PAUSE)

    def action_resume(self) -> None:
        self._steer(CommandKind.RESUME)

    def action_interrupt(self) -> None:
        self._steer(CommandKind.INTERRUPT)

    def action_approve(self) -> None:
        self._steer(CommandKind.APPROVE)

    def action_deny(self) -> None:
        self._steer(CommandKind.DENY)

    def action_inject(self) -> None:
        inject = self.query_one("#inject", Input)
        inject.disabled = False
        inject.add_class("armed")
        inject.focus()

    @on(Input.Submitted, "#inject")
    def _on_inject_submitted(self, message: Input.Submitted) -> None:
        text = message.value.strip()
        inject = self.query_one("#inject", Input)
        inject.value = ""
        inject.remove_class("armed")
        inject.disabled = True
        self.query_one("#runtree", Tree).focus()
        if text:
            self._steer(CommandKind.INJECT, {"message": text})

    def action_new_run(self) -> None:
        """Launch a stub ``echo`` run in the background (dashboard both starts + steers).

        Minimal by design: it spins the Slice-1 worker on a fresh run id against
        the SAME store + bus the dashboard reads, so the discovery poller picks it
        up and it becomes steerable. No-ops on a non-live store (headless tests).
        """
        from loom.store import EventStore as _EventStore

        if not isinstance(self._store, _EventStore):
            self.notify("new-run needs a live store", severity="warning", timeout=2)
            return
        self.run_worker(self._launch_stub_run, thread=True, name="launch", group="launch")
        self.notify("launching stub echo run…", timeout=2)

    def _launch_stub_run(self) -> None:
        from ulid import ULID

        from loom import registry
        from loom.commands import Steering
        from loom.worker import StubLLM, default_stub_script, run_worker

        spec = registry.get("echo")
        run_id = f"run-{ULID()}"
        steering = Steering.for_run(self._bus, self._store, run_id)
        run_worker(
            spec,
            "Echo a friendly greeting.",
            self._store,
            llm=StubLLM(default_stub_script(spec)),
            run_id=run_id,
            steering=steering,
            unattended_confirm="allow",
        )


def dashboard(run_filter: str | None = None) -> None:
    """Launch the control-plane dashboard against the live store + bus."""
    from loom.bus import Bus
    from loom.store import EventStore

    DashboardApp(EventStore(), Bus(), run_filter=run_filter).run()
