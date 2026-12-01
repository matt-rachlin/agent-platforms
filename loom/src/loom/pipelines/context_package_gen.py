"""``context-package-gen`` — Loom's first reference pipeline (ADR-065 §17).

Given a research ``question`` (and an optional ``n_subdomains``) this pipeline
reproduces the design-research workflow run *by hand* on 2026-07-10 to design
Loom itself — packaged as a deployable, watchable Mode-B job:

1. **DECOMPOSE** — one worker agent breaks the question into ``n`` subdomains.
2. **FAN OUT** — one worker agent per subdomain gathers canonical information,
   run **in parallel via threads**; each is its own Loom run emitting events into
   the shared log and charged against the pipeline budget.
3. **SYNTHESIZE** — one worker agent merges the briefs into a single
   context-package markdown document.

The document is written as an artifact (``context-package.md``) alongside a
per-subdomain ``.md`` for each brief. Output: ``{package_markdown, subdomains,
sources}``.

Two execution paths share one recipe (ADR-063 uniform ``run()`` facade):

- a **StubLLM** path (``--stub`` / tests) — the decompose→gather→synthesize
  responses are scripted, so the whole workflow runs offline with no network and
  no token spend, yet exercises the real event-sourced code path (each stage is
  a genuine :func:`loom.worker.run_worker` call);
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

PIPELINE_NAME = "context-package-gen"

#: Generic subdomain scaffold the stub decompose draws from (first ``n`` used).
_STUB_SUBDOMAINS = (
    "Core concepts and definitions",
    "Techniques and algorithms",
    "Systems and tooling",
    "Tradeoffs and limitations",
    "Evaluation and benchmarks",
    "Operational practices",
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "minLength": 1},
        "n_subdomains": {"type": "integer", "minimum": 1, "maximum": 8},
    },
    "required": ["question"],
    "additionalProperties": False,
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "package_markdown": {"type": "string", "minLength": 1},
        "subdomains": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "sources": {"type": "array", "items": {"type": "object"}},
    },
    "required": ["package_markdown", "subdomains", "sources"],
    "additionalProperties": False,
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "subdomain"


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

_DECOMPOSE_SYS = (
    "You are a research decomposition agent. Given a question, list the most "
    "important subdomains to research to answer it. Output one subdomain per "
    "line, no numbering, no commentary."
)
_GATHER_SYS = (
    "You are a research gathering agent. Produce a concise, factual markdown "
    "brief of canonical information about the given subdomain as it relates to "
    "the question. Use bullet points; do not speculate."
)
_SYNTHESIZE_SYS = (
    "You are a synthesis agent. Merge the per-subdomain briefs into a single "
    "coherent context-package markdown document: a title, a bulleted subdomain "
    "list, then the merged findings under clear headings."
)


def _parse_subdomains(text: str, n: int) -> list[str]:
    """Parse subdomain names from a decompose agent's final message."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*•").strip()
        line = re.sub(r"^\d+[.)]\s*", "", line).strip()
        if line:
            out.append(line)
    if not out:
        out = [f"Aspect {i + 1}" for i in range(n)]
    return out[:n]


# --- stub scripts (offline path) ------------------------------------------ #


def _stub_decompose(n: int) -> StubLLM:
    subs = list(_STUB_SUBDOMAINS[:n])
    while len(subs) < n:
        subs.append(f"Additional aspect {len(subs) + 1}")
    return StubLLM([LLMResult(content="\n".join(subs))])


def _stub_gather(question: str, subdomain: str) -> StubLLM:
    return StubLLM([LLMResult(content=_gather_brief(question, subdomain))])


def _gather_brief(question: str, subdomain: str) -> str:
    return (
        f"### {subdomain}\n\n"
        f'Canonical findings for **{subdomain}** in the context of "{question}":\n\n'
        f"- Foundational idea underpinning {subdomain.lower()}.\n"
        f"- Common approaches practitioners use for {subdomain.lower()}.\n"
        f"- Key constraint or failure mode to watch for.\n\n"
        f"_Source: loom stub corpus_\n"
    )


def _build_package(question: str, briefs: list[tuple[str, str]]) -> str:
    lines = [f"# Context package: {question}", "", "## Subdomains", ""]
    lines += [f"- {sd}" for sd, _ in briefs]
    lines += ["", "## Findings", ""]
    for _, brief in briefs:
        lines.append(brief.rstrip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _stub_synthesize(package_markdown: str) -> StubLLM:
    return StubLLM([LLMResult(content=package_markdown)])


# --- the recipe ----------------------------------------------------------- #


def context_package_recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
    """The hand-scripted decompose → fan-out → synthesize recipe (ADR-065 §2)."""
    question = str(job_input["question"])
    n = int(job_input.get("n_subdomains", 3))

    # 1. DECOMPOSE ---------------------------------------------------------- #
    decompose_spec = _agent(ctx, "decompose", "decompose", _DECOMPOSE_SYS)
    d_llm: LLMClient | None = _stub_decompose(n) if ctx.stub else None
    d_state = ctx.run_child(
        decompose_spec,
        f"Question: {question}\nList exactly {n} subdomains, one per line.",
        stage="decompose",
        worker_id="decompose",
        llm=d_llm,
    )
    subdomains = _parse_subdomains(d_state.result, n)

    # 2. FAN OUT (parallel worker per subdomain) ---------------------------- #
    def _gather(index_sub: tuple[int, str]) -> tuple[int, str, str]:
        idx, sub = index_sub
        gather_spec = _agent(ctx, f"gather-{_slug(sub)}", "gather", _GATHER_SYS)
        g_llm: LLMClient | None = _stub_gather(question, sub) if ctx.stub else None
        g_state = ctx.run_child(
            gather_spec,
            f"Question: {question}\nSubdomain: {sub}\nWrite the brief.",
            stage="gather",
            worker_id=f"gather-{idx:02d}-{_slug(sub)}",
            llm=g_llm,
        )
        return idx, sub, g_state.result

    max_workers = min(len(subdomains), 5) or 1
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        gathered = sorted(pool.map(_gather, enumerate(subdomains)))

    briefs = [(sub, brief) for _, sub, brief in gathered]

    # 3. SYNTHESIZE --------------------------------------------------------- #
    stub_package = _build_package(question, briefs)
    synth_spec = _agent(ctx, "synthesize", "synthesize", _SYNTHESIZE_SYS)
    s_llm: LLMClient | None = _stub_synthesize(stub_package) if ctx.stub else None
    joined = "\n\n".join(brief for _, brief in briefs)
    s_state = ctx.run_child(
        synth_spec,
        f"Question: {question}\n\nBriefs:\n\n{joined}",
        stage="synthesize",
        worker_id="synthesize",
        llm=s_llm,
        max_turns=6,
    )
    package_markdown = s_state.result or stub_package

    # 4. Artifacts ---------------------------------------------------------- #
    refs = [ctx.artifacts.put("context-package.md", package_markdown)]
    for idx, (sub, brief) in enumerate(briefs):
        refs.append(ctx.artifacts.put(f"subdomain-{idx:02d}-{_slug(sub)}.md", brief))

    sources = [
        {"subdomain": sub, "provenance": "gather-worker", "model": _model_for(ctx, "gather")}
        for sub in subdomains
    ]
    return PipelineResult(
        output={
            "package_markdown": package_markdown,
            "subdomains": subdomains,
            "sources": sources,
        },
        artifacts=refs,
    )


SPEC = PipelineSpec(
    name=PIPELINE_NAME,
    version="0.1.0",
    description="Decompose a research question, fan out canonical gathering, synthesize a context package.",
    input_schema=INPUT_SCHEMA,
    output_schema=OUTPUT_SCHEMA,
    recipe=PIPELINE_NAME,
    agents=("decompose", "gather", "synthesize"),
    models={"decompose": DEFAULT_MODEL, "gather": DEFAULT_MODEL, "synthesize": DEFAULT_MODEL},
    resources=Resources(max_dollars=1.0, max_seconds=600.0, max_tokens=200_000),
)

register_recipe(PIPELINE_NAME, context_package_recipe)
registry.register(SPEC)
