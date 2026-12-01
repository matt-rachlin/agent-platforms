"""Slice 6 — history compaction: keep long runs coherent inside the window.

Compaction is a **projection concern** (context-package §2): the append-only
event log is NEVER mutated. When a run's live context approaches the model
window, the worker folds the older history into ``1 LLM summary + the most
recent ~20k tokens`` (any single tool output capped at ~16k tokens) and
continues from that *compacted view*, while the full history stays on disk.
The fold is recorded as a :data:`~loom.events.EventType.COMPACTED` fact
(``{summary_hash, replaced_from_seq, replaced_to_seq, tokens_before,
tokens_after}`` + the ``summary`` text itself, additively — the
:class:`~loom.events.Compacted` payload is ``extra="allow"`` for exactly
this), so a replay/resume reconstructs the identical compacted view.

Everything here is pure and offline-testable: :func:`compact_context` takes a
run's event log and an injectable ``summarize`` callable (tests pass a fake;
the worker wires an LLM-backed one), and returns a :class:`CompactedView`.
Token accounting uses the repo's ~4 chars/token estimate (same convention as
``loom.dashboard.estimate_tokens`` / ``loom.pipeline._estimate_tokens``).

Resume coherence: :func:`effective_history` applies the **latest** ``Compacted``
event to a log — the summary message stands in for seqs
``[replaced_from_seq, replaced_to_seq]`` and only events after
``replaced_to_seq`` contribute — and ``loom.worker.rebuild_messages`` builds on
it, so a compacted run resumes from the compacted view, never the raw history.
A re-compaction of an already-compacted log folds the prior summary into the
new one (``replaced_from_seq`` keeps pointing at the earliest original seq).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from loom.events import Event, EventType, typed_payload

# --------------------------------------------------------------------------- #
# Token accounting (~4 chars/token, the repo-wide coarse estimate)
# --------------------------------------------------------------------------- #

CHARS_PER_TOKEN = 4

#: Compact when the live context exceeds this fraction of the model window.
DEFAULT_COMPACTION_THRESHOLD = 0.9

#: Size of the verbatim recent-history tail kept alongside the summary.
DEFAULT_RECENT_TOKENS = 20_000

#: Cap on any single tool output in the compacted view.
DEFAULT_TOOL_OUTPUT_TOKENS = 16_000

#: ``messages -> summary text``. Injectable so tests need no LLM.
Summarizer = Callable[[list[dict[str, Any]]], str]

#: Marker prefixing the synthetic summary message in a compacted conversation.
SUMMARY_MARKER = "[conversation summary]"


def estimate_tokens(text: str) -> int:
    """Coarse token estimate for ``text`` (~4 chars/token, ceiling)."""
    if not text:
        return 0
    return -(-len(text) // CHARS_PER_TOKEN)


def message_tokens(message: Mapping[str, Any]) -> int:
    """Token estimate for one chat message (counts its full JSON form,
    so assistant ``tool_calls`` framing is accounted, not just ``content``)."""
    return estimate_tokens(json.dumps(message, default=str))


def context_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Token estimate for a whole conversation."""
    return sum(message_tokens(m) for m in messages)


def cap_tool_output(text: str, max_tokens: int = DEFAULT_TOOL_OUTPUT_TOKENS) -> str:
    """Cap a single tool output at ``max_tokens``, keeping the head.

    Mirrors the worker's dispatch-time ``_cap`` shape (head + an explicit
    truncation marker) so the model can tell the output was cut.
    """
    if estimate_tokens(text) <= max_tokens:
        return text
    keep = max_tokens * CHARS_PER_TOKEN
    return text[:keep] + f"\n…[compaction: truncated {len(text) - keep} chars]"


# --------------------------------------------------------------------------- #
# Event → message projection (the conversation-bearing subset of the log)
# --------------------------------------------------------------------------- #


def summary_message(summary: str) -> dict[str, Any]:
    """The synthetic message a compaction summary occupies in the conversation."""
    return {"role": "user", "content": f"{SUMMARY_MARKER}\n{summary}"}


def event_to_message(
    event: Event, *, tool_output_tokens: int | None = None
) -> dict[str, Any] | None:
    """Project one event to its chat message, or ``None`` if non-conversational.

    The same pragmatic mapping ``loom.worker.rebuild_messages`` has always used
    (goal → user, emitted messages → their role, LLM text → assistant,
    observations → a ``[tool observation]`` user message); factored here so the
    live compacted view and the resume path share one projection. With
    ``tool_output_tokens`` set, observations are capped at that many tokens.
    """
    p = typed_payload(event)
    match event.type:
        case EventType.RUN_STARTED:
            return {"role": "user", "content": p.goal}
        case EventType.MESSAGE_EMITTED:
            role = p.role if p.role in {"user", "assistant", "system"} else "user"
            return {"role": role, "content": p.text}
        case EventType.LLM_RESPONDED if p.text:
            return {"role": "assistant", "content": p.text}
        case EventType.OBSERVATION_RECEIVED:
            obs = str(p.observation)
            if tool_output_tokens is not None:
                obs = cap_tool_output(obs, tool_output_tokens)
            return {"role": "user", "content": f"[tool observation] {obs}"}
        case _:
            return None


def effective_history(
    events: Sequence[Event], *, tool_output_tokens: int | None = None
) -> list[tuple[int, dict[str, Any]]]:
    """The ``(seq, message)`` conversation a log projects to, post-compaction.

    Applies the **latest** ``Compacted`` event, if any: its summary message
    stands in for the replaced range (carrying ``replaced_from_seq`` as its
    seq, so a later re-compaction's range still reaches back to the earliest
    original event), and only conversation events with
    ``seq > replaced_to_seq`` follow it. A log with no ``Compacted`` event
    projects exactly as before this slice — byte-identical resume behavior.
    """
    latest: Event | None = None
    for ev in events:
        if ev.type is EventType.COMPACTED:
            latest = ev
    items: list[tuple[int, dict[str, Any]]] = []
    tail_events: Sequence[Event] = events
    if latest is not None:
        summary = str(latest.payload.get("summary", ""))
        from_seq = int(latest.payload.get("replaced_from_seq", 0))
        to_seq = int(latest.payload.get("replaced_to_seq", -1))
        items.append((from_seq, summary_message(summary)))
        tail_events = [e for e in events if e.seq > to_seq and e.id != latest.id]
    for ev in tail_events:
        msg = event_to_message(ev, tool_output_tokens=tool_output_tokens)
        if msg is not None:
            items.append((ev.seq, msg))
    return items


# --------------------------------------------------------------------------- #
# compact_context — the pure fold
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CompactedView:
    """Result of :func:`compact_context`.

    ``compacted=False`` means the history fit the budget (or was too short to
    split): ``messages`` is the uncompacted projection and no event should be
    emitted. ``compacted=True`` carries the ``summary + recent tail``
    conversation plus everything the ``Compacted`` fact records.
    """

    compacted: bool
    messages: list[dict[str, Any]]
    summary: str = ""
    summary_hash: str = ""
    replaced_from_seq: int = 0
    replaced_to_seq: int = 0
    tokens_before: int = 0
    tokens_after: int = 0

    def event_payload(self) -> dict[str, Any]:
        """The ``Compacted`` event payload (+ the ``summary`` text, additive)."""
        return {
            "summary_hash": self.summary_hash,
            "replaced_from_seq": self.replaced_from_seq,
            "replaced_to_seq": self.replaced_to_seq,
            "tokens_before": self.tokens_before,
            "tokens_after": self.tokens_after,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class CompactionConfig:
    """Opt-in compaction settings for a worker run (``None`` = off, the default).

    ``summarize=None`` makes the worker build an LLM-backed summarizer from its
    own client; tests inject a fake so no model is needed.
    """

    model_window: int
    threshold: float = DEFAULT_COMPACTION_THRESHOLD
    recent_tokens: int = DEFAULT_RECENT_TOKENS
    tool_output_tokens: int = DEFAULT_TOOL_OUTPUT_TOKENS
    summarize: Summarizer | None = None

    def ceiling(self) -> int:
        """The token count at which compaction fires."""
        return int(self.model_window * self.threshold)


def compact_context(
    events: Sequence[Event],
    *,
    model_window: int,
    summarize: Summarizer,
    threshold: float = DEFAULT_COMPACTION_THRESHOLD,
    recent_tokens: int = DEFAULT_RECENT_TOKENS,
    tool_output_tokens: int = DEFAULT_TOOL_OUTPUT_TOKENS,
    extra_tokens: int = 0,
    force: bool = False,
) -> CompactedView:
    """Fold a run's history into ``1 summary + the recent tail`` if over budget.

    Pure: reads the log (honoring any prior ``Compacted`` event via
    :func:`effective_history`), caps each tool output at ``tool_output_tokens``,
    and — when the projected conversation plus ``extra_tokens`` (the caller's
    system-prompt overhead) exceeds ``threshold * model_window`` — summarizes
    everything but the most recent ``recent_tokens`` worth of messages via the
    injected ``summarize``. The log itself is never touched; emitting the
    ``Compacted`` fact is the caller's job (see ``loom.worker``).

    ``force=True`` skips the ceiling check and compacts regardless (the worker
    uses it after measuring the *live* prompt, which can exceed the budget even
    when the capped event-view projection alone would not — e.g. a single huge
    tool output the cap already shrinks). A history of fewer than 2 messages is
    never compacted — there is nothing to split.
    """
    items = effective_history(events, tool_output_tokens=tool_output_tokens)
    msgs = [m for _, m in items]
    # `tokens_before` measures the UNCAPPED history — capping tool outputs is
    # part of compaction, so the before/after delta must account for it.
    tokens_before = context_tokens([m for _, m in effective_history(events)]) + extra_tokens
    ceiling = int(model_window * threshold)
    if (tokens_before <= ceiling and not force) or len(items) < 2:
        return CompactedView(
            compacted=False, messages=msgs, tokens_before=tokens_before, tokens_after=tokens_before
        )

    # Walk from the end, keeping the most recent ~recent_tokens verbatim.
    tail: list[tuple[int, dict[str, Any]]] = []
    budget = recent_tokens
    for seq, msg in reversed(items):
        cost = message_tokens(msg)
        if tail and cost > budget:
            break
        tail.append((seq, msg))
        budget -= cost
    tail.reverse()
    if len(tail) == len(items):
        # Everything fit the recent window yet the budget is still blown
        # (extra_tokens pressure): fold at least the oldest item.
        tail = tail[1:]
    head = items[: len(items) - len(tail)]

    summary = summarize([m for _, m in head])
    summary_hash = hashlib.sha256(summary.encode("utf-8")).hexdigest()
    new_messages = [summary_message(summary)] + [m for _, m in tail]
    tokens_after = context_tokens(new_messages) + extra_tokens
    return CompactedView(
        compacted=True,
        messages=new_messages,
        summary=summary,
        summary_hash=summary_hash,
        replaced_from_seq=head[0][0],
        replaced_to_seq=head[-1][0],
        tokens_before=tokens_before,
        tokens_after=tokens_after,
    )
