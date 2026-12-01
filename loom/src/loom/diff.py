"""Run-to-run diff — where did two timelines split, and what changed?

The log IS the truth, so comparing two runs is comparing two ordered fact
lists. :func:`diff_runs` aligns run A's and run B's replayed logs and
classifies every position as ``same`` / ``changed`` / ``only_in_a`` /
``only_in_b``, pinpointing the **divergence point** — the first position where
the runs stop matching. The prime customers are the fork model (a fork shares
an identical copied prefix with its parent up to the fork seq — the diff shows
that prefix as ``same`` and the ``RunForked`` marker + continuation as
``only_in_b``) and eval re-runs of the same goal.

Alignment algorithm — **longest common prefix, then a step-keyed LCS over the
tails**:

1. **LCP** (O(n), the fork fast path): walk both logs in seq order while the
   *content keys* match; every matched position is ``same``. This alone nails
   the fork/replay contract and yields the divergence point.
2. **LCS over the tails** on *step keys* (the logical-step identity): re-syncs
   the walk after an interleaved divergence, so one changed turn mid-run
   doesn't cascade every later event into ``only_in_*``. LCS-matched pairs are
   ``same`` when their content keys also match, else ``changed`` (same logical
   step, different content — e.g. the same tool request answered with a
   different result). Unmatched stretches between LCS anchors are paired
   positionally: a position where both runs hold an event of the same type is
   ``changed`` (same prompt-position, different content — e.g. a set-model
   steered turn); everything else is ``only_in_a`` / ``only_in_b``. Oversized
   tails (> :data:`_LCS_CELL_CAP` DP cells) skip the LCS and go straight to
   positional pairing — still correct classification, just without re-sync.

Content comparison is deterministic and envelope-blind: volatile fields
(``id``, ``timestamp``, ``seq``, ``caused_by`` — fork copies remint all of
these) never participate. Events compare on ``(type, source, salient
payload)``; for LLM/tool request events the ``request_hash`` (SHA-256 of the
canonical payload, shared across runs by construction) IS the content key, and
responses use the ``request_hash`` they carry as their *step* identity while
comparing content on the payload minus the cache-serve markers (``cached`` /
``cache_source_run`` — a cache-served turn is the same fact as its original).

Summaries: counts per class, the estimated token delta (the
:mod:`loom.stats` ≈4-chars/token estimators — no usage field is on the event),
which turns used a different model (the wave-2 ``set_model`` steering surface),
and per-turn message/tool divergence counts.

CLI wiring: :func:`register` mounts ``loom diff <run_a> <run_b> [--json]
[--context N]`` onto the typer app (called from :mod:`loom.cli`).
"""

from __future__ import annotations

import json
from typing import Any, Literal

import typer
from pydantic import BaseModel, ConfigDict

from loom.commands import FactStore
from loom.events import REQUEST_TYPES, RESPONSE_TYPES, Event, EventType, content_hash
from loom.stats import tally_events

# --------------------------------------------------------------------------- #
# Content identity — deterministic, envelope-blind
# --------------------------------------------------------------------------- #

#: Payload keys that vary between two logically-identical events and must not
#: count as content: a cache-served ``LLMResponded`` is the same fact as the
#: original response it was served from.
_VOLATILE_PAYLOAD_KEYS: dict[EventType, frozenset[str]] = {
    EventType.LLM_RESPONDED: frozenset({"cached", "cache_source_run"}),
}

#: DP-cell budget for the tail LCS; beyond it alignment falls back to pure
#: positional pairing (correct classes, no re-sync after a divergence).
_LCS_CELL_CAP = 1_000_000


def _salient_payload(ev: Event) -> dict[str, Any]:
    """The payload minus the per-type volatile keys (what content compares on)."""
    drop = _VOLATILE_PAYLOAD_KEYS.get(ev.type, frozenset())
    return {k: v for k, v in ev.payload.items() if k not in drop}


def _content_key(ev: Event) -> tuple[str, str, str]:
    """Full-content identity: ``(type, source, hash(salient payload))``.

    Two events with equal content keys are the same fact for diff purposes —
    envelope fields (id/seq/timestamp/caused_by) deliberately excluded.
    """
    return (ev.type.value, ev.source, content_hash(_salient_payload(ev)))


def _step_key(ev: Event) -> tuple[str, str, str]:
    """Logical-step identity — what the LCS aligns on.

    For LLM/tool requests the ``request_hash`` IS the canonical content key
    (SHA-256 of the payload, shared across runs). A response reuses the
    ``request_hash`` of the request it answers, so two answers to the *same*
    request align as one step even when their results differ (→ ``changed``).
    Everything else falls back to the content key.
    """
    if (ev.type in REQUEST_TYPES or ev.type in RESPONSE_TYPES) and ev.request_hash is not None:
        return (ev.type.value, ev.source, ev.request_hash)
    return _content_key(ev)


# --------------------------------------------------------------------------- #
# Result models — frozen; the machine surface of `loom diff --json`
# --------------------------------------------------------------------------- #

DiffKind = Literal["same", "changed", "only_in_a", "only_in_b"]


class DiffEntry(BaseModel):
    """One aligned position of the diff walk."""

    model_config = ConfigDict(frozen=True)

    index: int
    kind: DiffKind
    type: str
    a_seq: int | None = None
    b_seq: int | None = None
    #: Human summary of what changed (``changed`` entries only).
    detail: str = ""
    #: Truncated payload snippet of the representative event (rendering aid).
    snippet: str = ""


class ModelDelta(BaseModel):
    """A turn where the two runs consulted different models (set-model steering)."""

    model_config = ConfigDict(frozen=True)

    index: int
    type: str
    a_seq: int
    b_seq: int
    model_a: str
    model_b: str


class DivergencePoint(BaseModel):
    """The first aligned position where the two runs stop matching."""

    model_config = ConfigDict(frozen=True)

    index: int
    kind: DiffKind
    a_seq: int | None = None
    b_seq: int | None = None


class RunDiff(BaseModel):
    """The full run-to-run diff: aligned entries + divergence point + deltas."""

    model_config = ConfigDict(frozen=True)

    run_a: str
    run_b: str
    len_a: int
    len_b: int
    entries: tuple[DiffEntry, ...]
    #: Per-class counts over ``entries`` (every class present, zero-filled).
    counts: dict[str, int]
    identical: bool
    divergence: DivergencePoint | None
    #: Estimated total tokens per run (loom.stats ≈4-chars/token) + B-minus-A delta.
    tokens_a: int
    tokens_b: int
    token_delta: int
    #: Models consulted per run, in first-use order (LLM request payloads).
    models_a: tuple[str, ...]
    models_b: tuple[str, ...]
    model_deltas: tuple[ModelDelta, ...]
    #: Non-``same`` entry counts for the conversation/tool surfaces.
    message_divergences: int
    tool_divergences: int
    llm_divergences: int


# --------------------------------------------------------------------------- #
# Alignment
# --------------------------------------------------------------------------- #


def _lcs_pairs(
    keys_a: list[tuple[str, str, str]], keys_b: list[tuple[str, str, str]]
) -> list[tuple[int, int]]:
    """Index pairs of a longest common subsequence of the two key lists.

    Classic O(n·m) DP; ascending in both indexes. Returns ``[]`` when either
    side is empty or the DP table would exceed :data:`_LCS_CELL_CAP` cells
    (caller falls back to positional pairing).
    """
    n, m = len(keys_a), len(keys_b)
    if n == 0 or m == 0 or n * m > _LCS_CELL_CAP:
        return []
    # dp[i][j] = LCS length of keys_a[i:], keys_b[j:]
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        row, below = dp[i], dp[i + 1]
        for j in range(m - 1, -1, -1):
            if keys_a[i] == keys_b[j]:
                row[j] = below[j + 1] + 1
            else:
                row[j] = max(below[j], row[j + 1])
    pairs: list[tuple[int, int]] = []
    i = j = 0
    while i < n and j < m:
        if keys_a[i] == keys_b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _snippet(ev: Event, width: int = 60) -> str:
    text = json.dumps(ev.payload, default=str)
    return text if len(text) <= width else text[: width - 1] + "…"


def _changed_detail(a: Event, b: Event) -> str:
    """Human summary of which salient fields differ between a changed pair."""
    parts: list[str] = []
    pa, pb = _salient_payload(a), _salient_payload(b)
    model_a, model_b = str(pa.get("model", "")), str(pb.get("model", ""))
    if model_a != model_b:
        parts.append(f"model: {model_a or '?'} → {model_b or '?'}")
    for key in sorted(set(pa) | set(pb)):
        if key == "model":
            continue
        if pa.get(key) != pb.get(key):
            parts.append(f"{key} differs")
    if a.source != b.source:
        parts.append(f"source: {a.source} → {b.source}")
    return "; ".join(parts) or "payload differs"


class _Builder:
    """Accumulates entries + model deltas during the alignment walk."""

    def __init__(self) -> None:
        self.entries: list[DiffEntry] = []
        self.model_deltas: list[ModelDelta] = []

    def matched(self, a: Event, b: Event) -> None:
        """A pair holding the same position: ``same`` or ``changed``."""
        index = len(self.entries)
        if _content_key(a) == _content_key(b):
            self.entries.append(
                DiffEntry(
                    index=index,
                    kind="same",
                    type=a.type.value,
                    a_seq=a.seq,
                    b_seq=b.seq,
                    snippet=_snippet(a),
                )
            )
            return
        model_a = str(a.payload.get("model", ""))
        model_b = str(b.payload.get("model", ""))
        if model_a != model_b and (model_a or model_b):
            self.model_deltas.append(
                ModelDelta(
                    index=index,
                    type=a.type.value,
                    a_seq=a.seq,
                    b_seq=b.seq,
                    model_a=model_a,
                    model_b=model_b,
                )
            )
        self.entries.append(
            DiffEntry(
                index=index,
                kind="changed",
                type=a.type.value,
                a_seq=a.seq,
                b_seq=b.seq,
                detail=_changed_detail(a, b),
                snippet=_snippet(b),
            )
        )

    def only(self, ev: Event, side: Literal["a", "b"]) -> None:
        kind: DiffKind = "only_in_a" if side == "a" else "only_in_b"
        self.entries.append(
            DiffEntry(
                index=len(self.entries),
                kind=kind,
                type=ev.type.value,
                a_seq=ev.seq if side == "a" else None,
                b_seq=ev.seq if side == "b" else None,
                snippet=_snippet(ev),
            )
        )

    def gap(self, gap_a: list[Event], gap_b: list[Event]) -> None:
        """Positionally pair an unmatched stretch between LCS anchors.

        Same-type events at the same gap offset are the same logical position
        with different content (``changed``); the rest are one-sided.
        """
        for offset in range(max(len(gap_a), len(gap_b))):
            a = gap_a[offset] if offset < len(gap_a) else None
            b = gap_b[offset] if offset < len(gap_b) else None
            if a is not None and b is not None:
                if a.type is b.type:
                    self.matched(a, b)
                else:
                    self.only(a, "a")
                    self.only(b, "b")
            elif a is not None:
                self.only(a, "a")
            elif b is not None:
                self.only(b, "b")


def _models_used(events: list[Event]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for ev in events:
        if ev.type is EventType.LLM_REQUESTED:
            model = str(ev.payload.get("model", ""))
            if model:
                seen.setdefault(model, None)
    return tuple(seen)


def diff_runs(store: FactStore, run_a: str, run_b: str) -> RunDiff:
    """Diff two runs' event logs: alignment, divergence point, and deltas.

    Deterministic — the same pair of logs always yields the same diff. Raises
    :class:`ValueError` when either run has no events (unknown run).
    """
    events_a = store.replay(run_a)
    events_b = store.replay(run_b)
    if not events_a:
        raise ValueError(f"unknown run {run_a!r} — no events in the log")
    if not events_b:
        raise ValueError(f"unknown run {run_b!r} — no events in the log")

    builder = _Builder()

    # 1. Longest common prefix on full content — the fork fast path.
    prefix = 0
    while (
        prefix < len(events_a)
        and prefix < len(events_b)
        and _content_key(events_a[prefix]) == _content_key(events_b[prefix])
    ):
        builder.matched(events_a[prefix], events_b[prefix])
        prefix += 1

    # 2. Step-keyed LCS over the tails, positional pairing in the gaps.
    tail_a, tail_b = events_a[prefix:], events_b[prefix:]
    anchors = _lcs_pairs([_step_key(e) for e in tail_a], [_step_key(e) for e in tail_b])
    pos_a = pos_b = 0
    for ia, ib in anchors:
        builder.gap(tail_a[pos_a:ia], tail_b[pos_b:ib])
        builder.matched(tail_a[ia], tail_b[ib])
        pos_a, pos_b = ia + 1, ib + 1
    builder.gap(tail_a[pos_a:], tail_b[pos_b:])

    entries = tuple(builder.entries)
    counts = dict.fromkeys(("same", "changed", "only_in_a", "only_in_b"), 0)
    for entry in entries:
        counts[entry.kind] += 1
    divergence = next(
        (
            DivergencePoint(index=e.index, kind=e.kind, a_seq=e.a_seq, b_seq=e.b_seq)
            for e in entries
            if e.kind != "same"
        ),
        None,
    )

    def _divergent(*types: EventType) -> int:
        names = {t.value for t in types}
        return sum(1 for e in entries if e.kind != "same" and e.type in names)

    tokens_a = tally_events(events_a).total_tokens
    tokens_b = tally_events(events_b).total_tokens
    return RunDiff(
        run_a=run_a,
        run_b=run_b,
        len_a=len(events_a),
        len_b=len(events_b),
        entries=entries,
        counts=counts,
        identical=divergence is None,
        divergence=divergence,
        tokens_a=tokens_a,
        tokens_b=tokens_b,
        token_delta=tokens_b - tokens_a,
        models_a=_models_used(events_a),
        models_b=_models_used(events_b),
        model_deltas=tuple(builder.model_deltas),
        message_divergences=_divergent(EventType.MESSAGE_EMITTED),
        tool_divergences=_divergent(EventType.TOOL_REQUESTED, EventType.TOOL_RESPONDED),
        llm_divergences=_divergent(EventType.LLM_REQUESTED, EventType.LLM_RESPONDED),
    )


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #

_MARKS: dict[str, str] = {"same": "=", "changed": "~", "only_in_a": "-", "only_in_b": "+"}


def _seq_label(entry: DiffEntry) -> str:
    a = str(entry.a_seq) if entry.a_seq is not None else "·"
    b = str(entry.b_seq) if entry.b_seq is not None else "·"
    return f"a:{a:>4} b:{b:>4}"


def _visible_indexes(entries: tuple[DiffEntry, ...], context: int) -> set[int]:
    """Entry indexes to render: every non-``same`` entry ± ``context`` neighbors."""
    visible: set[int] = set()
    for entry in entries:
        if entry.kind != "same":
            lo = max(0, entry.index - context)
            hi = min(len(entries) - 1, entry.index + context)
            visible.update(range(lo, hi + 1))
    return visible


def render_diff(diff: RunDiff, *, context: int = 3) -> str:
    """The human rendering of a :class:`RunDiff` (what ``loom diff`` prints).

    Unified-diff-flavored: ``=`` same, ``~`` changed (with what changed),
    ``-``/``+`` one-sided; runs of ``same`` entries further than ``context``
    from any divergence collapse into a one-line ellipsis. A negative
    ``context`` shows everything.
    """
    lines = [
        f"diff {diff.run_a} ↔ {diff.run_b}",
        f"  events    : a={diff.len_a}  b={diff.len_b}",
        "  counts    : " + "  ".join(f"{kind}={diff.counts[kind]}" for kind in _MARKS),
    ]
    if diff.divergence is None:
        lines.append(f"  divergence: none — the runs are identical ({diff.len_a} events)")
    else:
        d = diff.divergence
        a = str(d.a_seq) if d.a_seq is not None else "·"
        b = str(d.b_seq) if d.b_seq is not None else "·"
        lines.append(f"  divergence: entry {d.index} ({d.kind}) at a seq {a} / b seq {b}")
    lines.append(
        f"  tokens    : a≈{diff.tokens_a}  b≈{diff.tokens_b}  delta={diff.token_delta:+d} (estimated)"
    )
    lines.append(
        f"  models    : a=[{', '.join(diff.models_a) or '-'}]  b=[{', '.join(diff.models_b) or '-'}]"
    )
    for delta in diff.model_deltas:
        lines.append(
            f"  model Δ   : entry {delta.index} {delta.type}: "
            f"{delta.model_a or '?'} → {delta.model_b or '?'}"
        )
    lines.append(
        "  divergent : "
        f"messages={diff.message_divergences}  tools={diff.tool_divergences}  "
        f"llm={diff.llm_divergences}"
    )
    if diff.identical:
        return "\n".join(lines)

    lines.append("")
    visible = (
        set(range(len(diff.entries))) if context < 0 else _visible_indexes(diff.entries, context)
    )
    hidden = 0
    for entry in diff.entries:
        if entry.index not in visible:
            hidden += 1
            continue
        if hidden:
            lines.append(f"  … {hidden} identical events …")
            hidden = 0
        detail = f"  ({entry.detail})" if entry.detail else ""
        lines.append(
            f"  {_MARKS[entry.kind]} {_seq_label(entry)} {entry.type:20} {entry.snippet}{detail}"
        )
    if hidden:
        lines.append(f"  … {hidden} identical events …")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (cli.py wires this in)
# --------------------------------------------------------------------------- #


def register(app: typer.Typer) -> None:
    """Mount ``loom diff <run_a> <run_b> [--json] [--context N]`` on ``app``."""

    @app.command()
    def diff(
        run_a: str = typer.Argument(..., help="Baseline run (the fork parent / original)."),
        run_b: str = typer.Argument(..., help="Run to compare against the baseline."),
        json_out: bool = typer.Option(
            False, "--json", help="Emit the full RunDiff as JSON (machine surface)."
        ),
        context: int = typer.Option(
            3, "--context", help="Same-events of context around each divergence (<0 = all)."
        ),
    ) -> None:
        """Diff two runs' event logs: shared prefix, divergence point, deltas.

        Aligns the replayed logs (content-addressed on ``request_hash`` for
        LLM/tool events), classifies every position as same/changed/one-sided,
        and reports the first divergence plus token and model deltas — the
        fork-vs-parent / re-run-vs-original comparison surface.
        """
        from loom.store import EventStore

        store = EventStore()
        try:
            result = diff_runs(store, run_a, run_b)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        if json_out:
            typer.echo(result.model_dump_json())
            return
        typer.echo(render_diff(result, context=context))
