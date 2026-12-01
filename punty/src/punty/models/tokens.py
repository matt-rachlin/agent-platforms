"""Provider-neutral prompt token estimation.

The context engine budgets a prompt before any provider sees it, so it needs a token
count without a tokenizer. Ollama exposes no ``/api/tokenize``, and pulling a
model-specific BPE vocabulary into the control plane would tie the budget to one
provider, so the estimate stays a heuristic — but a *calibrated* one, with a stated
error band that the gateway then verifies against the provider's real
``prompt_eval_count``.

Underestimating is the dangerous direction — it is what lets a prompt overflow the
provider's window and be truncated in silence — so the estimator errs high. But *how
far* high is not a free parameter. An estimator that runs 77% high spends 77% of the
window it is protecting, and it also hides real truncation: a provider serving half its
loaded window returns ``prompt_eval_count`` at ``window/2``, and if the estimate may
legitimately sit 85% above the truth, that halving is indistinguishable from ordinary
estimator error. The overestimate band is therefore a correctness property of the
truncation detector, not only a comfort margin.

``lexeme_v2`` models what a byte-pair vocabulary actually merges, splitting letter runs
into three classes that behave very differently: ordinary words merge aggressively,
CamelCase identifiers merge into their component words, and opaque uppercase runs (the
base32 tail of a harness ID) barely merge at all. Its predecessor ``lexeme_v1`` charged
every capital-bearing run at the opaque rate, which is why identifier-dense source came
out 2x high.

Calibration (2026-08-11, ``qwen3:8b`` on the local Ollama daemon, measured as
``prompt_eval_count`` minus the chat-template overhead, over 24 corpora):

======================  ==========  ===========  ===========  ============  ============
corpus                  characters  real tokens  chars/token  ``lexeme_v1``  ``lexeme_v2``
======================  ==========  ===========  ===========  ============  ============
English prose                22080         3841         5.75          +73%          +29%
Markdown specification        9000         2086         4.31          +65%          +20%
Python source                24000         4495         5.34          +64%          +13%
TypeScript/API source        12000         2519         4.76          +63%          +20%
CamelCase identifiers        22279         5180         4.30         +115%          +30%
Opaque ALLCAPS runs           5199         3049         1.71          +26%           +5%
Harness IDs                  15199         8800         1.73          +36%          +25%
HTML reference               14000         4933         2.84          +23%           +8%
JSON Schema                  12000         2921         4.11          +19%           -5%
JSON event payloads          37471        16471         2.27          +12%           +0%
Timestamps/numbers           10600        10600         1.00           -6%           -6%
ISO dates                    11087        11087         1.00           -6%           -5%
package.json                  7316         3299         2.22           +7%          +11%
Mixed operator message       11493         4227         2.72          +21%           +6%
======================  ==========  ===========  ===========  ============  ============

Across the full 24-corpus calibration set ``lexeme_v2``'s worst overestimate is +30%
(against ``lexeme_v1``'s +73%) and its worst underestimate is -5.5% (unchanged). Held
out from the fit, seven further corpora — API source, test source, Makefile/justfile,
Cargo manifests, the event vocabulary, a ULID stream, and a mixed operator message —
scored +5% to +21% with no underestimate at all.

:data:`UNDERESTIMATE_TOLERANCE` rounds the underestimate to 10% and the budget
derivation reserves exactly that much headroom, so a prompt that fits the estimate fits
the real window. :data:`OVERESTIMATE_TOLERANCE` bounds the overestimate, and tightening
it is what makes a 2-slot provider's truncation detectable at all — see
:func:`~punty.models.gateway.ModelGateway._learn_context_slots`.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from punty.models.base import ChatMessage

#: Identifier recorded in every manifest, so a stored manifest states which estimator
#: produced its numbers and can be re-checked against a later calibration.
ESTIMATOR_ID = "lexeme_v2"

#: Measured worst-case *underestimate*, rounded up from ~5.5%. Budget derivation divides
#: the real context window by ``1 + UNDERESTIMATE_TOLERANCE`` so that an estimate which
#: fits the budget still fits the window when the estimator is running low.
UNDERESTIMATE_TOLERANCE = 0.10

#: Measured worst-case *overestimate*: +30% over the calibration corpus, +32% against a
#: live prose-heavy prompt. Used to judge whether an observed estimate/actual divergence
#: is ordinary estimator error or evidence of a defect such as provider-side truncation.
#:
#: This value is squeezed from both sides and the bounds are worth stating, because they
#: are what made the previous value dead code.
#:
#: *Lower bound* — it must exceed the estimator's real overestimate or an honest prompt
#: is reported as truncated. Measured worst is 1.32.
#:
#: *Upper bound* — truncation is only demonstrable when the smallest prompt consistent
#: with the estimate still exceeds what the provider evaluated. The largest estimate the
#: budget ever produces is ``window x (1 / 1.1) x (1 - output reservation)``, roughly
#: ``0.71 x window`` for a large route, so catching a provider that serves ``window / 2``
#: requires ``1 + OVERESTIMATE_TOLERANCE < 2 x 0.71 = 1.42``.
#:
#: The previous value of 0.85 sat far above that ceiling, which is exactly how a daemon
#: serving two sequence slots truncated every prompt and was certified
#: ``within_tolerance`` each time. 0.38 sits between the two bounds with margin on each
#: side, and was confirmed against a live 2-slot daemon: an estimate of 28 877 against a
#: ``prompt_eval_count`` of 20 301 is correctly called truncation, while an untruncated
#: 13 962-token estimate answered at 10 600 real tokens is correctly called noise.
#:
#: The margin here is genuinely narrow. It is a backstop, not the primary defence: the
#: authoritative window comes from the provider itself, via
#: :attr:`~punty.models.base.ModelCatalogEntry.loaded_context_tokens`, which
#: needs no estimator at all.
OVERESTIMATE_TOLERANCE = 0.38

#: Tokens a chat template spends framing one message (role markers and separators).
#: Measured at 5.0 for ``qwen3``'s template by differencing prompts that differ only in
#: message count; rounded up, because underestimating framing is the same failure as
#: underestimating content.
MESSAGE_OVERHEAD_TOKENS = 6

#: Fixed per-prompt template cost on top of the per-message overhead. Measured at 11 by
#: the same differencing, rounded up.
PROMPT_OVERHEAD_TOKENS = 12

_LEXEME = re.compile(r"[A-Za-z]+|[0-9]+|\s+|[^\sA-Za-z0-9]")

#: Characters per token inside a run of ordinary words — all lowercase, or a single
#: leading capital, which merges exactly as the lowercase form does.
_WORD_CHARS_PER_TOKEN = 6.0

#: Characters per token inside a CamelCase identifier. ``ModelCatalogEntry`` splits on
#: its internal capitals into words the vocabulary already holds, so it is far closer to
#: prose than to an opaque string — measured at 4.3 characters per token.
_CAMEL_CASE_CHARS_PER_TOKEN = 5.0

#: Characters per token inside an all-uppercase run with no lowercase at all: acronyms
#: and the base32 tails of harness IDs. Almost nothing merges here — measured at 1.71
#: characters per token for random uppercase, which is the case that must not be
#: underestimated.
_UPPERCASE_CHARS_PER_TOKEN = 1.6

#: Cost of one isolated punctuation or symbol character. Punctuation between words
#: merges with its neighbours, so it is worth well under a token...
_SYMBOL_TOKENS = 0.3

#: ...more when symbols run together, as they do in JSON and markup (``": "``, ``"},``),
#: where the merged pairs are their own vocabulary entries...
_SYMBOL_RUN_TOKENS = 0.7

#: ...and more again next to a digit run, where separators (``-``, ``:``, ``.`` in
#: timestamps and version strings) are emitted as their own tokens.
_SYMBOL_ADJACENT_TO_DIGIT_TOKENS = 0.8

#: A run of spaces between words costs nothing — it merges into the following word. Next
#: to a digit run it does not, because the digits do not merge with anything.
_SPACE_ADJACENT_TO_DIGIT_TOKENS = 0.5


def estimate_tokens(text: str) -> int:
    """Estimate the tokens ``text`` occupies, biased to overestimate.

    See the module docstring for the calibration corpus and error band.
    """

    if not text:
        return 0
    pieces = _LEXEME.findall(text)
    kinds = [_kind(piece) for piece in pieces]
    total = 0.0
    for index, (piece, kind) in enumerate(zip(pieces, kinds, strict=True)):
        if kind == "letters":
            total += math.ceil(len(piece) / _letter_density(piece))
        elif kind == "digits":
            # Measured at one token per digit for this model family.
            total += len(piece)
        elif kind == "space":
            # Newlines are their own token; runs of spaces merge into the next word,
            # unless what they sit next to is a digit run, which merges with nothing.
            newlines = piece.count("\n")
            total += newlines
            if len(piece) - newlines and _adjacent_to_digits(kinds, index):
                total += _SPACE_ADJACENT_TO_DIGIT_TOKENS
        elif kind == "symbol":
            if _adjacent_to_digits(kinds, index):
                total += _SYMBOL_ADJACENT_TO_DIGIT_TOKENS
            elif (index > 0 and kinds[index - 1] == "symbol") or (
                index + 1 < len(kinds) and kinds[index + 1] == "symbol"
            ):
                total += _SYMBOL_RUN_TOKENS
            else:
                total += _SYMBOL_TOKENS
        else:
            # Non-ASCII: one token per character is the safe bound for CJK and emoji.
            total += len(piece)
    return max(1, math.ceil(total))


def _letter_density(piece: str) -> float:
    """Characters per token for one run of letters, by how much of it can merge."""

    has_upper = any(character.isupper() for character in piece)
    if not has_upper:
        return _WORD_CHARS_PER_TOKEN
    if any(character.islower() for character in piece):
        # A capital only at the front is an ordinary capitalised word; capitals *inside*
        # the run are an identifier that splits into its component words.
        return (
            _CAMEL_CASE_CHARS_PER_TOKEN
            if any(character.isupper() for character in piece[1:])
            else _WORD_CHARS_PER_TOKEN
        )
    return _UPPERCASE_CHARS_PER_TOKEN


def _adjacent_to_digits(kinds: list[str], index: int) -> bool:
    return (index > 0 and kinds[index - 1] == "digits") or (
        index + 1 < len(kinds) and kinds[index + 1] == "digits"
    )


def _kind(piece: str) -> str:
    head = piece[0]
    if head.isspace():
        return "space"
    if not head.isascii():
        return "other"
    if head.isalpha():
        return "letters"
    if head.isdigit():
        return "digits"
    return "symbol"


def estimate_message_tokens(messages: list[ChatMessage]) -> int:
    """Estimate the content of a rendered prompt, using the manifest's estimator.

    Content only: this is the number that must agree with the sum of the manifest's
    per-source estimates. For what the prompt costs on the wire, which includes the
    chat template's framing, use :func:`estimate_prompt_tokens`.
    """

    return sum(estimate_tokens(message.content) for message in messages)


def estimate_prompt_tokens(messages: list[ChatMessage]) -> int:
    """Estimate the whole prompt, content plus chat-template framing.

    The template's role markers and separators are real prompt budget. Ignoring them
    is part of how a manifest could claim a prompt fit when it did not, so they are
    counted here and charged by the context engine when it packs sources.
    """

    if not messages:
        return 0
    return (
        estimate_message_tokens(messages)
        + MESSAGE_OVERHEAD_TOKENS * len(messages)
        + PROMPT_OVERHEAD_TOKENS
    )


def estimate_json_tokens(payload: Any) -> int:
    """Estimate a structure the provider serialises into the prompt for us.

    Tool definitions and response schemas never appear in ``messages``, but the
    provider renders them into the same window. A live execute turn measured 10 555
    prompt tokens against 6 925 estimated from the messages alone — the missing third
    was the tool schemas.
    """

    if not payload:
        return 0
    return estimate_tokens(json.dumps(payload, ensure_ascii=False, sort_keys=True))


#: Fixed cost of rendering a tool catalog into the prompt at all.
_TOOL_CATALOG_BASE_TOKENS = 250

#: Marginal cost of one further tool definition.
_TOOL_DEFINITION_TOKENS = 70

#: How far :func:`estimate_json_tokens` overshoots a repetitive tool catalog. A catalog
#: repeats ``"properties"``, ``"description"``, ``"type": "object"`` once per tool, and
#: a byte-pair vocabulary collapses those into single tokens, so the whole payload
#: tokenizes at ~7.7 characters per token where ordinary prose manages 5.7.
_TOOL_SCHEMA_DENSITY = 3


def estimate_tool_payload_tokens(tools: list[dict[str, Any]] | None) -> int:
    """Estimate what a tools payload costs in the prompt window.

    Measured against ``qwen3:8b`` by sending the harness tool catalog with a fixed
    message and differencing ``prompt_eval_count``:

    ====== ============ ==================
    tools  real tokens  this estimate
    ====== ============ ==================
    1               118                320
    5               530                600
    20            1 541              1 650
    71            4 676              5 303
    ====== ============ ==================

    Deliberately not the generic text estimator: serialising the same catalog and
    measuring it as text gives 15 911 tokens against a real 4 676, which is enough to
    reserve away most of a local model's window and refuse turns that would have fit.
    """

    if not tools:
        return 0
    per_tool = _TOOL_CATALOG_BASE_TOKENS + _TOOL_DEFINITION_TOKENS * len(tools)
    # A single tool with an unusually large schema is not covered by a per-tool
    # constant, so the text estimate still sets a floor once discounted for repetition.
    return max(per_tool, estimate_json_tokens(tools) // _TOOL_SCHEMA_DENSITY)


def estimate_request_tokens(
    messages: list[ChatMessage],
    tools: list[dict[str, Any]] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> int:
    """Everything one request puts in the model's window."""

    return (
        estimate_prompt_tokens(messages)
        + estimate_tool_payload_tokens(tools)
        + estimate_json_tokens(response_schema)
    )


def truncate_to_tokens(text: str, max_tokens: int, marker: str = "") -> str:
    """Return the longest prefix of ``text`` whose estimate fits ``max_tokens``.

    The estimator is not a fixed characters-per-token ratio, so the cut point is found
    by binary search over prefixes rather than by arithmetic. ``marker`` is appended
    within the budget when it fits, so a truncated source is visibly truncated to the
    model as well as in the manifest.
    """

    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    marker_tokens = estimate_tokens(marker) if marker else 0
    room = max_tokens - marker_tokens
    if room <= 0:
        # No space for the content plus its marker: keep the marker only if even that
        # fits, otherwise return nothing rather than overflow.
        return marker if marker_tokens <= max_tokens else ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle]) <= room:
            low = middle
        else:
            high = middle - 1
    return text[:low] + marker


#: Share of an elision budget given to the *end* of the text. Weighted past half on
#: purpose: an operator message states its subject at the top and its actual request at
#: the bottom, so the tail is the part whose loss makes the turn meaningless.
ELISION_TAIL_SHARE = 0.6

#: The tail is never squeezed below this, however small the budget, because a question
#: is short and losing it is the failure this whole function exists to prevent. When the
#: budget cannot even hold this, the caller is expected to refuse the turn rather than
#: send a stub.
MIN_ELISION_TAIL_TOKENS = 192

#: How far the cut point may be moved to land on whitespace instead of mid-word.
_BOUNDARY_SEARCH_CHARS = 120


@dataclass(frozen=True, slots=True)
class Elision:
    """The result of eliding the middle out of a text to fit a token budget."""

    text: str
    head_tokens: int
    tail_tokens: int
    dropped_tokens: int
    elided: bool


def elide_to_tokens(
    text: str,
    max_tokens: int,
    *,
    marker: str = "\n[ELIDED: {dropped} tokens removed from the middle]\n",
) -> Elision:
    """Fit ``text`` into ``max_tokens`` by removing its middle, not its end.

    Dropping the tail of an operator message is close to worthless: the instruction is
    almost always last, so a "successful" turn answers a prompt whose question was
    deleted. Both ends are therefore preserved and the gap between them is marked, so
    the model can see that material is missing and that what it is reading is not
    contiguous.

    ``marker`` is rendered with the number of tokens removed. Its cost is charged
    against the budget using the largest number it could ever carry, so the returned
    text fits whatever the final count turns out to be.
    """

    total = estimate_tokens(text)
    if max_tokens <= 0:
        return Elision(text="", head_tokens=0, tail_tokens=0, dropped_tokens=total, elided=True)
    if total <= max_tokens:
        return Elision(text=text, head_tokens=total, tail_tokens=0, dropped_tokens=0, elided=False)
    # The rendered marker can only shrink as ``dropped`` shrinks, so budgeting against
    # the widest possible value keeps the result inside ``max_tokens``.
    marker_tokens = estimate_tokens(marker.format(dropped=total))
    room = max_tokens - marker_tokens
    if room <= 0:
        return Elision(text="", head_tokens=0, tail_tokens=0, dropped_tokens=total, elided=True)
    tail_budget = max(min(room, MIN_ELISION_TAIL_TOKENS), math.ceil(room * ELISION_TAIL_SHARE))
    tail_budget = min(room, tail_budget)
    head_budget = room - tail_budget
    head = _longest_prefix(text, head_budget)
    tail = _longest_suffix(text[len(head) :], tail_budget)
    kept_head = estimate_tokens(head)
    kept_tail = estimate_tokens(tail)
    dropped = max(0, total - kept_head - kept_tail)
    return Elision(
        text=head + marker.format(dropped=dropped) + tail,
        head_tokens=kept_head,
        tail_tokens=kept_tail,
        dropped_tokens=dropped,
        elided=True,
    )


def _longest_prefix(text: str, max_tokens: int) -> str:
    """The longest prefix of ``text`` whose estimate fits, snapped to whitespace."""

    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    window = text[max(0, low - _BOUNDARY_SEARCH_CHARS) : low]
    trimmed = window.rstrip()
    if trimmed and len(trimmed) < len(window):
        return text[: low - (len(window) - len(trimmed))]
    boundary = window.rfind("\n")
    if boundary == -1:
        boundary = window.rfind(" ")
    if boundary > 0:
        return text[: max(0, low - _BOUNDARY_SEARCH_CHARS) + boundary]
    return text[:low]


def _longest_suffix(text: str, max_tokens: int) -> str:
    """The longest suffix of ``text`` whose estimate fits, snapped to whitespace."""

    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high) // 2
        if estimate_tokens(text[middle:]) <= max_tokens:
            high = middle
        else:
            low = middle + 1
    window = text[low : min(len(text), low + _BOUNDARY_SEARCH_CHARS)]
    stripped = window.lstrip()
    if stripped and len(stripped) < len(window):
        return text[low + (len(window) - len(stripped)) :]
    boundary = window.find("\n")
    if boundary == -1:
        boundary = window.find(" ")
    if boundary >= 0:
        return text[low + boundary + 1 :]
    return text[low:]


def within_tolerance(estimated: int, actual: int) -> bool:
    """Whether an estimate/actual pair is ordinary estimator error.

    ``actual`` materially exceeding ``estimated`` means the budget was computed from a
    number smaller than the real prompt. ``actual`` falling far below ``estimated``
    means the provider did not evaluate everything that was sent — provider-side
    truncation. Both are defects rather than noise, and the gateway reports them.
    """

    if actual <= 0 or estimated <= 0:
        return True
    if actual > estimated * (1 + UNDERESTIMATE_TOLERANCE):
        return False
    return actual >= estimated / (1 + OVERESTIMATE_TOLERANCE)


__all__ = [
    "ELISION_TAIL_SHARE",
    "ESTIMATOR_ID",
    "MESSAGE_OVERHEAD_TOKENS",
    "MIN_ELISION_TAIL_TOKENS",
    "OVERESTIMATE_TOLERANCE",
    "PROMPT_OVERHEAD_TOKENS",
    "UNDERESTIMATE_TOLERANCE",
    "Elision",
    "elide_to_tokens",
    "estimate_json_tokens",
    "estimate_message_tokens",
    "estimate_prompt_tokens",
    "estimate_request_tokens",
    "estimate_tool_payload_tokens",
    "estimate_tokens",
    "truncate_to_tokens",
    "within_tolerance",
]
