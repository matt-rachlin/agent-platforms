"""Loom watch TUI — a live, read-only view of a single run (context-package §5).

``loom watch <run_id>`` attaches to a run: on connect it **backfills via
``store.replay(run_id)``**, then **live-tails via ``bus.subscribe``**. Both
paths feed one deduplicated stream (:func:`dedup_merge`, keyed on gap-free
``seq``) so a backfilled event and its bus echo never double-render.

Rendering follows the research's load-bearing rules:

- The bus subscriber runs in a Textual **thread worker** and never touches
  widgets — it marshals every event to the UI via ``post_message``.
- Events land in a per-run **ring buffer** (`deque`, bounded); a **per-frame
  coalesced flush** (`set_interval(~0.03)`) drains the ring into the ``RichLog``
  in one batch. We never ``write()`` per event.
- The ``RichLog`` is bounded (``max_lines``); the run-state pane is the Slice-0
  projection (status, turn count, last action/observation).

Slice 2 adds steering: keybindings (``p`` pause, ``r`` resume, ``i`` inject,
``x`` interrupt, ``a`` approve, ``d`` deny) **publish commands** to
``loom:commands:<run_id>`` rather than mutating state, and a banner surfaces the
Paused / Awaiting-Confirmation states. The per-frame coalesce discipline is
unchanged — the banner updates in the same flush as the stream.

The 2026-07-11 observability deepening adds, all driven purely off the frozen
event model (:mod:`loom.events`):

- an **event-detail pane** (``v`` toggles; ``j``/``k`` move the selection) that
  pretty-prints the selected event's full envelope + payload;
- a **tool-I/O inspector** inside the detail pane — a selected
  ``ToolRequested``/``ToolResponded`` is paired with its counterpart (by
  ``request_hash``, falling back to nearest same-tool event) so args + result
  read together;
- **live token/cost accounting** (:class:`loom.stats.TokenTally` folded per
  event) in the state pane;
- a **filter/search box** (``/`` arms it; ``type:``/``source:`` prefixes +
  free text) that narrows the stream; ``escape`` clears;
- rendering for the build-out event types (Compacted, RunForked, ActionEdited,
  ModelChanged, SubtreeKilled, CommandRejected) in the summary/style tables.
"""

from __future__ import annotations

import json
import time
from bisect import bisect_left
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Footer, Header, Input, RichLog, Static
from textual.worker import get_current_worker

from loom.commands import Command, CommandKind, publish_command
from loom.events import Event, EventType, typed_payload
from loom.stats import TokenTally
from loom.store import RunState, RunStatus, project

if TYPE_CHECKING:
    from loom.bus import Bus
    from loom.store import EventStore


# --------------------------------------------------------------------------- #
# Data layer — pure, headless-testable
# --------------------------------------------------------------------------- #


def dedup_merge(replayed: Iterable[Event], live: Iterable[Event]) -> Iterator[Event]:
    """Yield replayed-then-live events with no ``seq`` seen twice.

    Backfill (Postgres) and the live bus tail overlap: the bus stream may still
    hold events the replay already returned. Since ``seq`` is gap-free and
    monotonic per run, dropping any event whose ``seq`` is not strictly greater
    than the max seen so far merges the two sources losslessly. This is the
    connect-time backfill+tail contract, isolated from the widgets so it can be
    tested without a rendered UI.
    """
    high = -1
    for ev in replayed:
        if ev.seq > high:
            high = ev.seq
            yield ev
    for ev in live:
        if ev.seq > high:
            high = ev.seq
            yield ev


#: Activity-stream line color per event source class.
_SOURCE_STYLE = {
    "orchestrator": "bold cyan",
    "human": "bold magenta",
    "controller": "bold yellow",
}


def source_style(source: str) -> str:
    if source.startswith("worker:"):
        return "green"
    return _SOURCE_STYLE.get(source, "white")


#: Type-column accent per event type — the audit/steering facts pop out of the
#: stream. Anything unlisted renders plain ``bold``.
_TYPE_STYLE: dict[EventType, str] = {
    EventType.RUN_ERRORED: "bold red",
    EventType.RUN_FINISHED: "bold green",
    EventType.CONFIRMATION_REQUESTED: "bold yellow",
    EventType.CONFIRMATION_RESOLVED: "bold yellow",
    EventType.COMPACTED: "bold blue",
    EventType.RUN_FORKED: "bold magenta",
    EventType.ACTION_EDITED: "bold yellow",
    EventType.MODEL_CHANGED: "bold yellow",
    EventType.SUBTREE_KILLED: "bold red",
    EventType.COMMAND_REJECTED: "bold red",
}


def event_type_style(etype: EventType) -> str:
    """Rich style for the TYPE column of the activity stream."""
    return _TYPE_STYLE.get(etype, "bold")


def event_summary(ev: Event) -> str:
    """A short human summary of an event's payload for the activity stream."""
    p = typed_payload(ev)
    match ev.type:
        case EventType.RUN_STARTED:
            return f"{p.agent}: {p.goal}"
        case EventType.RUN_FINISHED:
            return _clip(p.result)
        case EventType.RUN_ERRORED:
            return _clip(p.error)
        case EventType.MESSAGE_EMITTED:
            return f"{p.role}: {_clip(p.text)}"
        case EventType.ACTION_PROPOSED | EventType.ACTION_EXECUTED:
            return f"{p.action} {p.args}"
        case EventType.OBSERVATION_RECEIVED:
            return _clip(p.observation)
        case EventType.LLM_REQUESTED:
            return f"{p.model} ({len(p.messages)} msgs)"
        case EventType.LLM_RESPONDED:
            return _clip(p.text) or "(tool calls)"
        case EventType.TOOL_REQUESTED:
            return f"{p.tool} {p.args}"
        case EventType.TOOL_RESPONDED:
            return f"{p.tool} → {_clip(p.result)}"
        case EventType.COMPACTED:
            return (
                f"seqs {p.replaced_from_seq}..{p.replaced_to_seq} · "
                f"~{p.tokens_before}→{p.tokens_after} tok"
            )
        case EventType.RUN_FORKED:
            return f"from {p.parent_run_id}@{p.forked_at_seq}"
        case EventType.ACTION_EDITED:
            return f"{p.name} edited by {p.source or '?'} → {p.args}"
        case EventType.MODEL_CHANGED:
            return f"{p.old_model} → {p.new_model} (by {p.source or '?'})"
        case EventType.SUBTREE_KILLED:
            return f"killed {p.root_worker} (by {p.source or '?'})"
        case EventType.COMMAND_REJECTED:
            return f"{p.command_kind} from {p.source or '?'}: {_clip(p.reason)}"
        case _:
            return ""


def _clip(text: str, n: int = 70) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def event_line(ev: Event) -> Text:
    """A single Rich-styled activity-stream line: ``ts [source] TYPE summary``."""
    ts = ev.timestamp.strftime("%H:%M:%S")
    style = source_style(ev.source)
    line = Text()
    line.append(f"{ts} ", style="dim")
    line.append(f"[{ev.source}] ", style=style)
    line.append(f"{ev.type.value:20}", style=event_type_style(ev.type))
    line.append(event_summary(ev))
    return line


# --------------------------------------------------------------------------- #
# Filter / search — pure query parsing + matching
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EventFilter:
    """A parsed stream filter: type/source restrictions + free-text search.

    All matching is case-insensitive substring containment; an empty filter
    matches everything. Built with :func:`parse_filter`, applied with
    :func:`matches_filter` — both pure, tested headless.
    """

    types: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    text: str = ""

    @property
    def active(self) -> bool:
        return bool(self.types or self.sources or self.text)


def parse_filter(query: str) -> EventFilter:
    """Parse ``query`` into an :class:`EventFilter`.

    Grammar: whitespace-separated tokens; ``type:<t>`` restricts by event type,
    ``source:<s>`` by source, everything else joins the free-text needle.
    Example: ``type:tool source:worker grep`` — tool events from a worker whose
    line mentions "grep".
    """
    types: list[str] = []
    sources: list[str] = []
    words: list[str] = []
    for token in query.split():
        low = token.lower()
        if low.startswith("type:"):
            if low[5:]:
                types.append(low[5:])
        elif low.startswith("source:"):
            if low[7:]:
                sources.append(low[7:])
        else:
            words.append(low)
    return EventFilter(types=tuple(types), sources=tuple(sources), text=" ".join(words))


def matches_filter(f: EventFilter, ev: Event) -> bool:
    """``True`` when ``ev`` passes ``f`` (type ∧ source ∧ text; empty passes all)."""
    if not f.active:
        return True
    if f.types and not any(t in ev.type.value.lower() for t in f.types):
        return False
    if f.sources and not any(s in ev.source.lower() for s in f.sources):
        return False
    if f.text:
        haystack = f"{ev.type.value} {ev.source} {event_summary(ev)}".lower()
        if f.text not in haystack:
            return False
    return True


# --------------------------------------------------------------------------- #
# Event detail + tool-I/O inspector — pure renderers
# --------------------------------------------------------------------------- #


def format_payload(payload: dict[str, Any]) -> str:
    """Canonical pretty-printed JSON of a payload (sorted keys, 2-space indent)."""
    return json.dumps(payload, indent=2, sort_keys=True, default=str)


def find_tool_pair(events: Sequence[Event], ev: Event) -> Event | None:
    """The counterpart of a tool event: request→its response, response→its request.

    Pairing prefers the content address (a ``ToolResponded`` carries back the
    ``request_hash`` of the request it answers); when either side lacks a hash it
    falls back to the *nearest* event of the counterpart type with the same tool
    name. Returns ``None`` for non-tool events or an unanswered request.
    """
    if ev.type is EventType.TOOL_REQUESTED:
        candidates: Iterable[Event] = (e for e in events if e.seq > ev.seq)
        want = EventType.TOOL_RESPONDED
    elif ev.type is EventType.TOOL_RESPONDED:
        candidates = (e for e in reversed(list(events)) if e.seq < ev.seq)
        want = EventType.TOOL_REQUESTED
    else:
        return None
    fallback: Event | None = None
    for other in candidates:
        if other.type is not want:
            continue
        if ev.request_hash is not None and other.request_hash == ev.request_hash:
            return other
        if fallback is None and other.payload.get("tool") == ev.payload.get("tool"):
            fallback = other
    return fallback


def tool_io_report(request: Event | None, response: Event | None) -> Text:
    """The tool-I/O inspector body: args (request) + result (response) together."""
    body = Text()
    body.append("tool i/o\n", style="bold underline")
    if request is not None:
        body.append("tool     ", style="bold")
        body.append(f"{request.payload.get('tool', '?')}\n")
        body.append("args\n", style="bold")
        body.append(format_payload(dict(request.payload.get("args") or {})) + "\n", style="cyan")
    else:
        body.append("request  ", style="bold")
        body.append("(not found)\n", style="dim")
    if response is not None:
        body.append("result\n", style="bold")
        body.append(str(response.payload.get("result", "")) + "\n", style="green")
    else:
        body.append("result   ", style="bold")
        body.append("(pending)\n", style="dim")
    return body


def event_detail(ev: Event, events: Sequence[Event] = ()) -> Text:
    """The event-detail pane body: full envelope + pretty payload (+ tool I/O).

    ``events`` (the surrounding log) is only used to pair a tool event with its
    counterpart for the inspector section; pass ``()`` to skip pairing.
    """
    detail = Text()
    for label, value in (
        ("id", ev.id),
        ("run", ev.run_id),
        ("seq", str(ev.seq)),
        ("type", ev.type.value),
        ("source", ev.source),
        ("caused_by", ev.caused_by or "—"),
        ("req_hash", ev.request_hash or "—"),
        ("time", ev.timestamp.isoformat()),
    ):
        detail.append(f"{label:<10}", style="bold")
        style = event_type_style(ev.type) if label == "type" else ""
        detail.append(f"{value}\n", style=style)
    detail.append("payload\n", style="bold underline")
    detail.append(format_payload(ev.payload) + "\n")
    if ev.type is EventType.TOOL_REQUESTED or ev.type is EventType.TOOL_RESPONDED:
        pair = find_tool_pair(events, ev)
        request = ev if ev.type is EventType.TOOL_REQUESTED else pair
        response = ev if ev.type is EventType.TOOL_RESPONDED else pair
        detail.append("\n")
        detail.append(tool_io_report(request, response))
    return detail


def select_neighbor(events: Sequence[Event], current_seq: int | None, step: int) -> int | None:
    """The seq selected after moving ``step`` through ``events`` (seq-ordered).

    ``None`` current selects the newest event; a vanished current (the filter
    changed under it) snaps to the nearest surviving position. The result clamps
    to the list ends; an empty list yields ``None``. Pure — drives ``j``/``k``.
    """
    if not events:
        return None
    seqs = [e.seq for e in events]
    if current_seq is None:
        return seqs[-1]
    idx = bisect_left(seqs, current_seq)
    if idx >= len(seqs):
        idx = len(seqs) - 1
    new_idx = max(0, min(idx + step, len(seqs) - 1))
    return seqs[new_idx]


def state_report(state: RunState, turns: int, tally: TokenTally | None = None) -> str:
    """The run-state pane body (Rich markup).

    ``tally`` (when given) adds the live token/cost accounting lines — estimates
    folded from the LLM events (:class:`loom.stats.TokenTally`), rendered with a
    ``~`` prefix because no exact usage field is on the event.
    """
    status_color = {
        "running": "yellow",
        "finished": "green",
        "errored": "red",
        "paused": "cyan",
        "idle": "dim",
    }.get(state.status.value, "white")
    action = state.last_action["action"] if state.last_action else "—"
    obs = _clip(state.last_observation, 48) if state.last_observation else "—"
    lines = [
        f"[bold]run[/bold]     {state.run_id}",
        f"[bold]agent[/bold]   {state.agent or '—'}",
        f"[bold]status[/bold]  [{status_color}]{state.status.value}[/{status_color}]",
        f"[bold]turns[/bold]   {turns}",
        f"[bold]events[/bold]  {state.event_count}",
        f"[bold]action[/bold]  {action}",
        f"[bold]obs[/bold]     {obs}",
    ]
    if tally is not None:
        cached = f" ({tally.cached_responses} cached)" if tally.cached_responses else ""
        lines.append(f"[bold]~tokens[/bold] {tally.tokens_in} in / {tally.tokens_out} out")
        lines.append(f"[bold]~cost[/bold]   ${tally.cost_usd:.4f}{cached}")
    if state.result:
        lines.append(f"[bold]result[/bold]  {_clip(state.result, 48)}")
    if state.error:
        lines.append(f"[bold red]error[/bold red]   {_clip(state.error, 48)}")
    return "\n".join(lines)


def banner_text(state: RunState) -> str:
    """A steering banner for the current run state, or ``""`` for none.

    Awaiting-confirmation takes precedence over paused (it is the more urgent
    blocker — the human's attention is the scarce resource, context-package §5).
    """
    if state.awaiting_confirmation:
        prompt = _clip(state.confirmation_prompt, 60) if state.confirmation_prompt else ""
        return f"[bold black on yellow] AWAITING CONFIRMATION [/] {prompt}  (a)pprove / (d)eny"
    if state.status is RunStatus.PAUSED:
        return "[bold black on cyan] PAUSED [/]  (r)esume / (i)nject / (x)interrupt"
    return ""


# --------------------------------------------------------------------------- #
# The Textual app
# --------------------------------------------------------------------------- #


class _EventArrived(Message):
    """Marshals a bus/replay event from the worker thread to the UI thread."""

    def __init__(self, event: Event) -> None:
        self.event = event
        super().__init__()


class _TailFinished(Message):
    """The subscriber worker returned (bus closed / disabled)."""


class WatchApp(App[None]):
    """Single-run activity stream + run-state pane, with steering keybindings.

    Steering never mutates run state directly: each keybinding **publishes a
    command** to ``loom:commands:<run_id>`` (ADR-064 §2). The worker drains it,
    the handler appends the fact, and the change comes back on the event stream
    the app is already tailing — the TUI is just another command publisher, and
    the run state it shows is always the log's projection.
    """

    CSS = """
    #banner { height: auto; dock: top; }
    #panes { height: 1fr; }
    #left { width: 3fr; }
    #stream { height: 1fr; border: round $primary; }
    #detail { height: 14; border: round $secondary; padding: 0 1; display: none; }
    #detail.open { display: block; }
    #state { width: 1fr; border: round $accent; padding: 0 1; }
    #inject { dock: bottom; display: none; }
    #inject.armed { display: block; }
    #filterbox { dock: bottom; display: none; }
    #filterbox.armed { display: block; }
    """
    BINDINGS: ClassVar = [
        ("q", "quit", "Quit"),
        ("p", "pause", "Pause"),
        ("r", "resume", "Resume"),
        ("i", "inject", "Inject"),
        ("x", "interrupt", "Interrupt"),
        ("a", "approve", "Approve"),
        ("d", "deny", "Deny"),
        ("v", "toggle_detail", "Detail"),
        ("j", "select_next", "Next ev"),
        ("k", "select_prev", "Prev ev"),
        ("slash", "filter", "Filter"),
        ("escape", "clear_or_close", "Clear"),
    ]

    def __init__(
        self,
        run_id: str,
        store: EventStore,
        bus: Bus,
        *,
        ring_size: int = 4000,
        max_lines: int = 5000,
        flush_interval: float = 0.03,
        poll_interval: float = 0.2,
        exit_when_finished: bool = False,
    ) -> None:
        super().__init__()
        self.run_id = run_id
        self._store = store
        self._bus = bus
        self._ring: deque[Event] = deque(maxlen=ring_size)
        self._events: list[Event] = []
        self._last_seq = -1
        self._turns = 0
        self._max_lines = max_lines
        self._flush_interval = flush_interval
        self._poll_interval = poll_interval
        self._exit_when_finished = exit_when_finished
        # Observability deepening: live token/cost tally, stream filter, and the
        # detail-pane selection (pinned by seq, stable as new events arrive).
        self._tally = TokenTally()
        self._filter = EventFilter()
        self._rerender = False
        self._detail_open = False
        self._detail_seq: int | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="banner")
        with Horizontal(id="panes"):
            with Vertical(id="left"):
                yield RichLog(id="stream", max_lines=self._max_lines, wrap=False, markup=False)
                yield RichLog(id="detail", wrap=True, markup=False)
            yield Static("connecting…", id="state")
        # Disabled (and hidden) until armed, so they never steal focus from the
        # app-level steering keybindings.
        yield Input(
            placeholder="inject a steering message, Enter to send…", id="inject", disabled=True
        )
        yield Input(
            placeholder="filter: type:<t> source:<s> free text… (empty clears)",
            id="filterbox",
            disabled=True,
        )
        yield Footer()

    def on_mount(self) -> None:
        self.title = "loom watch"
        self.sub_title = self.run_id
        self.set_interval(self._flush_interval, self._flush_ring)
        # Replay (Postgres) then live-tail (bus) in one thread worker; both are
        # blocking I/O and must stay off the UI thread.
        self.run_worker(self._attach_run, thread=True, exclusive=True, name="attach")

    def _attach_run(self) -> None:
        """Backfill via replay, then poll-tail the bus — worker thread only.

        Runs off the UI thread; every event is marshaled via ``post_message``.
        The tail polls :meth:`Bus.read_since` and checks the worker's cancel flag
        each cycle, so quitting the app stops it promptly (a blocking ``XREAD``
        can't be cancelled while parked). Both sources feed the UET-thread
        handler, which applies the :func:`dedup_merge` rule (drop any seq already
        seen) — so replay/tail overlap is harmless and gaps are not.
        """
        worker = get_current_worker()
        try:
            for ev in self._store.replay(self.run_id):
                self.post_message(_EventArrived(ev))
        except Exception:  # noqa: S110 - replay unavailable degrades to bus-only tail
            pass
        cursor = "0"
        while not worker.is_cancelled:
            try:
                batch = self._bus.read_since(self.run_id, last_id=cursor)
            except Exception:
                break
            for stream_id, ev in batch:
                cursor = stream_id
                self.post_message(_EventArrived(ev))
            if not self._bus.enabled:
                break
            time.sleep(self._poll_interval)
        self.post_message(_TailFinished())

    @on(_EventArrived)
    def _on_event(self, message: _EventArrived) -> None:
        ev = message.event
        if ev.seq <= self._last_seq:
            return
        self._last_seq = ev.seq
        self._events.append(ev)
        if ev.type is EventType.LLM_REQUESTED:
            self._turns += 1
        self._tally.add(ev)
        self._ring.append(ev)

    @on(_TailFinished)
    def _on_tail_finished(self, _message: _TailFinished) -> None:
        if self._exit_when_finished:
            self._flush_ring()
            self.exit()

    def _filtered_events(self) -> list[Event]:
        """The event list the stream/detail currently show (filter applied)."""
        if not self._filter.active:
            return self._events
        return [ev for ev in self._events if matches_filter(self._filter, ev)]

    def _flush_ring(self) -> None:
        """Per-frame coalesced flush: drain the ring in one batch.

        A filter change flips :attr:`_rerender`, which rebuilds the stream from
        the full in-memory log instead of appending — still one coalesced write
        pass per frame, never per event.
        """
        if not self._ring and not self._rerender:
            return
        stream = self.query_one("#stream", RichLog)
        if self._rerender:
            self._rerender = False
            self._ring.clear()  # everything is already in _events
            stream.clear()
            for ev in self._filtered_events():
                stream.write(event_line(ev))
        else:
            batch = list(self._ring)
            self._ring.clear()
            for ev in batch:
                if matches_filter(self._filter, ev):
                    stream.write(event_line(ev))
        state = project(self._events)
        self.query_one("#state", Static).update(state_report(state, self._turns, self._tally))
        self.query_one("#banner", Static).update(banner_text(state))
        if self._detail_open:
            self._update_detail()

    # --- event-detail pane + selection --------------------------------------- #

    def _update_detail(self) -> None:
        """Re-render the detail pane for the selected event (or a hint)."""
        pane = self.query_one("#detail", RichLog)
        pane.clear()
        ev = next((e for e in self._events if e.seq == self._detail_seq), None)
        if ev is None:
            pane.write(Text("no event selected — j/k to select", style="dim"))
            return
        pane.write(event_detail(ev, self._events))

    def _move_selection(self, step: int) -> None:
        seq = select_neighbor(self._filtered_events(), self._detail_seq, step)
        if seq is None:
            return
        self._detail_seq = seq
        if not self._detail_open:
            self._detail_open = True
            self.query_one("#detail", RichLog).add_class("open")
        self._update_detail()

    def action_select_next(self) -> None:
        self._move_selection(1)

    def action_select_prev(self) -> None:
        self._move_selection(-1)

    def action_toggle_detail(self) -> None:
        self._detail_open = not self._detail_open
        pane = self.query_one("#detail", RichLog)
        if self._detail_open:
            pane.add_class("open")
            if self._detail_seq is None:
                filtered = self._filtered_events()
                self._detail_seq = filtered[-1].seq if filtered else None
            self._update_detail()
        else:
            pane.remove_class("open")

    # --- filter/search box ---------------------------------------------------- #

    def action_filter(self) -> None:
        """Reveal + enable the filter input line and focus it."""
        box = self.query_one("#filterbox", Input)
        box.disabled = False
        box.add_class("armed")
        box.focus()

    @on(Input.Submitted, "#filterbox")
    def _on_filter_submitted(self, message: Input.Submitted) -> None:
        box = self.query_one("#filterbox", Input)
        box.remove_class("armed")
        box.disabled = True
        self.set_focus(None)
        self._filter = parse_filter(message.value)
        self._rerender = True
        self.sub_title = (
            f"{self.run_id} · filter: {message.value.strip()}"
            if self._filter.active
            else self.run_id
        )

    def action_clear_or_close(self) -> None:
        """Escape: disarm the filter box, else clear the filter, else close detail."""
        box = self.query_one("#filterbox", Input)
        if not box.disabled:
            box.value = ""
            box.remove_class("armed")
            box.disabled = True
            self.set_focus(None)
            return
        if self._filter.active:
            self._filter = EventFilter()
            self._rerender = True
            self.sub_title = self.run_id
            return
        if self._detail_open:
            self.action_toggle_detail()

    # --- steering: each action publishes a command, never mutates state ------ #

    def _steer(self, kind: CommandKind, payload: dict[str, object] | None = None) -> None:
        """Publish a steering command for this run (source = human)."""
        cmd = Command.new(self.run_id, kind, source="human", payload=payload or {})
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
        """Reveal + enable the inject input line and focus it."""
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
        inject.disabled = True  # unfocusable again → steering keys work
        self.set_focus(None)
        if text:
            self._steer(CommandKind.INJECT, {"message": text})


def watch(run_id: str, store: EventStore | None = None, bus: Bus | None = None) -> None:
    """Launch the watch TUI for ``run_id`` (builds a store + bus if not given)."""
    from loom.bus import Bus as _Bus
    from loom.store import EventStore as _EventStore

    app = WatchApp(run_id, store or _EventStore(), bus or _Bus())
    app.run()


def render_events(events: list[Event]) -> list[str]:
    """Plain-text render of an event list (used by the CLI replay printer)."""
    return [event_line(ev).plain for ev in events]
