"""Minimal, loom-local reliability statistics for the pipeline eval harness,
plus the pure token/cost/activity estimators the observability TUIs render.

Two reliability primitives, reimplemented from the lab's ``lab.analyze.stats``
(NOT imported — loom is standalone) with the same *semantics*, in stdlib only
(no numpy):

- :func:`bootstrap_ci` — a percentile bootstrap mean + 95% CI over a sample of
  values. Used to put an honest interval around an aggregate pass rate or a mean
  judge score, so a certification verdict is never read off a single point
  estimate.
- :func:`pass_hat_k` — the pass^k reliability statistic: the empirical
  probability that **all** of ``k`` random draws (without replacement) from a
  cell's seeds pass. Returns ``None`` (not ``0.0``) when ``k > n`` — the
  fail-closed *insufficient-data* semantics, matching the lab's corrected
  version (audit correctness #5): a cell that simply lacks seeds must not look
  identical to a cell that reliably fails.

These are the discipline the lab applies to deployable *agents*, made available
to certify deployable *pipelines* (ADR-065 §5 method invariant).

The observability estimators (:class:`TokenTally`, :func:`tally_events`,
:func:`activity_buckets`, :func:`sparkline`, …) are pure functions over the
frozen event model in :mod:`loom.events` — no store/bus/widget dependencies —
so ``loom watch`` and ``loom dashboard`` can fold them incrementally and the
tests can pin them headless.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from loom.events import Event, EventType


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated ``q``-quantile (``0 <= q <= 1``) of a sorted list."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[int(pos)]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def bootstrap_ci(
    values: Sequence[float],
    confidence: float = 0.95,
    n_resamples: int = 2000,
    seed: int | None = None,
) -> tuple[float, float, float]:
    """``(mean, lo, hi)`` percentile-bootstrap CI of the mean of ``values``.

    Draws ``n_resamples`` bootstrap replicates (resample-with-replacement of the
    same size as the sample), takes each replicate's mean, and reports the
    sample mean plus the ``confidence`` percentile interval of the replicate
    means. Booleans are accepted (``True``/``False`` → ``1.0``/``0.0``) so a pass
    rate can be interval-estimated directly.

    ``seed`` is optional but recommended for a reproducible report — pass a fixed
    integer and the interval is deterministic. An empty sample returns
    ``(0.0, 0.0, 0.0)``; a degenerate sample (all values equal) returns that
    value for all three (the interval collapses to a point, as it should).
    """
    vals = [float(v) for v in values]
    if not vals:
        return 0.0, 0.0, 0.0
    n = len(vals)
    mean = math.fsum(vals) / n
    rng = random.Random(seed)  # noqa: S311 - statistical resampling, not cryptographic
    replicate_means: list[float] = []
    for _ in range(n_resamples):
        total = 0.0
        for _ in range(n):
            total += vals[rng.randrange(n)]
        replicate_means.append(total / n)
    replicate_means.sort()
    alpha = (1.0 - confidence) / 2.0
    lo = _percentile(replicate_means, alpha)
    hi = _percentile(replicate_means, 1.0 - alpha)
    return mean, lo, hi


def pass_hat_k(passes: Sequence[bool], k: int) -> float | None:
    """pass^k — empirical P(all of ``k`` random draws without replacement pass).

    For a cell with ``n`` seeds of which ``m`` pass::

        pass^k = C(m, k) / C(n, k)      (k <= n)

    Returns ``None`` when ``k > n`` — the cell has fewer than ``k`` seeds, so
    pass^k is **not estimable** (INSUFFICIENT DATA). This is deliberately
    distinct from ``0.0`` (which means *unreliable*: enough seeds, but not all
    ``k`` drawn pass). Conflating the two would make a cell that merely lacks
    seeds look identical to one that reliably fails (the lab's audit correctness
    #5). ``k <= 0`` is invalid input and returns ``0.0`` defensively.
    """
    n = len(passes)
    if k <= 0:
        return 0.0
    if k > n:
        return None
    m = sum(1 for p in passes if p)
    if m < k:
        return 0.0
    return math.comb(m, k) / math.comb(n, k)


# --------------------------------------------------------------------------- #
# Token / cost estimators — pure over the frozen event model (2026-07-11)
# --------------------------------------------------------------------------- #

#: Coarse chars-per-token divisor for English-ish text. No usage field is on
#: the event yet, so every figure derived from this is an *estimate* (rendered
#: as ``~tokens``), never a billing number.
CHARS_PER_TOKEN = 4

#: ``model-name prefix → ($ per 1M prompt tokens, $ per 1M completion tokens)``.
#: Longest matching prefix wins (case-insensitive). Local/stub models are $0 —
#: the common case on this box; the API families give a ballpark for runs that
#: proxy out. Swap/extend via the ``prices`` argument of :func:`price_for_model`.
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "stub": (0.0, 0.0),
    "local": (0.0, 0.0),
    "ollama": (0.0, 0.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1": (2.00, 8.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-sonnet": (3.00, 15.00),
    "claude-opus": (15.00, 75.00),
    "claude": (3.00, 15.00),
    "deepseek": (0.27, 1.10),
    "gemini-2.0-flash": (0.10, 0.40),
}

#: Fallback rate for an unknown model (per 1M tokens). Deliberately non-zero so
#: an unrecognized *remote* model still shows a visible (if rough) spend signal.
DEFAULT_PRICE: tuple[float, float] = (1.00, 3.00)


def estimate_text_tokens(text: str) -> int:
    """≈``len(text)/4`` token estimate for a text blob (0 for empty)."""
    return len(text) // CHARS_PER_TOKEN


def estimate_prompt_tokens(ev: Event) -> int:
    """Estimated prompt tokens of an ``LLMRequested`` event (0 for other types).

    Sums the character length of each message's ``content`` — the same coarse
    ≈4-chars/token heuristic as :func:`estimate_text_tokens`.
    """
    if ev.type is not EventType.LLM_REQUESTED:
        return 0
    messages = ev.payload.get("messages", [])
    if not isinstance(messages, list):
        return 0
    chars = sum(len(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
    return chars // CHARS_PER_TOKEN


def estimate_completion_tokens(ev: Event) -> int:
    """Estimated completion tokens of an ``LLMResponded`` (0 for other types).

    Counts the response text plus the serialized tool-call arguments — a
    tool-call-only turn still spent tokens.
    """
    if ev.type is not EventType.LLM_RESPONDED:
        return 0
    chars = len(str(ev.payload.get("text", "")))
    tool_calls = ev.payload.get("tool_calls", [])
    if isinstance(tool_calls, list):
        for call in tool_calls:
            if isinstance(call, dict):
                chars += len(str(call.get("name", ""))) + len(str(call.get("arguments", "")))
    return chars // CHARS_PER_TOKEN


def price_for_model(
    model: str, prices: dict[str, tuple[float, float]] | None = None
) -> tuple[float, float]:
    """``($/1M prompt, $/1M completion)`` for ``model`` — longest prefix wins.

    Case-insensitive prefix match against ``prices`` (default
    :data:`MODEL_PRICES`); an unmatched model gets :data:`DEFAULT_PRICE`.
    """
    table = MODEL_PRICES if prices is None else prices
    key = model.lower()
    best: str | None = None
    for prefix in table:
        if key.startswith(prefix.lower()) and (best is None or len(prefix) > len(best)):
            best = prefix
    return table[best] if best is not None else DEFAULT_PRICE


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    prices: dict[str, tuple[float, float]] | None = None,
) -> float:
    """Estimated USD cost of ``prompt_tokens`` in + ``completion_tokens`` out."""
    rate_in, rate_out = price_for_model(model, prices)
    return (prompt_tokens * rate_in + completion_tokens * rate_out) / 1_000_000.0


@dataclass
class TokenTally:
    """Incremental token/cost accumulator over a run's LLM events.

    Fold events in with :meth:`add` as they land (the TUIs' hot path) or build
    one from a whole log with :func:`tally_events` — both yield the same tally.
    A cache-served ``LLMResponded`` (payload ``cached: true``) counts its tokens
    (they entered the context) but adds **zero cost** and increments
    :attr:`cached_responses` — a replay that spends nothing must look like one.
    """

    tokens_in: int = 0
    tokens_out: int = 0
    requests: int = 0
    responses: int = 0
    cached_responses: int = 0
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    def add(self, ev: Event) -> None:
        """Fold one event in (non-LLM events are a no-op)."""
        if ev.type is EventType.LLM_REQUESTED:
            tokens = estimate_prompt_tokens(ev)
            self.tokens_in += tokens
            self.requests += 1
            self.cost_usd += estimate_cost_usd(str(ev.payload.get("model", "")), tokens, 0)
        elif ev.type is EventType.LLM_RESPONDED:
            tokens = estimate_completion_tokens(ev)
            self.tokens_out += tokens
            self.responses += 1
            if bool(ev.payload.get("cached", False)):
                self.cached_responses += 1
            else:
                self.cost_usd += estimate_cost_usd(str(ev.payload.get("model", "")), 0, tokens)


def tally_events(events: Iterable[Event]) -> TokenTally:
    """Fold a whole event log into a fresh :class:`TokenTally`."""
    tally = TokenTally()
    for ev in events:
        tally.add(ev)
    return tally


# --------------------------------------------------------------------------- #
# Activity timeline — bucket counts + sparkline
# --------------------------------------------------------------------------- #

#: Eight block glyphs, lowest→highest — the sparkline alphabet.
SPARK_CHARS = "▁▂▃▄▅▆▇█"


def activity_buckets(
    times: Sequence[float],
    *,
    now: float,
    window_s: float = 120.0,
    n_buckets: int = 20,
) -> list[int]:
    """Event counts per time bucket over the trailing window ``[now-window, now]``.

    ``times`` are POSIX timestamps (any order); events outside the window are
    dropped. The last bucket is the most recent. Pure — the caller supplies
    ``now`` so a test (or a replay view) can pin the clock.
    """
    if n_buckets <= 0 or window_s <= 0:
        return []
    counts = [0] * n_buckets
    start = now - window_s
    per_bucket = window_s / n_buckets
    for t in times:
        if t < start or t > now:
            continue
        idx = min(int((t - start) / per_bucket), n_buckets - 1)
        counts[idx] += 1
    return counts


def sparkline(counts: Sequence[int]) -> str:
    """Render bucket counts as a block-glyph sparkline (``""`` for no buckets).

    Zero maps to the lowest glyph; the max count maps to the highest; the rest
    scale linearly. An all-zero window renders as a flat baseline.
    """
    if not counts:
        return ""
    peak = max(counts)
    if peak <= 0:
        return SPARK_CHARS[0] * len(counts)
    top = len(SPARK_CHARS) - 1
    return "".join(
        SPARK_CHARS[min((c * top + peak - 1) // peak, top) if c > 0 else 0] for c in counts
    )
