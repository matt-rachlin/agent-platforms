"""Pipeline eval + certification harness — the method invariant for Mode B.

ADR-065 §5: *a "deployable pipeline" needs a pre-registered eval, exactly as a
deployable agent does. No demo-grade pipeline ships as trustworthy.* This module
is that harness — the exact discipline the lab applies to deployable agents
(pre-registered inputs, deterministic + judge acceptance criteria, N seeds,
bootstrap CIs, a pass^k reliability stat, a cross-family judge, gates → a
verdict), extended from one agent to a whole pipeline workflow.

The shape:

- :class:`EvalCase` — a **frozen input** + its acceptance :class:`Check` list.
  Checks split two ways (:class:`CheckKind`):

  * **DETERMINISTIC** — cheap, exact, no model: output validates against a JSON
    schema (:class:`SchemaCheck`), required substrings/domains are present
    (:class:`SubstringsPresent` / :class:`FieldItemsInText` /
    :class:`SerializedFieldContains`), an artifact exists
    and is non-empty (:class:`ArtifactPresent`), output length is in bounds
    (:class:`LengthBounds`), no forbidden content (:class:`NoForbiddenContent`).
  * **JUDGE** — an LLM-as-judge scores an output *dimension* 1-5 against a
    pre-registered rubric (:class:`JudgeCheck`). A :class:`StubJudge` runs
    offline; a :class:`LiteLLMJudge` hits the lab proxy. The judge **MUST** be a
    different model family than the pipeline's synthesis model (no self-judge —
    judge-calibration §1); :func:`cross_family_note` surfaces that requirement.

- :class:`EvalSuite` — the **pre-registered** eval for one pipeline version: the
  frozen case set + the :class:`Gates`. This is the artifact you register once
  and then run to certify.

- :func:`run_eval` — run the pipeline over each case x ``seeds`` seeds, apply the
  checks, aggregate per-case pass with a bootstrap CI (:func:`loom.stats.bootstrap_ci`)
  and a pass^k reliability stat (:func:`loom.stats.pass_hat_k`), grade against the
  gates, and return an :class:`EvalReport` with a **verdict** (CERTIFIED /
  NOT-CERTIFIED / INCONCLUSIVE).

- The ADR-050 §2a trust ceiling is carried on the report: a **cloud-orchestrated**
  pipeline caps at ``validity_passed`` trust *even when CERTIFIED* — a *verified*
  local deployable needs the delocalize (path a) or distillation (path c) route.
  A CERTIFIED verdict is a *reliability* claim; it does not lift the trust ceiling.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import jsonschema
from jsonschema import ValidationError
from pydantic import BaseModel, ConfigDict

from loom.artifacts import ArtifactRef
from loom.pipeline import TRUST_VALIDITY_PASSED, PipelineRegistry, PipelineResult, PipelineStatus
from loom.pipeline_run import TRUST_LOCAL, run_pipeline
from loom.stats import bootstrap_ci, pass_hat_k
from loom.worker import DEFAULT_MODEL, STUB_MODEL

if TYPE_CHECKING:
    from loom.worker import RunSink

#: The default cross-family judge for a Qwen-family synthesis pipeline: a
#: different family (gpt-oss) so the no-self-judge rule holds by default.
DEFAULT_JUDGE_MODEL = "gpt-oss-120b-cloud"

#: Deterministic seed for the report-level bootstrap CIs so a certification
#: report is byte-stable across re-renders (the lab pins seed=0 for report
#: tables; callers wanting fresh intervals call bootstrap_ci directly).
REPORT_CI_SEED = 0


# --------------------------------------------------------------------------- #
# Check taxonomy
# --------------------------------------------------------------------------- #


class CheckKind(StrEnum):
    """Whether a check is model-free (DETERMINISTIC) or an LLM judge (JUDGE)."""

    DETERMINISTIC = "deterministic"
    JUDGE = "judge"


class CheckResult(BaseModel):
    """The outcome of one :class:`Check` against one pipeline output.

    ``passed`` is the acceptance decision; ``score`` carries a judge's 1-5 rating
    (``None`` for a deterministic check); ``detail`` is a one-line human reason.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    kind: CheckKind
    passed: bool
    score: float | None = None
    detail: str = ""


@dataclass(frozen=True)
class CheckContext:
    """What a :class:`Check` is handed: the case input, the pipeline output +
    result, the artifacts by name, and the judge (``None`` if not configured)."""

    input: dict[str, Any]
    output: dict[str, Any]
    result: PipelineResult
    artifacts: dict[str, ArtifactRef]
    judge: Judge | None = None


@runtime_checkable
class Check(Protocol):
    """An acceptance criterion: ``evaluate(ctx) -> CheckResult``.

    ``kind`` splits the taxonomy (deterministic vs judge); ``name`` labels the
    check in the report. Both are read-only (the concrete checks are frozen
    dataclasses), so they are declared as properties.
    """

    @property
    def name(self) -> str: ...

    @property
    def kind(self) -> CheckKind: ...

    def evaluate(self, ctx: CheckContext) -> CheckResult: ...


def _dig(container: dict[str, Any], path: str) -> Any:
    """Resolve a dotted ``path`` into a nested mapping (``a.b.c``); ``None`` if any
    segment is absent or not a mapping. A path with no ``.`` is a plain key lookup,
    so flat-field callers behave exactly as ``dict.get``."""
    cur: Any = container
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


# --- deterministic checks -------------------------------------------------- #


@dataclass(frozen=True)
class SchemaCheck:
    """Deterministic: the pipeline ``output`` validates against a JSON schema."""

    schema: dict[str, Any]
    name: str = "output_schema_valid"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        try:
            jsonschema.validate(ctx.output, self.schema)
        except ValidationError as exc:
            return CheckResult(name=self.name, kind=self.kind, passed=False, detail=exc.message)
        return CheckResult(name=self.name, kind=self.kind, passed=True, detail="schema valid")


@dataclass(frozen=True)
class SubstringsPresent:
    """Deterministic: every one of ``substrings`` appears in ``output[field]``.

    Use for required domains/terms/citations the output must mention.
    """

    substrings: tuple[str, ...]
    field: str = "package_markdown"
    name: str = "required_substrings"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        text = str(ctx.output.get(self.field, ""))
        missing = [s for s in self.substrings if s not in text]
        if missing:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail=f"missing: {missing}"
            )
        return CheckResult(name=self.name, kind=self.kind, passed=True, detail="all present")


@dataclass(frozen=True)
class FieldItemsInText:
    """Deterministic: every item of ``output[items_field]`` appears in
    ``output[text_field]`` (e.g. each synthesized subdomain is mentioned in the
    package). Cross-field consistency the input alone cannot pin down."""

    items_field: str
    text_field: str
    name: str = "items_in_text"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        items = ctx.output.get(self.items_field) or []
        text = str(ctx.output.get(self.text_field, ""))
        missing = [str(i) for i in items if str(i) not in text]
        if not items:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail="no items to check"
            )
        if missing:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail=f"not mentioned: {missing}"
            )
        return CheckResult(
            name=self.name,
            kind=self.kind,
            passed=True,
            detail=f"all {len(items)} items mentioned",
        )


@dataclass(frozen=True)
class SerializedFieldContains:
    """Deterministic: every ``needle`` appears in the serialized ``output[field]``.

    Unlike :class:`FieldItemsInText` (which checks one output field against
    another), the needles here are **constant** strings the field must contain —
    e.g. a planted-defect signature a code-review pipeline's ``findings`` must
    surface. Non-string fields are JSON-serialized before the substring test, so
    a list of finding objects can be searched as one blob. This is the deterministic
    discrimination gate: it fails closed unless the pipeline actually caught the bug.
    """

    needles: tuple[str, ...]
    field: str = "findings"
    name: str = "serialized_field_contains"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        import json

        value = ctx.output.get(self.field)
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        if not self.needles:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail="no needles to check"
            )
        missing = [n for n in self.needles if n not in text]
        if missing:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail=f"missing: {missing}"
            )
        return CheckResult(
            name=self.name,
            kind=self.kind,
            passed=True,
            detail=f"all {len(self.needles)} needle(s) present in {self.field}",
        )


@dataclass(frozen=True)
class FieldPermutationOf:
    """Deterministic: the list at output path ``field`` is an exact **permutation**
    of the reference list at ``items_field``.

    ``field`` is a dotted path into the pipeline ``output`` (e.g.
    ``recommendation.ranking``); ``items_field`` is a dotted path into the case
    ``input`` by default (``items_source="output"`` reads it from the output
    instead). The two multisets must be equal — a dropped, invented, duplicated,
    or wrong-count member fails the check. Use for a ranked output that must be
    exactly the input set reordered (e.g. a survey's item ranking)."""

    field: str
    items_field: str
    items_source: str = "input"
    name: str = "field_permutation_of"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        actual = _dig(ctx.output, self.field)
        source = ctx.input if self.items_source == "input" else ctx.output
        reference = _dig(source, self.items_field)
        if not isinstance(actual, list) or not isinstance(reference, list):
            return CheckResult(
                name=self.name,
                kind=self.kind,
                passed=False,
                detail=f"{self.field} or {self.items_field} is not a list",
            )
        got = sorted(str(x) for x in actual)
        want = sorted(str(x) for x in reference)
        if got != want:
            return CheckResult(
                name=self.name,
                kind=self.kind,
                passed=False,
                detail=f"not a permutation: got {got} vs {want}",
            )
        return CheckResult(
            name=self.name,
            kind=self.kind,
            passed=True,
            detail=f"exact permutation of {len(reference)} item(s)",
        )


@dataclass(frozen=True)
class ArtifactPresent:
    """Deterministic: a named artifact exists on disk and is at least
    ``min_size`` bytes (a pipeline that claims a document produced a real file)."""

    artifact_name: str
    min_size: int = 1
    name: str = "artifact_present"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        ref = ctx.artifacts.get(self.artifact_name)
        if ref is None:
            return CheckResult(
                name=self.name,
                kind=self.kind,
                passed=False,
                detail=f"no artifact named {self.artifact_name!r}",
            )
        if ref.size < self.min_size or not Path(ref.path).exists():
            return CheckResult(
                name=self.name,
                kind=self.kind,
                passed=False,
                detail=f"{self.artifact_name}: size={ref.size} exists={Path(ref.path).exists()}",
            )
        return CheckResult(
            name=self.name,
            kind=self.kind,
            passed=True,
            detail=f"{self.artifact_name} ({ref.size} bytes)",
        )


@dataclass(frozen=True)
class LengthBounds:
    """Deterministic: ``len(output[field])`` is within ``[min_len, max_len]``
    (``max_len=None`` = no upper bound). Guards a too-short or runaway output."""

    field: str
    min_len: int = 1
    max_len: int | None = None
    name: str = "length_bounds"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        n = len(str(ctx.output.get(self.field, "")))
        if n < self.min_len or (self.max_len is not None and n > self.max_len):
            bound = f">={self.min_len}" + (f",<={self.max_len}" if self.max_len else "")
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail=f"len={n} not {bound}"
            )
        return CheckResult(name=self.name, kind=self.kind, passed=True, detail=f"len={n}")


@dataclass(frozen=True)
class NoForbiddenContent:
    """Deterministic: none of ``forbidden`` (case-insensitive) appears in
    ``output[field]`` — a refusal string, a leaked secret marker, boilerplate."""

    forbidden: tuple[str, ...]
    field: str = "package_markdown"
    name: str = "no_forbidden_content"
    kind: CheckKind = CheckKind.DETERMINISTIC

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        text = str(ctx.output.get(self.field, "")).lower()
        found = [f for f in self.forbidden if f.lower() in text]
        if found:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail=f"forbidden: {found}"
            )
        return CheckResult(name=self.name, kind=self.kind, passed=True, detail="clean")


# --- judge (LLM-as-judge) -------------------------------------------------- #


@dataclass(frozen=True)
class JudgeScore:
    """A judge's rating of one output dimension: ``score`` (1-5) + a reason."""

    score: float
    reasoning: str


@runtime_checkable
class Judge(Protocol):
    """An LLM-as-judge: score a single output on one dimension against a rubric.

    ``model`` identifies the judge model (its family must differ from the
    pipeline's synthesis model — the no-self-judge rule, judge-calibration §1).
    """

    model: str

    def score(
        self, *, rubric: str, content: str, dimension: str, question: str = ""
    ) -> JudgeScore: ...


@dataclass
class StubJudge:
    """Deterministic offline judge — no network, for tests and ``--stub`` demos.

    Returns ``fixed_score`` for non-empty content and ``1.0`` for empty content
    (so a degenerate output still fails a judge gate). It is **not** a
    certification-grade judge (no cross-family guarantee); a real certification
    run uses :class:`LiteLLMJudge` with a cross-family model.
    """

    fixed_score: float = 4.0
    model: str = "stub-judge"

    def score(self, *, rubric: str, content: str, dimension: str, question: str = "") -> JudgeScore:
        if not content.strip():
            return JudgeScore(1.0, f"empty content — {dimension} not assessable")
        return JudgeScore(self.fixed_score, f"stub judge: {dimension} = {self.fixed_score}")


@dataclass
class LiteLLMJudge:
    """Live LLM-as-judge via the lab litellm proxy (:4000).

    Cross-family requirement (judge-calibration §1): ``model`` must be a
    different model family than the pipeline's synthesis model — never the
    generator judging itself. The default :data:`DEFAULT_JUDGE_MODEL`
    (``gpt-oss-120b-cloud``) is cross-family for the Qwen-family reference
    pipeline. Temperature 0, ``max_tokens`` 256 (judge-calibration §5); the
    parser is tolerant (JSON → ``score: N`` → leading number).
    """

    model: str = DEFAULT_JUDGE_MODEL
    base_url: str | None = None
    timeout: float = 120.0

    def score(self, *, rubric: str, content: str, dimension: str, question: str = "") -> JudgeScore:
        import httpx

        from loom.worker import LITELLM_BASE_URL, litellm_key

        base = self.base_url or LITELLM_BASE_URL
        system = (
            "You are a strict evaluation judge. Score the OUTPUT on the given "
            "dimension against the RUBRIC. Integer score 1 to 5 "
            "(1 = fails the rubric, 5 = fully satisfies it). "
            'Reply with JSON only: {"score": <int 1-5>, "reasoning": "<one sentence>"}.'
        )
        user = (
            f"DIMENSION: {dimension}\nRUBRIC: {rubric}\n"
            + (f"RESEARCH QUESTION: {question}\n" if question else "")
            + f"\nOUTPUT:\n{content}"
        )
        headers = {"Content-Type": "application/json"}
        key = litellm_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        resp = httpx.post(
            f"{base}/v1/chat/completions",
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": 0.0,
                "max_tokens": 256,
            },
            headers=headers,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"].get("content") or ""
        return parse_judge_response(text)


def parse_judge_response(text: str) -> JudgeScore:
    """Tolerant judge-output parser: JSON → ``score: N`` → leading number.

    Clamps the score to ``[1, 5]``. A wholly unparseable reply yields a
    fail-safe ``1.0`` with the raw text as the reason (never silently a pass).
    """
    import json
    import re

    stripped = text.strip()
    # 1. JSON object anywhere in the reply.
    match = re.search(r"\{.*\}", stripped, re.DOTALL)
    if match:
        try:
            obj = json.loads(match.group(0))
            score = float(obj["score"])
            reason = str(obj.get("reasoning", "")) or "(no reasoning)"
            return JudgeScore(_clamp_score(score), reason)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass
    # 2. "score: N" pattern.
    match = re.search(r"score[\"'\s:=]+(\d+(?:\.\d+)?)", stripped, re.IGNORECASE)
    if match:
        return JudgeScore(_clamp_score(float(match.group(1))), stripped[:200])
    # 3. Leading number.
    match = re.match(r"\s*(\d+(?:\.\d+)?)", stripped)
    if match:
        return JudgeScore(_clamp_score(float(match.group(1))), stripped[:200])
    return JudgeScore(1.0, f"unparseable judge reply: {stripped[:120]!r}")


def _clamp_score(score: float) -> float:
    return max(1.0, min(5.0, score))


@dataclass(frozen=True)
class JudgeCheck:
    """Judge: an LLM scores ``output[field]`` on ``dimension`` against ``rubric``.

    ``passed`` is per-seed informational (``score >= min_score``); the suite gate
    grades the **mean** judge score across the whole run. A missing judge fails
    the check loudly (``score=None``) rather than silently passing.
    """

    rubric: str
    dimension: str = "coherence"
    field: str = "package_markdown"
    min_score: float = 3.5
    name: str = "judge"
    kind: CheckKind = CheckKind.JUDGE

    def evaluate(self, ctx: CheckContext) -> CheckResult:
        if ctx.judge is None:
            return CheckResult(
                name=self.name, kind=self.kind, passed=False, detail="no judge configured"
            )
        # ``field`` may be a dotted path into a nested output object (e.g.
        # ``recommendation.rationale``); a plain key resolves identically to .get.
        value = _dig(ctx.output, self.field)
        content = "" if value is None else str(value)
        js = ctx.judge.score(
            rubric=self.rubric,
            content=content,
            dimension=self.dimension,
            question=str(ctx.input.get("question", "")),
        )
        return CheckResult(
            name=self.name,
            kind=self.kind,
            passed=js.score >= self.min_score,
            score=js.score,
            detail=js.reasoning,
        )


# --------------------------------------------------------------------------- #
# Cross-family judge discipline (no self-judge — judge-calibration §1)
# --------------------------------------------------------------------------- #

_FAMILIES = (
    "qwen",
    "gpt-oss",
    "deepseek",
    "kimi",
    "llama",
    "gemma",
    "mistral",
    "claude",
    "gpt-4",
    "gpt-3",
)


def model_family(model_id: str) -> str:
    """Coarse model-family label used for the cross-family judge check."""
    m = model_id.lower()
    for fam in _FAMILIES:
        if fam in m:
            return fam
    return m.split("-")[0] or m


def cross_family_note(
    synthesis_model: str, judge_model: str | None, *, stub: bool, has_judge: bool
) -> str:
    """One-line note on whether the judge satisfies the cross-family rule.

    The judge MUST be a different model family than the pipeline's synthesis
    model (no self-judge — judge-calibration §1). This surfaces that requirement
    on every report: an offline stub eval is explicitly flagged as *not*
    certification-grade; a same-family live judge is flagged as a violation.
    """
    if not has_judge:
        return "NO JUDGE configured — judge checks fail closed; a certification run needs a judge"
    if stub:
        return (
            "offline stub eval — StubJudge is deterministic and NOT a cross-family "
            "certification judge; cross-family requirement N/A for a stub run"
        )
    jf = model_family(judge_model or "")
    sf = model_family(synthesis_model)
    if jf == sf:
        return (
            f"CROSS-FAMILY VIOLATION: judge {judge_model!r} shares family {jf!r} with the "
            f"synthesis model {synthesis_model!r} — no-self-judge rule (judge-calibration §1)"
        )
    return (
        f"cross-family OK: judge {judge_model!r} (family {jf}) differs from synthesis "
        f"{synthesis_model!r} (family {sf})"
    )


# --------------------------------------------------------------------------- #
# Suite + gates
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EvalCase:
    """A frozen input + its acceptance criteria (the pre-registered case)."""

    input: dict[str, Any]
    checks: tuple[Check, ...]
    name: str = "case"


class Gates(BaseModel):
    """Certification thresholds a pipeline must clear to be CERTIFIED.

    - ``deterministic_pass_rate`` — the aggregate deterministic pass rate (over
      every case x seed) must be ``>=`` this (``1.0`` = 100%).
    - ``mean_judge_score`` — if set, the mean judge score must be ``>=`` this;
      requires the suite to carry judge checks or the verdict is INCONCLUSIVE.
    - ``reliability_k`` — if set, pass^k is computed per case over its seeds and
      the mean (over cases where it is estimable) must be ``>= reliability_threshold``.
      ``seeds < reliability_k`` ⇒ pass^k is not estimable ⇒ INCONCLUSIVE.
    """

    model_config = ConfigDict(frozen=True)

    deterministic_pass_rate: float = 1.0
    mean_judge_score: float | None = None
    reliability_k: int | None = None
    reliability_threshold: float = 1.0


@dataclass(frozen=True)
class EvalSuite:
    """The pre-registered eval for one pipeline version (ADR-065 §5).

    A frozen ``cases`` set + the ``gates``. Register it once; running it is what
    certifies (or refuses to certify) the pipeline. ``version`` pins the exact
    pipeline version the suite was written against.
    """

    pipeline_name: str
    version: str
    cases: tuple[EvalCase, ...]
    gates: Gates = field(default_factory=Gates)


#: The ``pipeline_name → EvalSuite`` registry (pre-registered evals).
_SUITES: dict[str, EvalSuite] = {}


def register_suite(suite: EvalSuite) -> None:
    """Register a pre-registered eval suite under its pipeline name."""
    _SUITES[suite.pipeline_name] = suite


def resolve_suite(name: str) -> EvalSuite:
    """Return the eval suite registered for pipeline ``name`` or raise ``KeyError``."""
    try:
        return _SUITES[name]
    except KeyError:
        known = ", ".join(sorted(_SUITES)) or "(none)"
        raise KeyError(f"no eval suite for pipeline {name!r}; known: {known}") from None


def suite_names() -> list[str]:
    """Sorted names of pipelines that have a pre-registered eval suite."""
    return sorted(_SUITES)


# --------------------------------------------------------------------------- #
# Report models
# --------------------------------------------------------------------------- #


class Verdict(StrEnum):
    """The certification decision (drives the CLI exit code)."""

    CERTIFIED = "CERTIFIED"
    NOT_CERTIFIED = "NOT-CERTIFIED"
    INCONCLUSIVE = "INCONCLUSIVE"


class GateResult(BaseModel):
    """One gate's threshold vs the observed statistic + the pass/fail decision."""

    model_config = ConfigDict(frozen=True)

    name: str
    threshold: float
    observed: float | None
    passed: bool
    note: str = ""


class CaseReport(BaseModel):
    """Per-case aggregate: deterministic pass rate + CI, judge mean + CI, pass^k."""

    model_config = ConfigDict(frozen=True)

    name: str
    n_seeds: int
    deterministic_pass_rate: float
    det_ci_lo: float
    det_ci_hi: float
    judge_mean: float | None
    judge_ci_lo: float | None
    judge_ci_hi: float | None
    reliability_k: int | None
    pass_hat_k: float | None
    checks_sample: list[CheckResult]


class Aggregate(BaseModel):
    """Run-wide aggregate over every (case, seed) cell, with bootstrap CIs."""

    model_config = ConfigDict(frozen=True)

    n_cells: int
    deterministic_pass_rate: float
    det_ci_lo: float
    det_ci_hi: float
    mean_judge_score: float | None
    judge_ci_lo: float | None
    judge_ci_hi: float | None
    mean_pass_hat_k: float | None


class EvalReport(BaseModel):
    """The certification report: per-case + aggregate stats, gates, and verdict.

    Carries the ADR-050 §2a trust handling: ``observed_trust`` is the ceiling the
    run actually hit (``local`` for a pure-local/stub run, ``validity_passed``
    once any cloud model participated), and ``trust_note`` states that a CERTIFIED
    cloud-orchestrated pipeline still caps at ``validity_passed`` — a *verified*
    local deployable needs the delocalize (path a) or distillation (path c) route.
    ``judge_note`` records the cross-family judge discipline (§1).
    """

    model_config = ConfigDict(frozen=True)

    pipeline_name: str
    version: str
    seeds: int
    verdict: Verdict
    judge_model: str | None
    judge_note: str
    observed_trust: str
    trust_ceiling: str
    trust_note: str
    cases: list[CaseReport]
    aggregate: Aggregate
    gates: list[GateResult]


# --------------------------------------------------------------------------- #
# The harness
# --------------------------------------------------------------------------- #


@dataclass
class _CellOutcome:
    """One (case, seed) cell: deterministic pass + collected judge scores."""

    deterministic_passed: bool
    judge_scores: list[float]
    results: list[CheckResult]


def _run_cell(spec_output: PipelineResult, case: EvalCase, judge: Judge | None) -> _CellOutcome:
    """Apply a case's checks to one pipeline result → the cell outcome."""
    artifacts = {a.name: a for a in spec_output.artifacts}
    ctx = CheckContext(
        input=case.input,
        output=spec_output.output,
        result=spec_output,
        artifacts=artifacts,
        judge=judge,
    )
    results = [c.evaluate(ctx) for c in case.checks]
    det = [r for r in results if r.kind is CheckKind.DETERMINISTIC]
    # A cell fails deterministically if the pipeline run itself did not succeed,
    # or any deterministic check failed. No deterministic checks ⇒ vacuously ok.
    run_ok = spec_output.status is PipelineStatus.OK
    deterministic_passed = run_ok and all(r.passed for r in det)
    judge_scores = [r.score for r in results if r.kind is CheckKind.JUDGE and r.score is not None]
    return _CellOutcome(
        deterministic_passed=deterministic_passed, judge_scores=judge_scores, results=results
    )


def run_eval(
    suite: EvalSuite,
    pipeline_registry: PipelineRegistry,
    store: RunSink,
    *,
    seeds: int = 8,
    judge: Judge | None = None,
    stub: bool = False,
    artifact_root: Path | str | None = None,
    ci_seed: int = REPORT_CI_SEED,
    progress: Callable[[int, int, str], None] | None = None,
) -> EvalReport:
    """Run ``suite`` over the pipeline x ``seeds`` seeds → a certification report.

    For each case, the pipeline runs ``seeds`` times (emitting the same event log
    each time — every eval run is a watchable Loom run); the checks are applied
    per seed, per-case pass is aggregated with a bootstrap CI and a pass^k
    reliability stat, and the whole run is graded against ``suite.gates`` → a
    verdict. The judge (if the suite has judge checks) MUST be cross-family with
    the pipeline's synthesis model; :func:`cross_family_note` records that on the
    report. ``progress(done, total, label)`` is called after every cell for a
    labjobs bar. The ADR-050 §2a trust ceiling is carried on the report unchanged.
    """
    spec = pipeline_registry.get(suite.pipeline_name, version=suite.version)
    synth_model = STUB_MODEL if stub else spec.models.get("synthesize", DEFAULT_MODEL)
    judge_note = cross_family_note(
        synth_model, judge.model if judge else None, stub=stub, has_judge=judge is not None
    )

    total = len(suite.cases) * seeds
    done = 0
    used_validity_passed = False

    case_reports: list[CaseReport] = []
    all_det: list[bool] = []
    all_judge: list[float] = []
    per_case_phk: list[float] = []
    any_phk_estimable = False

    for case in suite.cases:
        cell_det: list[bool] = []
        cell_judge: list[float] = []
        sample_results: list[CheckResult] = []
        for seed_i in range(seeds):
            # use_cache is deliberately NOT passed: caching across seeds would make
            # every seed after the first re-serve the cached result, collapsing the
            # pass^k reliability gate to a trivial 1.0. Each seed must run fresh.
            result = run_pipeline(spec, case.input, store, stub=stub, artifact_root=artifact_root)
            if result.trust == TRUST_VALIDITY_PASSED:
                used_validity_passed = True
            outcome = _run_cell(result, case, judge)
            cell_det.append(outcome.deterministic_passed)
            cell_judge.extend(outcome.judge_scores)
            if seed_i == 0:
                sample_results = outcome.results
            done += 1
            if progress is not None:
                progress(done, total, f"{case.name} seed {seed_i + 1}/{seeds}")

        all_det.extend(cell_det)
        all_judge.extend(cell_judge)
        det_mean, det_lo, det_hi = bootstrap_ci([1.0 if d else 0.0 for d in cell_det], seed=ci_seed)
        phk = (
            pass_hat_k(cell_det, suite.gates.reliability_k)
            if suite.gates.reliability_k is not None
            else None
        )
        if phk is not None:
            per_case_phk.append(phk)
            any_phk_estimable = True
        if cell_judge:
            j_mean, j_lo, j_hi = bootstrap_ci(cell_judge, seed=ci_seed)
            judge_mean: float | None = j_mean
            judge_lo: float | None = j_lo
            judge_hi: float | None = j_hi
        else:
            judge_mean = judge_lo = judge_hi = None
        case_reports.append(
            CaseReport(
                name=case.name,
                n_seeds=seeds,
                deterministic_pass_rate=det_mean,
                det_ci_lo=det_lo,
                det_ci_hi=det_hi,
                judge_mean=judge_mean,
                judge_ci_lo=judge_lo,
                judge_ci_hi=judge_hi,
                reliability_k=suite.gates.reliability_k,
                pass_hat_k=phk,
                checks_sample=sample_results,
            )
        )

    aggregate = _aggregate(all_det, all_judge, per_case_phk, any_phk_estimable, ci_seed)
    observed_trust = TRUST_VALIDITY_PASSED if used_validity_passed else TRUST_LOCAL
    gates, verdict = _grade(suite.gates, aggregate, seeds)
    trust_note = _trust_note(observed_trust, spec.trust_ceiling, verdict)

    return EvalReport(
        pipeline_name=suite.pipeline_name,
        version=suite.version,
        seeds=seeds,
        verdict=verdict,
        judge_model=judge.model if judge else None,
        judge_note=judge_note,
        observed_trust=observed_trust,
        trust_ceiling=spec.trust_ceiling,
        trust_note=trust_note,
        cases=case_reports,
        aggregate=aggregate,
        gates=gates,
    )


def _aggregate(
    all_det: list[bool],
    all_judge: list[float],
    per_case_phk: list[float],
    any_phk_estimable: bool,
    ci_seed: int,
) -> Aggregate:
    """Pool every (case, seed) cell into the run-wide aggregate + CIs."""
    det_mean, det_lo, det_hi = bootstrap_ci([1.0 if d else 0.0 for d in all_det], seed=ci_seed)
    if all_judge:
        j_mean, j_lo, j_hi = bootstrap_ci(all_judge, seed=ci_seed)
        mean_judge: float | None = j_mean
        judge_lo: float | None = j_lo
        judge_hi: float | None = j_hi
    else:
        mean_judge = judge_lo = judge_hi = None
    mean_phk = math_fmean(per_case_phk) if (any_phk_estimable and per_case_phk) else None
    return Aggregate(
        n_cells=len(all_det),
        deterministic_pass_rate=det_mean,
        det_ci_lo=det_lo,
        det_ci_hi=det_hi,
        mean_judge_score=mean_judge,
        judge_ci_lo=judge_lo,
        judge_ci_hi=judge_hi,
        mean_pass_hat_k=mean_phk,
    )


def math_fmean(values: Sequence[float]) -> float:
    """Mean of a non-empty sequence (kept local; ``statistics.fmean`` shim)."""
    return sum(values) / len(values)


def _grade(gates: Gates, agg: Aggregate, seeds: int) -> tuple[list[GateResult], Verdict]:
    """Grade the aggregate against the gates → gate results + a verdict.

    INCONCLUSIVE (insufficient data) dominates: a judge gate with no judge
    scores, or a reliability gate whose pass^k is not estimable (``seeds <
    reliability_k``), yields INCONCLUSIVE — never a false CERTIFIED and never a
    false NOT-CERTIFIED on missing evidence. Otherwise CERTIFIED iff every gate
    passes, else NOT-CERTIFIED.
    """
    results: list[GateResult] = []
    inconclusive = False

    det_pass = agg.deterministic_pass_rate >= gates.deterministic_pass_rate
    results.append(
        GateResult(
            name="deterministic_pass_rate",
            threshold=gates.deterministic_pass_rate,
            observed=agg.deterministic_pass_rate,
            passed=det_pass,
            note=f"95% CI [{agg.det_ci_lo:.3f}, {agg.det_ci_hi:.3f}]",
        )
    )

    if gates.mean_judge_score is not None:
        if agg.mean_judge_score is None:
            inconclusive = True
            results.append(
                GateResult(
                    name="mean_judge_score",
                    threshold=gates.mean_judge_score,
                    observed=None,
                    passed=False,
                    note="no judge scores collected — gate not evaluable",
                )
            )
        else:
            jp = agg.mean_judge_score >= gates.mean_judge_score
            lo = agg.judge_ci_lo if agg.judge_ci_lo is not None else agg.mean_judge_score
            hi = agg.judge_ci_hi if agg.judge_ci_hi is not None else agg.mean_judge_score
            results.append(
                GateResult(
                    name="mean_judge_score",
                    threshold=gates.mean_judge_score,
                    observed=agg.mean_judge_score,
                    passed=jp,
                    note=f"95% CI [{lo:.3f}, {hi:.3f}]",
                )
            )

    if gates.reliability_k is not None:
        if seeds < gates.reliability_k or agg.mean_pass_hat_k is None:
            inconclusive = True
            results.append(
                GateResult(
                    name=f"reliability_pass_hat_{gates.reliability_k}",
                    threshold=gates.reliability_threshold,
                    observed=None,
                    passed=False,
                    note=f"pass^{gates.reliability_k} not estimable (seeds={seeds})",
                )
            )
        else:
            rp = agg.mean_pass_hat_k >= gates.reliability_threshold
            results.append(
                GateResult(
                    name=f"reliability_pass_hat_{gates.reliability_k}",
                    threshold=gates.reliability_threshold,
                    observed=agg.mean_pass_hat_k,
                    passed=rp,
                    note=f"mean pass^{gates.reliability_k} over cases",
                )
            )

    if inconclusive:
        return results, Verdict.INCONCLUSIVE
    if all(g.passed for g in results):
        return results, Verdict.CERTIFIED
    return results, Verdict.NOT_CERTIFIED


def _trust_note(observed_trust: str, trust_ceiling: str, verdict: Verdict) -> str:
    """The ADR-050 §2a note carried on every report (trust ≠ reliability)."""
    if observed_trust == TRUST_LOCAL:
        return (
            "pure-local/stub run — no cloud actor in the loop; trust=local. "
            "A CERTIFIED verdict here is a reliability claim, not a trust promotion."
        )
    base = (
        f"cloud-orchestrated — capped at {TRUST_VALIDITY_PASSED} (ADR-050 §2a) even when "
        f"CERTIFIED; spec trust_ceiling={trust_ceiling}. A CERTIFIED verdict certifies "
        "RELIABILITY, it does NOT lift the trust ceiling. A verified local deployable "
        "requires the delocalize (path a: swap cloud→local, re-run this suite) or "
        "distillation (path c: RFT a local model on traces, verify all-local) route."
    )
    if verdict is Verdict.CERTIFIED:
        return "CERTIFIED @ validity_passed. " + base
    return base
