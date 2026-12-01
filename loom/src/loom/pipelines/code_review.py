"""``code-review`` — Loom's second reference pipeline (ADR-065 §17).

Given a code ``diff`` (and optional ``dimensions`` / ``context``) this pipeline
runs a multi-agent code review as a deployable, watchable Mode-B job:

1. **SCOPE** — one worker agent decomposes the diff into review *dimensions*
   (default: ``correctness``, ``security``, ``error-handling``, ``tests``). When
   the caller passes ``dimensions`` explicitly they are used verbatim — the LLM
   decompose is skipped, so the scoping stage is fully deterministic.
2. **FAN OUT** — one reviewer worker **per dimension**, run **in parallel via
   threads**; each is its own Loom run emitting events into the shared log and
   charged against the pipeline budget. A reviewer looks at the diff **only**
   through its dimension's lens and returns findings.
3. **SYNTHESIZE** — one worker merges + de-duplicates + severity-ranks the
   findings into a single review report.

The report is written as an artifact (``review-report.md``) alongside the
structured findings in the result. Output: ``{findings, summary, verdict}``.

Two execution paths share one recipe (ADR-063 uniform ``run()`` facade):

- a **StubLLM** path (``--stub`` / tests) — the scope→review→synthesize
  responses are scripted *off the diff content*, so the whole workflow runs
  offline with no network and no token spend, yet exercises the real
  event-sourced code path (each stage is a genuine :func:`loom.worker.run_worker`
  call). The stub reviewers are genuine pattern detectors: a diff carrying a
  recognizable planted defect (SQL built by concatenation, a bare ``except:``,
  an off-by-one, a removed assertion) is deterministically surfaced in the
  findings — which is what the eval's discrimination gate asserts;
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

PIPELINE_NAME = "code-review"

#: The default review dimensions the scope stage draws from (ADR-065 §17).
DEFAULT_DIMENSIONS = ("correctness", "security", "error-handling", "tests")

#: Severity rank (lower = more urgent) for ordering + verdict.
_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_VALID_SEVERITIES = frozenset(_SEVERITY_ORDER)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "diff": {"type": "string", "minLength": 1},
        "dimensions": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "context": {"type": "string"},
    },
    "required": ["diff"],
    "additionalProperties": False,
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "dimension": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                    "file": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "summary": {"type": "string"},
                },
                "required": ["dimension", "severity", "file", "summary"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string", "minLength": 1},
        "verdict": {"type": "string", "enum": ["approve", "request-changes", "comment"]},
    },
    "required": ["findings", "summary", "verdict"],
    "additionalProperties": False,
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "dimension"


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

_SCOPE_SYS = (
    "You are a code-review scoping agent. Given a diff, list the review "
    "dimensions most worth a focused pass (e.g. correctness, security, "
    "error-handling, tests, performance). Output one dimension per line, no "
    "numbering, no commentary."
)


def _reviewer_sys(dimension: str) -> str:
    return (
        f"You are a code reviewer. Review the diff ONLY through the lens of "
        f"**{dimension}** — ignore every other concern. Report concrete defects "
        f"you can point at in the diff. Output one finding per line in the exact "
        f"format `severity | file | line | summary`, where severity is one of "
        f"critical/high/medium/low and line is the line number (or - if unknown). "
        f"Quote the offending code in the summary. If you find nothing, output a "
        f"single line: none."
    )


_SYNTHESIZE_SYS = (
    "You are a review-synthesis agent. Merge the per-dimension findings into a "
    "single reviewer summary: state the overall verdict, the highest-severity "
    "issues first, and how many issues were found. Write plain prose, no code."
)


# --- diff parsing --------------------------------------------------------- #

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _iter_diff_lines(diff: str) -> list[tuple[str, str, int, str]]:
    """Walk a unified diff → ``(kind, file, lineno, text)`` for +/- lines.

    ``kind`` is ``"added"`` or ``"removed"``; ``file`` is the current ``+++ b/``
    path; ``lineno`` is the new-file line for additions and the old-file line for
    removals; ``text`` is the line with its leading +/- stripped. Context lines
    only advance the counters. Deterministic — the stub reviewers scan this.
    """
    out: list[tuple[str, str, int, str]] = []
    cur_file = "?"
    old_no = new_no = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            cur_file = raw[4:].strip().removeprefix("b/")
            continue
        if raw.startswith("--- "):
            continue
        m = _HUNK_RE.match(raw)
        if m:
            old_no = int(m.group(1))
            new_no = int(m.group(2))
            continue
        if raw.startswith("+"):
            out.append(("added", cur_file, new_no, raw[1:]))
            new_no += 1
        elif raw.startswith("-"):
            out.append(("removed", cur_file, old_no, raw[1:]))
            old_no += 1
        else:  # context (or blank)
            old_no += 1
            new_no += 1
    return out


# --- per-dimension defect detectors (genuine, content-keyed) -------------- #

_Finding = tuple[str, str, int | None, str]  # (severity, file, line, summary)


def _detect_for(dimension: str, lines: list[tuple[str, str, int, str]]) -> list[_Finding]:
    """Run ``dimension``'s detector over the parsed diff lines → findings."""
    detector = _DETECTORS.get(dimension)
    if detector is None:
        return []
    findings: list[_Finding] = []
    for kind, file, lineno, text in lines:
        hit = detector(kind, text)
        if hit is not None:
            severity, summary = hit
            findings.append((severity, file, lineno, summary))
    return findings


def _detect_correctness(kind: str, text: str) -> tuple[str, str] | None:
    if kind != "added":
        return None
    s = text.strip()
    if "range(len(" in s and "+ 1)" in s:
        return "high", f"off-by-one: index runs one past the end — {s}"
    return None


def _detect_security(kind: str, text: str) -> tuple[str, str] | None:
    if kind != "added":
        return None
    s = text.strip()
    low = s.lower()
    sql = any(k in low for k in ("select ", "insert ", "update ", "delete from"))
    concat = 'f"' in s or "f'" in s or '" +' in s or "+ '" in s or "%s" in low
    if sql and concat:
        return "critical", f"possible SQL injection — query built by concatenation: {s}"
    return None


def _detect_error_handling(kind: str, text: str) -> tuple[str, str] | None:
    if kind != "added":
        return None
    s = text.strip()
    if s == "except:" or s.startswith("except:"):
        return "high", f"bare except: swallows all errors — {s}"
    if s.startswith("except") and s.endswith(": pass"):
        return "medium", f"except-pass swallows the error — {s}"
    return None


def _detect_tests(kind: str, text: str) -> tuple[str, str] | None:
    if kind != "removed":
        return None
    s = text.strip()
    if "assert" in s:
        return "high", f"test assertion removed/disabled — {s}"
    return None


_DETECTORS = {
    "correctness": _detect_correctness,
    "security": _detect_security,
    "error-handling": _detect_error_handling,
    "tests": _detect_tests,
}


# --- finding (de)serialization -------------------------------------------- #


def _findings_to_lines(findings: list[_Finding]) -> str:
    """Serialize findings into the reviewer wire format (one per line)."""
    if not findings:
        return "none"
    rows = []
    for severity, file, line, summary in findings:
        rows.append(f"{severity} | {file} | {'-' if line is None else line} | {summary}")
    return "\n".join(rows)


def _parse_findings(text: str, dimension: str) -> list[dict[str, Any]]:
    """Parse a reviewer's `severity | file | line | summary` lines → dicts."""
    out: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.lower() == "none":
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 4:
            continue
        severity = parts[0].lower()
        if severity not in _VALID_SEVERITIES:
            severity = "low"
        lineno: int | None
        try:
            lineno = int(parts[2])
        except ValueError:
            lineno = None
        out.append(
            {
                "dimension": dimension,
                "severity": severity,
                "file": parts[1] or "?",
                "line": lineno,
                "summary": " | ".join(parts[3:]).strip() or "(no detail)",
            }
        )
    return out


def _dedup(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop exact-duplicate findings, then severity-rank (stable)."""
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for f in findings:
        key = (f["dimension"], f["severity"], f["file"], f["line"], f["summary"])
        if key not in seen:
            seen.add(key)
            unique.append(f)
    unique.sort(key=lambda f: _SEVERITY_ORDER.get(f["severity"], 99))
    return unique


def _verdict(findings: list[dict[str, Any]]) -> str:
    severities = {f["severity"] for f in findings}
    if severities & {"critical", "high"}:
        return "request-changes"
    if severities & {"medium", "low"}:
        return "comment"
    return "approve"


def _severity_counts(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(_SEVERITY_ORDER, 0)
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    return counts


def _build_summary(findings: list[dict[str, Any]], dimensions: list[str], verdict: str) -> str:
    dims = ", ".join(dimensions)
    if not findings:
        return (
            f"Reviewed the diff across {len(dimensions)} dimensions ({dims}); no issues "
            f"were found. Verdict: {verdict}."
        )
    counts = _severity_counts(findings)
    breakdown = ", ".join(f"{n} {sev}" for sev, n in counts.items() if n)
    top = findings[0]
    return (
        f"Reviewed the diff across {len(dimensions)} dimensions ({dims}) and found "
        f"{len(findings)} issue(s): {breakdown}. The most severe is a {top['severity']} "
        f"{top['dimension']} issue in {top['file']}: {top['summary']}. Verdict: {verdict}."
    )


def _build_report(findings: list[dict[str, Any]], summary: str, verdict: str) -> str:
    lines = [
        "# Code review report",
        "",
        f"**Verdict:** {verdict}",
        "",
        f"**Summary:** {summary}",
        "",
        "## Findings (severity-ranked)",
        "",
    ]
    if not findings:
        lines.append("_No issues found._")
        return "\n".join(lines).rstrip() + "\n"
    current: str | None = None
    for f in findings:
        if f["severity"] != current:
            current = f["severity"]
            lines.append(f"### {current}")
            lines.append("")
        loc = f["file"] + (f":{f['line']}" if f["line"] is not None else "")
        lines.append(f"- [{f['dimension']}] {loc} — {f['summary']}")
    return "\n".join(lines).rstrip() + "\n"


# --- stub scripts (offline path) ------------------------------------------ #


def _stub_scope(dimensions: list[str]) -> StubLLM:
    return StubLLM([LLMResult(content="\n".join(dimensions))])


def _stub_review(diff: str, dimension: str) -> StubLLM:
    findings = _detect_for(dimension, _iter_diff_lines(diff))
    return StubLLM([LLMResult(content=_findings_to_lines(findings))])


def _stub_synthesize(summary: str) -> StubLLM:
    return StubLLM([LLMResult(content=summary)])


def _parse_dimensions(text: str) -> list[str]:
    """Parse dimension names from a scope agent's final message."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*•").strip()
        line = re.sub(r"^\d+[.)]\s*", "", line).strip()
        if line and line.lower() != "none":
            out.append(line)
    return out or list(DEFAULT_DIMENSIONS)


# --- the recipe ----------------------------------------------------------- #


def code_review_recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
    """The scope → fan-out → synthesize code-review recipe (ADR-065 §17)."""
    diff = str(job_input["diff"])
    context = str(job_input.get("context", ""))

    # 1. SCOPE -------------------------------------------------------------- #
    override = [str(d) for d in job_input.get("dimensions") or []]
    if override:
        # Explicit dimensions → deterministic, no LLM decompose (no scope child).
        dimensions = override
    else:
        scope_spec = _agent(ctx, "scope", "scope", _SCOPE_SYS)
        s_llm: LLMClient | None = _stub_scope(list(DEFAULT_DIMENSIONS)) if ctx.stub else None
        s_state = ctx.run_child(
            scope_spec,
            f"Diff:\n{diff}\n\nList the review dimensions, one per line.",
            stage="scope",
            worker_id="scope",
            llm=s_llm,
        )
        dimensions = _parse_dimensions(s_state.result)

    # 2. FAN OUT (parallel reviewer per dimension) -------------------------- #
    def _review(index_dim: tuple[int, str]) -> tuple[int, list[dict[str, Any]]]:
        idx, dim = index_dim
        review_spec = _agent(ctx, f"review-{_slug(dim)}", "review", _reviewer_sys(dim))
        r_llm: LLMClient | None = _stub_review(diff, dim) if ctx.stub else None
        prompt = f"Dimension: {dim}\n"
        if context:
            prompt += f"PR context: {context}\n"
        prompt += f"\nDiff:\n{diff}\n\nReport findings for the {dim} dimension."
        r_state = ctx.run_child(
            review_spec,
            prompt,
            stage="review",
            worker_id=f"review-{idx:02d}-{_slug(dim)}",
            llm=r_llm,
        )
        return idx, _parse_findings(r_state.result, dim)

    max_workers = min(len(dimensions), 6) or 1
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        reviewed = sorted(pool.map(_review, enumerate(dimensions)), key=lambda t: t[0])

    findings = _dedup([f for _, dim_findings in reviewed for f in dim_findings])
    verdict = _verdict(findings)

    # 3. SYNTHESIZE --------------------------------------------------------- #
    stub_summary = _build_summary(findings, dimensions, verdict)
    synth_spec = _agent(ctx, "synthesize", "synthesize", _SYNTHESIZE_SYS)
    y_llm: LLMClient | None = _stub_synthesize(stub_summary) if ctx.stub else None
    findings_block = _findings_to_lines(
        [(f["severity"], f["file"], f["line"], f["summary"]) for f in findings]
    )
    y_state = ctx.run_child(
        synth_spec,
        f"Verdict: {verdict}\n\nFindings:\n{findings_block}\n\nWrite the reviewer summary.",
        stage="synthesize",
        worker_id="synthesize",
        llm=y_llm,
        max_turns=6,
    )
    summary = y_state.result.strip() or stub_summary

    # 4. Artifacts ---------------------------------------------------------- #
    report = _build_report(findings, summary, verdict)
    refs = [ctx.artifacts.put("review-report.md", report)]

    return PipelineResult(
        output={"findings": findings, "summary": summary, "verdict": verdict},
        artifacts=refs,
    )


SPEC = PipelineSpec(
    name=PIPELINE_NAME,
    version="0.1.0",
    description="Scope a diff into review dimensions, fan out reviewers, synthesize a review report.",
    input_schema=INPUT_SCHEMA,
    output_schema=OUTPUT_SCHEMA,
    recipe=PIPELINE_NAME,
    agents=("scope", "review", "synthesize"),
    models={"scope": DEFAULT_MODEL, "review": DEFAULT_MODEL, "synthesize": DEFAULT_MODEL},
    resources=Resources(max_dollars=1.0, max_seconds=600.0, max_tokens=200_000),
)

register_recipe(PIPELINE_NAME, code_review_recipe)
registry.register(SPEC)
