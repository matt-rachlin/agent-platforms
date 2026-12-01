"""``deep-research`` — Loom's fourth reference pipeline (ADR-065 §17).

Given a research ``question`` (and an optional ``max_rounds``) this pipeline
answers it via an **iterative deepen loop** — a genuinely NEW control shape
(sequential, gap-driven rounds, NOT a fan-out) run as a deployable, watchable
Mode-B job:

1. **DRAFT** — one worker agent produces an initial answer.
2. **LOOP** — the new shape. Each round a **gap-analysis** worker lists concrete
   gaps / unsupported claims in the *current* answer (or replies ``NONE``); if it
   finds gaps a **deepen** worker revises the answer to address them; the loop
   repeats until the gap-analysis returns ``NONE`` **or** ``max_rounds`` is hit.
   The loop is REAL control flow: the gap check decides continuation, so a live
   model that says ``NONE`` at round 1 stops at round 1.
3. **FINALIZE** — one worker writes the final answer; a per-round log records the
   gaps found and how each was addressed.

Artifacts: ``research-answer.md`` (the final answer) and ``research-log.md`` (the
per-round gaps + how addressed). Output: ``{answer, rounds, rounds_used}``.

Two execution paths share one recipe (ADR-063 uniform ``run()`` facade):

- a **StubLLM** path (``--stub`` / tests) — deterministic. Round-1 gap-analysis
  returns exactly two scripted gaps derived from the question (:data:`GAP_PHRASE_A`
  / :data:`GAP_PHRASE_B`); the deepen worker incorporates them verbatim-recognizably;
  round-2 gap-analysis sees them addressed and returns ``NONE`` — so the stub
  always converges in exactly two rounds (a question with no researchable terms
  yields zero gaps and converges in one). The whole workflow runs offline over the
  real event-sourced code path (each stage is a genuine
  :func:`loom.worker.run_worker` call);
- a **live** path — real models via the lab litellm proxy, pinned per role.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from loom.pipeline import (
    PipelineContext,
    PipelineResult,
    PipelineSpec,
    Resources,
    register_recipe,
    registry,
)
from loom.worker import DEFAULT_MODEL, STUB_MODEL, AgentSpec, LLMResult, StubLLM

if TYPE_CHECKING:
    from loom.worker import LLMClient

PIPELINE_NAME = "deep-research"

#: Default / hard-capped number of deepen rounds (ADR-065 §17).
DEFAULT_MAX_ROUNDS = 3
MAX_MAX_ROUNDS = 5

#: The two constant lead-ins of the scripted stub gaps. The eval asserts these
#: phrases survive into the final answer (the deepen worker quotes each gap
#: verbatim), so they double as stable needles.
GAP_PHRASE_A = "does not quantify"
GAP_PHRASE_B = "omits a failure mode or limitation of"

#: Short words carry no research signal for the stub's key-term extraction.
_STOP = frozenset(
    {"about", "there", "their", "would", "could", "which", "these", "those", "where", "while"}
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "minLength": 1},
        "max_rounds": {"type": "integer", "minimum": 1, "maximum": MAX_MAX_ROUNDS},
    },
    "required": ["question"],
    "additionalProperties": False,
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "minLength": 1},
        "rounds": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "round": {"type": "integer", "minimum": 1},
                    "gaps": {"type": "array", "items": {"type": "string"}},
                    "addressed": {"type": "boolean"},
                },
                "required": ["round", "gaps", "addressed"],
                "additionalProperties": False,
            },
        },
        "rounds_used": {"type": "integer", "minimum": 1},
    },
    "required": ["answer", "rounds", "rounds_used"],
    "additionalProperties": False,
}


def _model_for(ctx: PipelineContext, role: str) -> str:
    """Resolve the model id for ``role`` — the stub sentinel or the pinned model."""
    if ctx.stub:
        return STUB_MODEL
    return ctx.models.get(role, DEFAULT_MODEL)


def _agent(ctx: PipelineContext, name: str, role: str, system_prompt: str) -> AgentSpec:
    return AgentSpec(
        name=name, system_prompt=system_prompt, tools=(), model_id=_model_for(ctx, role)
    )


# --- stage prompts -------------------------------------------------------- #

_DRAFT_SYS = (
    "You are a research agent. Write a concise, factual first-draft answer to the "
    "question in markdown. Use short paragraphs and bullets; do not pad."
)
_GAP_SYS = (
    "You are a gap-analysis agent. Read the current answer and list the concrete "
    "gaps, unsupported claims, or missing specifics that a strong answer would "
    "cover. Output one gap per line, no numbering. If the answer is already "
    "complete, output a single line: NONE."
)
_DEEPEN_SYS = (
    "You are a deepening agent. Revise the current answer to address EVERY listed "
    "gap, quoting each gap's concern and adding the missing specifics. Return the "
    "full revised answer in markdown."
)
_FINALIZE_SYS = (
    "You are a finalization agent. Produce the clean final answer in markdown, "
    "preserving all the substantive content added during deepening."
)


# --- deterministic content (the stub scripts key off these) --------------- #


def _key_terms(question: str) -> list[str]:
    """Significant (length >= 5) terms of the question — the stub's gap seeds."""
    seen: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9-]{4,}", question):
        if w.lower() not in _STOP and w not in seen:
            seen.append(w)
    return seen


def _scripted_gaps(question: str) -> list[str]:
    """The two scripted stub gaps derived from the question — or none.

    STUB RULE: a question with researchable terms yields exactly two gaps (one per
    :data:`GAP_PHRASE_A` / :data:`GAP_PHRASE_B`); a question with no such terms
    yields zero, so the loop converges at round 1. Real control flow — the recipe
    breaks the moment gap-analysis returns an empty list."""
    terms = _key_terms(question)
    if not terms:
        return []
    return [
        f"the answer {GAP_PHRASE_A} {terms[0]} with concrete figures",
        f"the answer {GAP_PHRASE_B} {terms[-1]}",
    ]


def _gaps_text(question: str, answer: str) -> str:
    """Stub gap-analysis output for the current ``answer``: the scripted gaps that
    the answer does not yet address (a gap is addressed once its text appears in
    the answer — which the deepen worker guarantees by quoting it verbatim)."""
    remaining = [g for g in _scripted_gaps(question) if g not in answer]
    return "\n".join(remaining) if remaining else "NONE"


def _parse_gaps(text: str) -> list[str]:
    """Parse a gap-analysis worker's lines → gaps; a lone ``NONE`` means empty."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*•").strip()
        line = re.sub(r"^\d+[.)]\s*", "", line).strip()
        if not line:
            continue
        if line.upper() == "NONE":
            return []
        out.append(line)
    return out


def _draft_answer(question: str) -> str:
    return (
        f"# Research answer\n\n"
        f"## Question\n\n{question}\n\n"
        f"## Answer\n\n"
        f'Initial synthesis addressing "{question}":\n\n'
        f"- The core mechanism and why it matters.\n"
        f"- The primary approach practitioners take.\n"
        f"- The typical context where this applies.\n"
    )


def _deepen_answer(answer: str, gaps: list[str]) -> str:
    parts = [answer.rstrip(), "", "## Addressing identified gaps", ""]
    for g in gaps:
        parts.append(
            f"- Regarding the gap that {g}: this is now addressed with concrete "
            f"specifics, figures, and a worked example."
        )
    return "\n".join(parts).rstrip() + "\n"


# --- artifact rendering --------------------------------------------------- #


def _build_log(question: str, rounds: list[dict[str, Any]]) -> str:
    lines = [f"# Research log: {question}", ""]
    for r in rounds:
        lines.append(f"## Round {r['round']}")
        if not r["gaps"]:
            lines.append("")
            lines.append("No further gaps — the answer converged.")
            lines.append("")
            continue
        lines.append("")
        lines.append(f"Addressed: {r['addressed']}")
        lines.append("")
        for g in r["gaps"]:
            lines.append(f"- gap: {g}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --- stub scripts (offline path) ------------------------------------------ #


def _stub_draft(question: str) -> StubLLM:
    return StubLLM([LLMResult(content=_draft_answer(question))])


def _stub_gap(question: str, answer: str) -> StubLLM:
    return StubLLM([LLMResult(content=_gaps_text(question, answer))])


def _stub_deepen(answer: str, gaps: list[str]) -> StubLLM:
    return StubLLM([LLMResult(content=_deepen_answer(answer, gaps))])


def _stub_finalize(answer: str) -> StubLLM:
    return StubLLM([LLMResult(content=answer)])


# --- the recipe ----------------------------------------------------------- #


def deep_research_recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
    """The draft → iterative-deepen-loop → finalize recipe (ADR-065 §17)."""
    question = str(job_input["question"])
    max_rounds = max(1, min(int(job_input.get("max_rounds", DEFAULT_MAX_ROUNDS)), MAX_MAX_ROUNDS))

    # 1. DRAFT -------------------------------------------------------------- #
    draft_spec = _agent(ctx, "draft", "draft", _DRAFT_SYS)
    d_llm: LLMClient | None = _stub_draft(question) if ctx.stub else None
    d_state = ctx.run_child(
        draft_spec,
        f"Question: {question}\nWrite the first-draft answer.",
        stage="draft",
        worker_id="draft",
        llm=d_llm,
        max_turns=6,
    )
    answer = d_state.result.strip() or _draft_answer(question)

    # 2. LOOP (sequential gap-driven rounds — the new control shape) -------- #
    rounds: list[dict[str, Any]] = []
    for r in range(1, max_rounds + 1):
        gap_spec = _agent(ctx, "gap-analysis", "gap", _GAP_SYS)
        g_llm: LLMClient | None = _stub_gap(question, answer) if ctx.stub else None
        g_state = ctx.run_child(
            gap_spec,
            f"Question: {question}\n\nCurrent answer:\n{answer}\n\nList the gaps, or NONE.",
            stage="gap",
            worker_id=f"gap-{r:02d}",
            llm=g_llm,
        )
        gaps = _parse_gaps(g_state.result)
        if not gaps:
            # Converged — record the terminal no-gap round and stop the loop.
            rounds.append({"round": r, "gaps": [], "addressed": False})
            break

        deepen_spec = _agent(ctx, "deepen", "deepen", _DEEPEN_SYS)
        p_llm: LLMClient | None = _stub_deepen(answer, gaps) if ctx.stub else None
        gap_block = "\n".join(f"- {g}" for g in gaps)
        p_state = ctx.run_child(
            deepen_spec,
            f"Question: {question}\n\nCurrent answer:\n{answer}\n\nGaps to address:\n{gap_block}\n\n"
            f"Return the full revised answer.",
            stage="deepen",
            worker_id=f"deepen-{r:02d}",
            llm=p_llm,
            max_turns=6,
        )
        answer = p_state.result.strip() or _deepen_answer(answer, gaps)
        rounds.append({"round": r, "gaps": gaps, "addressed": True})

    rounds_used = len(rounds)

    # 3. FINALIZE ----------------------------------------------------------- #
    finalize_spec = _agent(ctx, "finalize", "finalize", _FINALIZE_SYS)
    f_llm: LLMClient | None = _stub_finalize(answer) if ctx.stub else None
    f_state = ctx.run_child(
        finalize_spec,
        f"Question: {question}\n\nAnswer to finalize:\n{answer}",
        stage="finalize",
        worker_id="finalize",
        llm=f_llm,
        max_turns=6,
    )
    answer = f_state.result.strip() or answer

    # 4. Artifacts ---------------------------------------------------------- #
    refs = [
        ctx.artifacts.put("research-answer.md", answer),
        ctx.artifacts.put("research-log.md", _build_log(question, rounds)),
    ]

    return PipelineResult(
        output={"answer": answer, "rounds": rounds, "rounds_used": rounds_used},
        artifacts=refs,
    )


SPEC = PipelineSpec(
    name=PIPELINE_NAME,
    version="0.1.0",
    description="Draft an answer, iteratively deepen it against gap analysis, finalize the result.",
    input_schema=INPUT_SCHEMA,
    output_schema=OUTPUT_SCHEMA,
    recipe=PIPELINE_NAME,
    agents=("draft", "gap", "deepen", "finalize"),
    models={
        "draft": DEFAULT_MODEL,
        "gap": DEFAULT_MODEL,
        "deepen": DEFAULT_MODEL,
        "finalize": DEFAULT_MODEL,
    },
    resources=Resources(max_dollars=1.0, max_seconds=600.0, max_tokens=200_000),
)

register_recipe(PIPELINE_NAME, deep_research_recipe)
registry.register(SPEC)
