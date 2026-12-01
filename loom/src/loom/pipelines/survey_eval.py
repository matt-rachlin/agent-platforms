"""Pre-registered eval suite for ``survey`` (ADR-065 §5).

This is *the pre-registration* that certifies the third reference pipeline — a
structured-comparison workflow whose output is an itemsxcriteria matrix + a
ranked recommendation, a NEW shape distinct from the fan-out→synthesize pair. A
frozen set of comparison questions across distinct domains and item counts, each
with deterministic acceptance checks + a judge check, and the gates the pipeline
must clear for a CERTIFIED verdict. Registered once (import side effect) and run
by ``loom pipeline eval`` — a demo run does not certify; clearing this suite over
N seeds does.

Per-case checks:
  * DETERMINISTIC — output schema valid; the ``recommendation.ranking`` is an
    exact **permutation** of the input ``items`` (no dropped/invented/duplicated
    candidate — :class:`FieldPermutationOf`); every input item appears in the
    serialized ``matrix``; the ``survey.md`` artifact exists and is non-empty.
  * JUDGE — an LLM-as-judge rates the *recommendation rationale* 1-5 against a
    pre-registered rubric. The judge MUST be cross-family with the synthesis model.

Gates: deterministic checks pass 100% (``1.0``); mean judge score ``>= 3.5``;
pass^4 reliability at threshold ``1.0``.
"""

from __future__ import annotations

from loom.eval import (
    ArtifactPresent,
    Check,
    EvalCase,
    EvalSuite,
    FieldPermutationOf,
    Gates,
    JudgeCheck,
    SchemaCheck,
    SerializedFieldContains,
    register_suite,
)
from loom.pipelines.survey import OUTPUT_SCHEMA, PIPELINE_NAME, SPEC

#: The pre-registered recommendation-quality rubric (frozen once the suite runs —
#: judge-calibration §2). Scored 1-5 by a cross-family LLM judge.
RATIONALE_RUBRIC = (
    "Does the recommendation rationale justify the ranking against the comparison "
    "criteria for the decision? "
    "5 = names the leader, weighs it against the alternatives across the criteria, "
    "and gives a clear, usable reason; "
    "3 = states a ranking with a vague or partial justification; "
    "1 = no usable rationale, or the ranking is asserted without reasons."
)

#: Minimum ``survey.md`` size (bytes) — a real matrix + recommendation.
_MIN_SURVEY_LEN = 120


def _checks(items: tuple[str, ...]) -> tuple[Check, ...]:
    """Per-case acceptance criteria, pinned to this case's ``items``."""
    checks: list[Check] = [
        SchemaCheck(schema=OUTPUT_SCHEMA),
        FieldPermutationOf(field="recommendation.ranking", items_field="items"),
        SerializedFieldContains(needles=items, field="matrix"),
        ArtifactPresent(artifact_name="survey.md", min_size=_MIN_SURVEY_LEN),
        JudgeCheck(
            rubric=RATIONALE_RUBRIC,
            dimension="recommendation_rationale",
            field="recommendation.rationale",
            min_score=3.5,
        ),
    ]
    return tuple(checks)


#: The frozen comparison cases (pre-registered inputs) — distinct domains and
#: item counts (2, 3, 4), a mix of default and explicit criteria.
_CASES = (
    (
        "vector-db-choice",
        "Which vector database should we adopt for filtered ANN search at 100M vectors?",
        ("Qdrant", "Weaviate", "Milvus"),
        None,
    ),
    (
        "python-web-framework",
        "Which Python web framework fits a small team shipping a JSON API fast?",
        ("FastAPI", "Django"),
        ("performance", "ecosystem", "learning-curve"),
    ),
    (
        "message-queue",
        "Which message queue should back our event pipeline?",
        ("Kafka", "RabbitMQ", "NATS", "Redis Streams"),
        None,
    ),
)


SUITE = EvalSuite(
    pipeline_name=PIPELINE_NAME,
    version=SPEC.version,
    cases=tuple(
        EvalCase(
            input=(
                {"question": question, "items": list(items)}
                if criteria is None
                else {"question": question, "items": list(items), "criteria": list(criteria)}
            ),
            checks=_checks(items),
            name=name,
        )
        for name, question, items, criteria in _CASES
    ),
    gates=Gates(
        deterministic_pass_rate=1.0,
        mean_judge_score=3.5,
        reliability_k=4,
        reliability_threshold=1.0,
    ),
)

register_suite(SUITE)
