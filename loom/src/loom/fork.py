"""Replay & fork — time-travel over the event log (Slice 6).

The log IS the truth, so two what-if powers fall out of it almost for free:

* **Replay** — :func:`replay_run` reconstructs a run's full event history from
  the durable store (never the live bus, so it can never miss a committed
  fact — ADR-057) and folds it into the deterministic projection plus derived
  observability counts: events per type, LLM turns, cache-served turns, and
  fork provenance. ``loom replay <run_id>`` prints it; ``--json`` emits one
  event JSON per line for machine consumers.

* **Fork** — :func:`fork_run` creates a NEW run whose events ``0..at_seq``
  (inclusive) are copied from a parent, then appends a ``RunForked`` marker
  (payload ``{parent_run_id, forked_at_seq}``). Copies are re-identified (the
  ``id`` column is globally unique) with ``caused_by`` remapped onto the new
  ids and original timestamps preserved — but their ``request_hash`` is kept
  verbatim, which makes the fork cheap in the only currency that matters:

**R4 — zero token re-spend on the shared prefix.** LLM requests are
content-addressed (:func:`loom.events.content_hash`), and the store's
:meth:`~loom.store.EventStore.find_cached_response` resolves a request hash to
any prior ``LLMResponded`` across runs. Forking never consults a model (it
copies facts), and re-deriving the shared timeline through the worker with
``use_cache=True`` serves every prefix LLM turn from that cache — the copied
events in the forked run are themselves valid cache sources. Only the
divergent continuation past ``at_seq`` spends tokens. Tool results are never
cache-served (the worker's safety boundary); a re-derived prefix re-executes
its tools for real.

CLI wiring: :func:`register` mounts ``loom replay`` / ``loom fork`` onto the
typer app (called from :mod:`loom.cli`).
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass

import typer
from ulid import ULID

from loom.commands import FactStore
from loom.events import SOURCE_ORCHESTRATOR, Event, EventType
from loom.store import RunState, project

# --------------------------------------------------------------------------- #
# Fork
# --------------------------------------------------------------------------- #


def fork_run(
    store: FactStore,
    parent_run_id: str,
    at_seq: int,
    *,
    new_run_id: str | None = None,
    source: str = SOURCE_ORCHESTRATOR,
) -> str:
    """Fork ``parent_run_id`` at ``at_seq`` into a new run; return its id.

    The parent's events ``0..at_seq`` (inclusive) are copied into the new run in
    order, then a ``RunForked`` fact (``{parent_run_id, forked_at_seq}``) is
    appended as the fork marker — so the forked run's own log carries its full
    provenance and projects coherently on its own (the parent is context, not a
    dependency).

    Copy semantics:

    - **Fresh ids** — ``events.id`` is globally unique, so every copy is
      re-identified; ``caused_by`` links inside the copied prefix are remapped
      onto the new ids (a link to an event outside the prefix is kept as-is).
    - **Preserved** — ``type``, ``source``, ``payload``, ``timestamp``, and
      crucially ``request_hash``: the copies stay content-addressed, so a
      replay of the shared prefix is cache-served with zero token re-spend (R4).
    - **Store-assigned seq** — copies flow through ``append_event`` (the sole
      seq authority), landing at ``0..at_seq`` in the fresh run, with the
      ``RunForked`` marker at ``at_seq + 1``; each append also fans out on the
      bus, so a TUI attached to the new run sees its prefix arrive.

    Raises :class:`ValueError` for an unknown parent, an ``at_seq`` outside the
    parent's log, or a ``new_run_id`` that already has events.
    """
    parent = store.replay(parent_run_id)
    if not parent:
        raise ValueError(f"unknown run {parent_run_id!r} — nothing to fork")
    last_seq = parent[-1].seq
    if not 0 <= at_seq <= last_seq:
        raise ValueError(
            f"at_seq {at_seq} out of range for run {parent_run_id!r} (valid: 0..{last_seq})"
        )
    fork_id = new_run_id or f"run-{ULID()}"
    if store.replay(fork_id):
        raise ValueError(f"target run {fork_id!r} already has events — refusing to fork into it")

    id_map: dict[str, str] = {}
    fork_point: Event | None = None
    for ev in parent:
        if ev.seq > at_seq:
            break
        new_id = str(ULID())
        id_map[ev.id] = new_id
        copy = Event(
            id=new_id,
            run_id=fork_id,
            seq=0,  # placeholder; the store is the sole seq authority
            type=ev.type,
            source=ev.source,
            caused_by=id_map.get(ev.caused_by, ev.caused_by) if ev.caused_by else None,
            request_hash=ev.request_hash,
            timestamp=ev.timestamp,
            payload=dict(ev.payload),
        )
        fork_point = store.append_event(copy)

    marker = Event.new(
        fork_id,
        EventType.RUN_FORKED,
        source,
        {"parent_run_id": parent_run_id, "forked_at_seq": at_seq},
        caused_by=fork_point.id if fork_point is not None else None,
    )
    store.append_event(marker)
    return fork_id


# --------------------------------------------------------------------------- #
# Replay
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ForkPoint:
    """Provenance of one fork hop: the parent run + the copied prefix's end."""

    parent_run_id: str
    forked_at_seq: int


@dataclass
class ReplaySummary:
    """A run's reconstructed history + the derived observability counts.

    ``cached_turns`` counts the LLM turns served from the content-addressed
    cache — the turns that spent zero tokens (R4). ``fork`` is the run's own
    fork point (the *last* ``RunForked`` in the log — a fork-of-a-fork's copied
    prefix may carry an ancestor's marker), or ``None`` for an ordinary run.
    """

    run_id: str
    events: list[Event]
    state: RunState
    counts: dict[str, int]
    llm_turns: int
    cached_turns: int
    fork: ForkPoint | None


def replay_run(store: FactStore, run_id: str) -> ReplaySummary:
    """Reconstruct ``run_id``'s full history from the durable log.

    Deterministic — the same log always yields the same summary (the events in
    seq order, the folded :class:`~loom.store.RunState`, and the counts).
    An unknown run returns an empty summary (``events == []``) rather than
    raising, so callers can distinguish "no such run" cheaply.
    """
    events = store.replay(run_id)
    state = project(events)
    llm_responses = [ev for ev in events if ev.type is EventType.LLM_RESPONDED]
    fork: ForkPoint | None = None
    if state.parent_run_id is not None and state.forked_at_seq is not None:
        fork = ForkPoint(parent_run_id=state.parent_run_id, forked_at_seq=state.forked_at_seq)
    return ReplaySummary(
        run_id=run_id,
        events=events,
        state=state,
        counts=dict(Counter(ev.type.value for ev in events)),
        llm_turns=len(llm_responses),
        cached_turns=sum(1 for ev in llm_responses if ev.payload.get("cached") is True),
        fork=fork,
    )


def lineage(store: FactStore, run_id: str, *, max_depth: int = 32) -> list[ForkPoint]:
    """The fork ancestry of ``run_id``, nearest parent first.

    Walks ``RunForked`` provenance hop by hop (a fork of a fork yields a
    chain). Bounded by ``max_depth`` and cycle-guarded, so a corrupt log can
    never spin the walk forever. An unforked run returns ``[]``.
    """
    chain: list[ForkPoint] = []
    seen = {run_id}
    current = run_id
    for _ in range(max_depth):
        state = project(store.replay(current))
        if state.parent_run_id is None or state.forked_at_seq is None:
            break
        point = ForkPoint(parent_run_id=state.parent_run_id, forked_at_seq=state.forked_at_seq)
        chain.append(point)
        if point.parent_run_id in seen:
            break
        seen.add(point.parent_run_id)
        current = point.parent_run_id
    return chain


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (cli.py wires this in)
# --------------------------------------------------------------------------- #


def register(app: typer.Typer) -> None:
    """Mount the Slice-6 commands (``loom replay`` / ``loom fork``) on ``app``."""

    @app.command()
    def replay(
        run_id: str = typer.Argument(..., help="Run whose full event history to reconstruct."),
        json_lines: bool = typer.Option(
            False, "--json", help="Emit one event JSON per line (machine surface, no summary)."
        ),
    ) -> None:
        """Reconstruct a run's full event history from the durable log.

        The log IS the truth: this reads Postgres (never the live bus), prints
        every event in seq order, then the deterministic projection — status,
        fork provenance/lineage, and how many LLM turns were cache-served
        (zero token spend).
        """
        from loom.store import EventStore

        store = EventStore()
        summary = replay_run(store, run_id)
        if not summary.events:
            typer.echo(f"unknown run {run_id!r} — no events in the log", err=True)
            raise typer.Exit(code=1)

        if json_lines:
            for ev in summary.events:
                typer.echo(ev.model_dump_json())
            return

        for ev in summary.events:
            payload = json.dumps(ev.payload, default=str)
            if len(payload) > 80:
                payload = payload[:79] + "…"
            rhash = f" hash={ev.request_hash[:12]}" if ev.request_hash else ""
            typer.echo(f"seq={ev.seq:<4} {ev.type.value:20} src={ev.source:14}{rhash} {payload}")

        s = summary.state
        typer.echo("")
        typer.echo("projection:")
        if summary.fork is not None:
            typer.echo(
                f"  forked from  = {summary.fork.parent_run_id} @ seq {summary.fork.forked_at_seq}"
            )
            chain = lineage(store, run_id)
            if len(chain) > 1:
                trail = " → ".join(f"{p.parent_run_id}@{p.forked_at_seq}" for p in chain)
                typer.echo(f"  lineage      = {trail}")
        typer.echo(f"  status       = {s.status.value}")
        typer.echo(f"  agent        = {s.agent}")
        typer.echo(f"  goal         = {s.goal}")
        typer.echo(f"  events       = {s.event_count} (last_seq={s.last_seq})")
        typer.echo(
            f"  llm_turns    = {summary.llm_turns} "
            f"({summary.cached_turns} cache-served, zero token spend)"
        )
        typer.echo(f"  result       = {s.result!r}")

    @app.command()
    def fork(
        run_id: str = typer.Argument(..., help="Parent run to fork."),
        at: int = typer.Option(
            ..., "--at", help="Last parent seq copied into the fork (inclusive)."
        ),
    ) -> None:
        """Fork a run at a seq: copy events 0..at into a NEW run + mark RunForked.

        The copied prefix keeps its request hashes, so replaying it is served
        from the content-addressed cache with zero token re-spend; the new run
        diverges from there (what-if / time-travel).
        """
        from loom.bus import Bus
        from loom.store import EventStore

        store = EventStore(bus=Bus())
        store.ensure_schema()
        try:
            new_id = fork_run(store, run_id, at)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(f"forked {run_id} @ seq {at} → {new_id}")
        typer.echo(f"replay with : loom replay {new_id}")
        typer.echo(f"watch with  : loom watch {new_id}")
