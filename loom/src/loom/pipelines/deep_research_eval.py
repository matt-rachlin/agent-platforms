"""Pre-registered eval suite for ``deep-research`` (ADR-065 §5).

This is *the pre-registration* that certifies the fourth reference pipeline — an
iterative deepen-LOOP workflow, a NEW control shape distinct from the fan-out
pipelines. A frozen set of research questions across distinct domains, each with
deterministic acceptance checks + a judge check, and the gates the pipeline must
clear for a CERTIFIED verdict. Registered once (import side effect) and run by
``loom pipeline eval`` — a demo run does not certify; clearing this suite over N
seeds does.

Per-case checks:
  * DETERMINISTIC — output validates against a schema tightened per case so
    ``rounds_used`` is in ``[1, max_rounds]`` (:func:`_bounded_schema`); the two
    round-1 gap phrases survive into the final ``answer`` (the deepen worker
    quotes each gap verbatim — :class:`SerializedFieldContains`); both artifacts
    exist and are non-empty; the answer clears a length floor.
  * JUDGE — an LLM-as-judge rates *answer quality* 1-5 against a pre-registered
    rubric. The judge MUST be cross-family with the synthesis model.

Gates: deterministic checks pass 100% (``1.0``); mean judge score ``>= 3.5``;
pass^4 reliability at threshold ``1.0``.
"""

from __future__ import annotations

import copy
from typing import Any

from loom.eval import (
    ArtifactPresent,
    Check,
    EvalCase,
    EvalSuite,
    Gates,
    JudgeCheck,
    LengthBounds,
    SchemaCheck,
    SerializedFieldContains,
    register_suite,
)
from loom.pipelines.deep_research import (
    GAP_PHRASE_A,
    GAP_PHRASE_B,
    OUTPUT_SCHEMA,
    PIPELINE_NAME,
    SPEC,
)

#: The pre-registered answer-quality rubric (frozen once the suite runs —
#: judge-calibration §2). Scored 1-5 by a cross-family LLM judge.
ANSWER_RUBRIC = (
    "Does the final answer address the research question with concrete, coherent "
    "content, including the specifics surfaced during deepening? "
    "5 = a coherent, specific, well-structured answer that resolves the gaps; "
    "3 = a partial answer, some specifics missing or loosely organized; "
    "1 = incoherent, off-topic, or missing the substance the question demands."
)

#: Minimum final-answer length (chars) — a deepened answer, not a stub one-liner.
_MIN_ANSWER_LEN = 150

#: Default rounds the frozen cases run under (matches the pipeline default).
_MAX_ROUNDS = 3


def _bounded_schema(max_rounds: int) -> dict[str, Any]:
    """OUTPUT_SCHEMA tightened so ``rounds_used`` must be in ``[1, max_rounds]``.

    Reuses :class:`SchemaCheck` for the ``rounds_used`` bound instead of adding a
    numeric-range check: the per-case cap depends on the case's ``max_rounds`` and
    JSON Schema expresses ``minimum``/``maximum`` directly."""
    schema = copy.deepcopy(OUTPUT_SCHEMA)
    schema["properties"]["rounds_used"] = {"type": "integer", "minimum": 1, "maximum": max_rounds}
    return schema


def _checks(max_rounds: int) -> tuple[Check, ...]:
    """Per-case acceptance criteria, pinned to this case's ``max_rounds``."""
    checks: list[Check] = [
        SchemaCheck(schema=_bounded_schema(max_rounds)),
        SerializedFieldContains(needles=(GAP_PHRASE_A, GAP_PHRASE_B), field="answer"),
        ArtifactPresent(artifact_name="research-answer.md", min_size=_MIN_ANSWER_LEN),
        ArtifactPresent(artifact_name="research-log.md", min_size=1),
        LengthBounds(field="answer", min_len=_MIN_ANSWER_LEN),
        JudgeCheck(
            rubric=ANSWER_RUBRIC,
            dimension="answer_quality",
            field="answer",
            min_score=3.5,
        ),
    ]
    return tuple(checks)


#: The frozen research questions (pre-registered inputs) — distinct domains, each
#: with researchable terms so the stub loop deepens (converges in two rounds).
_QUESTIONS = (
    ("raft-leader-election", "How does the Raft consensus algorithm elect a leader?"),
    ("vector-filtered-search", "How do vector databases handle filtered nearest-neighbor search?"),
    ("kv-cache-paging", "How does KV-cache paging reduce transformer inference memory?"),
)


SUITE = EvalSuite(
    pipeline_name=PIPELINE_NAME,
    version=SPEC.version,
    cases=tuple(
        EvalCase(
            input={"question": question, "max_rounds": _MAX_ROUNDS},
            checks=_checks(_MAX_ROUNDS),
            name=name,
        )
        for name, question in _QUESTIONS
    ),
    gates=Gates(
        deterministic_pass_rate=1.0,
        mean_judge_score=3.5,
        reliability_k=4,
        reliability_threshold=1.0,
    ),
)

register_suite(SUITE)
