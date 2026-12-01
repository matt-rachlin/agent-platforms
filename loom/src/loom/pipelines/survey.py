"""``survey`` — Loom's third reference pipeline (ADR-065 §17).

Given a set of ``items`` (2-8 candidates), a decision ``question``, and optional
``criteria``, this pipeline runs a structured **comparison** as a deployable,
watchable Mode-B job — a genuinely NEW output shape (an itemsxcriteria matrix +
a ranked recommendation), not another synthesize-a-document fan-out:

1. **FAN OUT** — one worker agent **per item**, run **in parallel via threads**;
   each produces a per-item brief that covers every criterion. Each is its own
   Loom run emitting events into the shared log and charged against the budget.
2. **MATRIX** — the itemsxcriteria skeleton is assembled **deterministically in
   Python** (not by an LLM) from the briefs; one worker then fills/normalizes the
   cell summaries. The Python skeleton guarantees every item and every criterion
   has a cell regardless of what the worker returns.
3. **RECOMMEND** — one worker produces a ranked recommendation (a permutation of
   the items) with a rationale. The ranking is validated to be an exact
   permutation of the inputs; a non-permutation reply falls back to the
   deterministic stub ranking, so the ``ranking`` field is always well-typed.

Artifacts: ``survey.md`` (the readable matrix + recommendation) and one
``brief-<item-slug>.md`` per item. Output: ``{matrix, recommendation, briefs}``.

Two execution paths share one recipe (ADR-063 uniform ``run()`` facade):

- a **StubLLM** path (``--stub`` / tests) — briefs, cells, and ranking are
  scripted *off the item + criterion strings*, so the whole workflow runs offline
  with no network and no token spend yet exercises the real event-sourced code
  path (each stage is a genuine :func:`loom.worker.run_worker` call). The stub
  ranking follows one stated rule — **the first input item wins** (an incumbent
  baseline), the rest alphabetical — so the eval can assert it deterministically;
- a **live** path — real models via the lab litellm proxy, pinned per role.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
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

PIPELINE_NAME = "survey"

#: The default comparison criteria when the caller passes none (ADR-065 §17).
DEFAULT_CRITERIA = ("strengths", "weaknesses", "maturity", "fit")

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 2,
            "maxItems": 8,
        },
        "criteria": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
        "question": {"type": "string", "minLength": 1},
    },
    "required": ["items", "question"],
    "additionalProperties": False,
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "matrix": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "cells": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "criterion": {"type": "string"},
                                "summary": {"type": "string"},
                            },
                            "required": ["criterion", "summary"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["item", "cells"],
                "additionalProperties": False,
            },
        },
        "recommendation": {
            "type": "object",
            "properties": {
                "ranking": {"type": "array", "items": {"type": "string"}},
                "rationale": {"type": "string", "minLength": 1},
            },
            "required": ["ranking", "rationale"],
            "additionalProperties": False,
        },
        "briefs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "brief": {"type": "string"},
                },
                "required": ["item", "brief"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["matrix", "recommendation", "briefs"],
    "additionalProperties": False,
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "item"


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

_BRIEF_SYS = (
    "You are a comparison-research agent. Given one item and a list of criteria, "
    "write a concise markdown brief that assesses the item against EVERY "
    "criterion. Output one bullet per criterion in the exact format "
    "`- **<criterion>**: <one-sentence assessment>`. Do not speculate wildly; be "
    "specific and factual."
)
_MATRIX_SYS = (
    "You are a comparison-matrix agent. You are given per-item briefs and an "
    "itemxcriterion skeleton. Fill and normalize each cell to a single crisp "
    "summary sentence. Output one line per cell in the exact format "
    "`<item> | <criterion> | <summary>`."
)
_RECOMMEND_SYS = (
    "You are a recommendation agent. Given the comparison matrix and the decision "
    "question, produce a ranked recommendation. Output a first line "
    "`RANKING: <item> > <item> > ...` listing EVERY item exactly once, then a "
    "line `RATIONALE:` followed by a short prose justification that references "
    "the criteria."
)


# --- deterministic content (shared by stub briefs, cells, and fallbacks) --- #


def _cell_summary(item: str, criterion: str) -> str:
    """One deterministic cell summary for ``(item, criterion)`` — the stub corpus.

    Used to build the stub briefs, the stub matrix cells, AND the Python fallback
    when a live matrix worker leaves a cell unfilled, so every cell is always
    populated and every item/criterion is represented.
    """
    return (
        f"On {criterion}, {item} presents a clear, assessable profile relevant to "
        f"the decision (loom stub corpus)."
    )


def _brief_for(question: str, item: str, criteria: list[str]) -> str:
    lines = [
        f"# Brief: {item}",
        "",
        f'Assessment of **{item}** for the question: "{question}".',
        "",
    ]
    lines += [f"- **{c}**: {_cell_summary(item, c)}" for c in criteria]
    return "\n".join(lines).rstrip() + "\n"


def _matrix_lines(items: list[str], criteria: list[str]) -> str:
    """Serialize the full itemxcriterion grid into the matrix wire format."""
    rows = [
        f"{item} | {criterion} | {_cell_summary(item, criterion)}"
        for item in items
        for criterion in criteria
    ]
    return "\n".join(rows)


def _parse_matrix(text: str, items: list[str], criteria: list[str]) -> list[dict[str, Any]]:
    """Assemble the itemsxcriteria matrix from a worker's `item | crit | summary`
    lines, filling any missing cell deterministically. The Python skeleton is
    authoritative for *which* cells exist — the worker only supplies summaries."""
    parsed: dict[tuple[str, str], str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            continue
        summary = " | ".join(parts[2:]).strip()
        if summary:
            parsed[(parts[0], parts[1])] = summary
    matrix: list[dict[str, Any]] = []
    for item in items:
        cells = [
            {"criterion": c, "summary": parsed.get((item, c)) or _cell_summary(item, c)}
            for c in criteria
        ]
        matrix.append({"item": item, "cells": cells})
    return matrix


# --- ranking (stub rule + permutation guard) ------------------------------ #


def _stub_ranking(items: list[str]) -> list[str]:
    """The stub ranking rule: the FIRST input item wins (an incumbent baseline);
    the remaining items follow alphabetically. Deterministic, so the eval can
    assert ``ranking[0] == items[0]`` and that the ranking is a permutation."""
    if not items:
        return []
    head, *tail = items
    return [head, *sorted(tail)]


def _recommendation_text(
    question: str, items: list[str], criteria: list[str], ranking: list[str]
) -> str:
    crit = ", ".join(criteria)
    lines = [f"RANKING: {' > '.join(ranking)}", "", "RATIONALE:"]
    if ranking:
        rest = ", ".join(ranking[1:]) or "(none)"
        lines.append(
            f'For the decision "{question}", {ranking[0]} ranks first: weighed across '
            f"the criteria ({crit}) it shows the strongest overall profile, and it is "
            f"the incumbent baseline against which the alternatives are measured. The "
            f"remaining candidates ({rest}) follow, trading off {criteria[0]} against "
            f"{criteria[-1]}; none clears the leader on the criteria that matter most "
            f"to this question."
        )
    return "\n".join(lines).rstrip() + "\n"


def _parse_recommendation(text: str, items: list[str]) -> tuple[list[str], str]:
    """Parse `RANKING: ... / RATIONALE: ...` → ``(ranking, rationale)``.

    The ranking must be an exact permutation of ``items``; anything else falls
    back to the deterministic stub ranking so the field is always well-typed."""
    ranking: list[str] | None = None
    rationale_parts: list[str] = []
    in_rationale = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.upper().startswith("RANKING:"):
            cand = [p.strip() for p in line.split(":", 1)[1].split(">") if p.strip()]
            if sorted(cand) == sorted(items):
                ranking = cand
            in_rationale = False
        elif line.upper().startswith("RATIONALE:"):
            in_rationale = True
            rest = line.split(":", 1)[1].strip()
            if rest:
                rationale_parts.append(rest)
        elif in_rationale and line:
            rationale_parts.append(line)
    if ranking is None:
        ranking = _stub_ranking(items)
    rationale = " ".join(rationale_parts).strip()
    return ranking, rationale


# --- artifact rendering --------------------------------------------------- #


def _build_survey_md(
    question: str,
    items: list[str],
    criteria: list[str],
    matrix: list[dict[str, Any]],
    ranking: list[str],
    rationale: str,
) -> str:
    lines = [f"# Survey: {question}", "", "## Comparison matrix", ""]
    header = "| item | " + " | ".join(criteria) + " |"
    divider = "| --- | " + " | ".join("---" for _ in criteria) + " |"
    lines += [header, divider]
    cell_lookup = {
        (row["item"], cell["criterion"]): cell["summary"] for row in matrix for cell in row["cells"]
    }
    for item in items:
        cells = " | ".join(cell_lookup.get((item, c), "") for c in criteria)
        lines.append(f"| {item} | {cells} |")
    lines += ["", "## Recommendation", ""]
    lines.append("**Ranking:** " + " > ".join(ranking))
    lines += ["", rationale.rstrip()]
    return "\n".join(lines).rstrip() + "\n"


# --- stub scripts (offline path) ------------------------------------------ #


def _stub_brief(question: str, item: str, criteria: list[str]) -> StubLLM:
    return StubLLM([LLMResult(content=_brief_for(question, item, criteria))])


def _stub_matrix(items: list[str], criteria: list[str]) -> StubLLM:
    return StubLLM([LLMResult(content=_matrix_lines(items, criteria))])


def _stub_recommend(
    question: str, items: list[str], criteria: list[str], ranking: list[str]
) -> StubLLM:
    return StubLLM([LLMResult(content=_recommendation_text(question, items, criteria, ranking))])


# --- the recipe ----------------------------------------------------------- #


def survey_recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
    """The fan-out → matrix → recommend structured-comparison recipe (ADR-065 §17)."""
    question = str(job_input["question"])
    items = [str(i) for i in job_input["items"]]
    criteria = [str(c) for c in (job_input.get("criteria") or DEFAULT_CRITERIA)]

    # 1. FAN OUT (parallel brief per item) ---------------------------------- #
    def _brief(index_item: tuple[int, str]) -> tuple[int, str, str]:
        idx, item = index_item
        brief_spec = _agent(ctx, f"brief-{_slug(item)}", "brief", _BRIEF_SYS)
        b_llm: LLMClient | None = _stub_brief(question, item, criteria) if ctx.stub else None
        prompt = (
            f"Question: {question}\nItem: {item}\nCriteria: {', '.join(criteria)}\n\n"
            f"Write the per-item brief covering every criterion."
        )
        b_state = ctx.run_child(
            brief_spec,
            prompt,
            stage="brief",
            worker_id=f"brief-{idx:02d}-{_slug(item)}",
            llm=b_llm,
        )
        stub_brief = _brief_for(question, item, criteria)
        return idx, item, (b_state.result.strip() or stub_brief)

    max_workers = min(len(items), 6) or 1
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        briefed = sorted(pool.map(_brief, enumerate(items)), key=lambda t: t[0])
    briefs = [(item, brief) for _, item, brief in briefed]

    # 2. MATRIX (deterministic skeleton, one worker fills cells) ------------ #
    matrix_spec = _agent(ctx, "matrix", "matrix", _MATRIX_SYS)
    m_llm: LLMClient | None = _stub_matrix(items, criteria) if ctx.stub else None
    joined = "\n\n".join(brief for _, brief in briefs)
    skeleton = _matrix_lines(items, criteria)
    m_state = ctx.run_child(
        matrix_spec,
        f"Question: {question}\n\nBriefs:\n\n{joined}\n\nSkeleton:\n{skeleton}\n\nFill each cell.",
        stage="matrix",
        worker_id="matrix",
        llm=m_llm,
        max_turns=6,
    )
    matrix = _parse_matrix(m_state.result or skeleton, items, criteria)

    # 3. RECOMMEND (ranking permutation + rationale) ------------------------ #
    stub_ranking = _stub_ranking(items)
    rec_spec = _agent(ctx, "recommend", "recommend", _RECOMMEND_SYS)
    r_llm: LLMClient | None = (
        _stub_recommend(question, items, criteria, stub_ranking) if ctx.stub else None
    )
    matrix_block = _matrix_lines(items, criteria)
    r_state = ctx.run_child(
        rec_spec,
        f"Question: {question}\nItems: {', '.join(items)}\nCriteria: {', '.join(criteria)}\n\n"
        f"Matrix:\n{matrix_block}\n\nProduce the ranked recommendation.",
        stage="recommend",
        worker_id="recommend",
        llm=r_llm,
        max_turns=6,
    )
    ranking, rationale = _parse_recommendation(r_state.result, items)
    if not rationale:
        rationale = _parse_recommendation(
            _recommendation_text(question, items, criteria, ranking), items
        )[1]

    # 4. Artifacts ---------------------------------------------------------- #
    survey_md = _build_survey_md(question, items, criteria, matrix, ranking, rationale)
    refs = [ctx.artifacts.put("survey.md", survey_md)]
    briefs_out: list[dict[str, Any]] = []
    for item, brief in briefs:
        refs.append(ctx.artifacts.put(f"brief-{_slug(item)}.md", brief))
        briefs_out.append({"item": item, "brief": brief})

    return PipelineResult(
        output={
            "matrix": matrix,
            "recommendation": {"ranking": ranking, "rationale": rationale},
            "briefs": briefs_out,
        },
        artifacts=refs,
    )


SPEC = PipelineSpec(
    name=PIPELINE_NAME,
    version="0.1.0",
    description="Fan out per-item briefs, assemble an itemsxcriteria matrix, recommend a ranking.",
    input_schema=INPUT_SCHEMA,
    output_schema=OUTPUT_SCHEMA,
    recipe=PIPELINE_NAME,
    agents=("brief", "matrix", "recommend"),
    models={"brief": DEFAULT_MODEL, "matrix": DEFAULT_MODEL, "recommend": DEFAULT_MODEL},
    resources=Resources(max_dollars=1.0, max_seconds=600.0, max_tokens=200_000),
)

register_recipe(PIPELINE_NAME, survey_recipe)
registry.register(SPEC)
