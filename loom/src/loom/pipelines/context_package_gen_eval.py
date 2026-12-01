"""Pre-registered eval suite for ``context-package-gen`` (ADR-065 §5).

This is *the pre-registration* that certifies the reference pipeline: a frozen
set of research questions, each with deterministic acceptance checks + a judge
check, and the gates the pipeline must clear to earn a CERTIFIED verdict. It is
registered once (import side effect) and run by ``loom pipeline eval`` — a demo
run does not certify; clearing this suite over N seeds does.

Cases (frozen inputs): four research questions across distinct domains, so the
suite exercises the decompose → fan-out → synthesize workflow on varied content,
not a single happy path.

Per-case checks:
  * DETERMINISTIC — output schema valid; the ``context-package.md`` artifact
    exists and is non-empty; every synthesized subdomain is mentioned in the
    package; the package is longer than a floor.
  * JUDGE — an LLM-as-judge rates *synthesis coherence* 1-5 against a
    pre-registered rubric (does the package coherently merge the subdomains into
    usable context?). The judge MUST be cross-family with the synthesis model.

Gates: deterministic checks pass 100% (``1.0``); mean judge score ``>= 3.5``;
pass^4 reliability (all four of any 4 seeds pass) at threshold ``1.0``.
"""

from __future__ import annotations

from loom.eval import (
    ArtifactPresent,
    Check,
    EvalCase,
    EvalSuite,
    FieldItemsInText,
    Gates,
    JudgeCheck,
    LengthBounds,
    SchemaCheck,
    register_suite,
)
from loom.pipelines.context_package_gen import OUTPUT_SCHEMA, PIPELINE_NAME, SPEC

#: The pre-registered synthesis-coherence rubric (frozen once the suite runs —
#: judge-calibration §2). Scored 1-5 by a cross-family LLM judge.
SYNTHESIS_RUBRIC = (
    "Does the context package coherently synthesize the subdomains into usable "
    "context for an agent tackling the research question? "
    "5 = every subdomain is covered and woven into a single coherent, usable "
    "document with clear structure; "
    "3 = subdomains are covered but loosely stitched, usable with effort; "
    "1 = incoherent, missing subdomains, or not usable as context."
)

#: Minimum package length (chars) — a real package, not a stub one-liner.
_MIN_PACKAGE_LEN = 200


def _checks() -> tuple[Check, ...]:
    """The per-case acceptance criteria (identical across the frozen cases)."""
    checks: list[Check] = [
        SchemaCheck(schema=OUTPUT_SCHEMA),
        ArtifactPresent(artifact_name="context-package.md", min_size=_MIN_PACKAGE_LEN),
        FieldItemsInText(items_field="subdomains", text_field="package_markdown"),
        LengthBounds(field="package_markdown", min_len=_MIN_PACKAGE_LEN),
        JudgeCheck(
            rubric=SYNTHESIS_RUBRIC,
            dimension="synthesis_coherence",
            field="package_markdown",
            min_score=3.5,
        ),
    ]
    return tuple(checks)


#: The four frozen research questions (pre-registered inputs).
_QUESTIONS = (
    ("vector-db-filtered-search", "How do vector databases handle filtered search?"),
    ("raft-consensus", "How does the Raft consensus algorithm elect a leader?"),
    ("llm-kv-cache", "How does KV-cache paging reduce LLM inference memory?"),
    ("btrfs-cow-snapshots", "How do btrfs copy-on-write snapshots reclaim space?"),
)


SUITE = EvalSuite(
    pipeline_name=PIPELINE_NAME,
    version=SPEC.version,
    cases=tuple(
        EvalCase(
            input={"question": question, "n_subdomains": 3},
            checks=_checks(),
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
