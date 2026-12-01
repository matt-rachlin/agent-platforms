"""Pipeline abstraction — Mode-B's layer above callable agents (ADR-065).

A **pipeline** is a named, versioned agentic *workflow*: a composition of
callable agents (ADR-063) + an orchestration *recipe* + typed JSON-Schema IO
contracts. Where a callable agent (:mod:`loom.worker`) is one run loop, a
pipeline is the whole workflow — decompose, fan-out, synthesis — and it runs as
an ordinary Loom run emitting the same event log (:mod:`loom.store`), so a
headless container job is watchable in the dashboard exactly like an interactive
run (the ADR-065 unification).

This module holds the static pieces:

- :class:`PipelineSpec` — the pinned declaration (schemas, recipe name, agents,
  models per role, resource budget, trust ceiling).
- :class:`Recipe` / :func:`register_recipe` — the recipe registry. Pre-Slice-4 a
  recipe is a **hand-scripted** Python callable (the EXP-072 scaffold pattern);
  the general orchestrator that would author recipes automatically is gated.
- :class:`PipelineContext` — what a recipe is handed at run time: the store/bus,
  a :meth:`~PipelineContext.run_child` helper (start a child worker run that
  emits into the *same* event log), the artifact sink, the parent ``run_id``,
  the per-role model map, and the :class:`CloudBudget`.
- :class:`PipelineResult` / :class:`Cost` — the recipe's output.
- :class:`CloudBudget` — the per-pipeline spend/time/token cap (ADR-050 §6 role
  labels; ADR-065 governance §4).
- :class:`PipelineRegistry` — the ``name → PipelineSpec`` table (twin of the
  callable-agent registry).

The job harness that validates IO, emits the top-level run, and enforces the
budget lives in :mod:`loom.pipeline_run`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field
from ulid import ULID

from loom.artifacts import ArtifactRef, ArtifactStore
from loom.events import SOURCE_ORCHESTRATOR, Event, EventType
from loom.worker import (
    STUB_MODEL,
    AgentSpec,
    LLMClient,
    RunSink,
    StubLLM,
    run_worker,
)

if TYPE_CHECKING:
    from loom.bus import Bus
    from loom.store import RunState


# --------------------------------------------------------------------------- #
# Status + cost + budget
# --------------------------------------------------------------------------- #


class PipelineStatus(StrEnum):
    """Terminal status of a pipeline run — drives the CLI exit-code taxonomy."""

    OK = "ok"
    BAD_INPUT = "bad_input"
    FAILED = "failed"
    ERRORED = "errored"
    BUDGET_EXCEEDED = "budget_exceeded"


class BudgetExceeded(Exception):
    """Raised when a pipeline run exceeds its dollars/tokens/time cap."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Resources(BaseModel):
    """A pipeline's resource ceiling (ADR-065 §4). ``None`` = uncapped."""

    model_config = ConfigDict(frozen=True)

    max_dollars: float | None = None
    max_seconds: float | None = None
    max_tokens: int | None = None


class Cost(BaseModel):
    """Accrued cost of a pipeline run, with an ADR-050 §6 per-role breakdown."""

    dollars: float = 0.0
    tokens: int = 0
    seconds: float = 0.0
    by_role: dict[str, dict[str, float]] = Field(default_factory=dict)


@dataclass
class CloudBudget:
    """A per-pipeline spend/time/token cap with ADR-050 §6 role labelling.

    Every :meth:`charge` is attributed to a *role* (``decompose`` / ``gather`` /
    ``synthesize`` / …) so the cost breakdown mirrors the ADR-050 orchestration
    tiers. :meth:`charge` accrues then :meth:`check` enforces — raising
    :class:`BudgetExceeded` when any cap is crossed; the harness catches it and
    returns a distinct ``budget_exceeded`` status with the partial result.
    """

    max_dollars: float | None = None
    max_seconds: float | None = None
    max_tokens: int | None = None
    started: float = field(default_factory=monotonic)
    dollars: float = 0.0
    tokens: int = 0
    by_role: dict[str, dict[str, float]] = field(default_factory=dict)

    @classmethod
    def from_resources(cls, resources: Resources) -> CloudBudget:
        """Build a budget from a pipeline's declared :class:`Resources`."""
        return cls(
            max_dollars=resources.max_dollars,
            max_seconds=resources.max_seconds,
            max_tokens=resources.max_tokens,
        )

    def charge(self, *, role: str, dollars: float = 0.0, tokens: int = 0) -> None:
        """Accrue cost against ``role`` and enforce every cap (may raise)."""
        self.dollars += dollars
        self.tokens += tokens
        bucket = self.by_role.setdefault(role, {"dollars": 0.0, "tokens": 0.0})
        bucket["dollars"] += dollars
        bucket["tokens"] += tokens
        self.check()

    def check(self) -> None:
        """Raise :class:`BudgetExceeded` if any cap is now crossed."""
        if self.max_tokens is not None and self.tokens > self.max_tokens:
            raise BudgetExceeded(f"token cap exceeded: {self.tokens} > {self.max_tokens}")
        if self.max_dollars is not None and self.dollars > self.max_dollars:
            raise BudgetExceeded(f"dollar cap exceeded: ${self.dollars:.4f} > ${self.max_dollars}")
        self.check_time()

    def check_time(self) -> None:
        """Raise :class:`BudgetExceeded` if the wall-clock cap is crossed."""
        if self.max_seconds is not None and self.elapsed() > self.max_seconds:
            raise BudgetExceeded(f"time cap exceeded: {self.elapsed():.2f}s > {self.max_seconds}s")

    def elapsed(self) -> float:
        return monotonic() - self.started

    def to_cost(self) -> Cost:
        """Snapshot the accrued cost as a serializable :class:`Cost`."""
        return Cost(
            dollars=self.dollars,
            tokens=self.tokens,
            seconds=self.elapsed(),
            by_role=self.by_role,
        )


# --------------------------------------------------------------------------- #
# Spec + result + registry
# --------------------------------------------------------------------------- #

#: Default trust ceiling for a cloud-orchestrated pipeline (ADR-050 §2a): a
#: cloud model in the loop caps the output at ``validity_passed``; a *verified*
#: result requires the delocalize or distillation path.
TRUST_VALIDITY_PASSED = "validity_passed"


class PipelineSpec(BaseModel):
    """A named, versioned agentic workflow declaration (ADR-065 §1).

    ``recipe`` is the registered name of the orchestration callable (resolved via
    :func:`resolve_recipe`); ``agents`` names the callable-agent specs it
    composes; ``models`` pins a model id per ADR-050 role; ``resources`` is the
    per-pipeline budget; ``trust_ceiling`` caps the output trust (ADR-050 §2a).
    Frozen so a registered spec is an immutable pinned artifact.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    version: str = "0.1.0"
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    recipe: str = ""
    agents: tuple[str, ...] = ()
    models: dict[str, str] = Field(default_factory=dict)
    resources: Resources = Field(default_factory=Resources)
    trust_ceiling: str = TRUST_VALIDITY_PASSED


class PipelineResult(BaseModel):
    """A pipeline run's result (ADR-065 §1).

    ``output`` is validated against the spec's ``output_schema`` by the harness;
    ``artifacts`` reference the files on disk; ``status``/``cost``/``run_id``/
    ``trust`` are filled in by :func:`loom.pipeline_run.run_pipeline`. A recipe
    returns ``output`` + ``artifacts``; the harness augments the rest.
    """

    output: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    status: PipelineStatus = PipelineStatus.OK
    cost: Cost = Field(default_factory=Cost)
    run_id: str = ""
    trust: str = TRUST_VALIDITY_PASSED
    error: str = ""


# --------------------------------------------------------------------------- #
# Recipe registry — hand-scripted callables (pre-Slice-4)
# --------------------------------------------------------------------------- #


@runtime_checkable
class Recipe(Protocol):
    """A pipeline orchestration: ``(job_input, ctx) → PipelineResult``.

    Pre-Slice-4 a recipe is hand-scripted Python composing callable agents
    directly (the EXP-072 scaffold pattern). The general orchestrator that would
    synthesize recipes automatically, and pipeline-calls-pipeline composition,
    stay gated (ADR-065 §6).
    """

    def __call__(self, job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult: ...


_RECIPES: dict[str, Recipe] = {}


def register_recipe(name: str, recipe: Recipe) -> None:
    """Register a recipe callable under ``name`` (add or replace)."""
    _RECIPES[name] = recipe


def resolve_recipe(name: str) -> Recipe:
    """Return the recipe registered under ``name``, or raise ``KeyError``."""
    try:
        return _RECIPES[name]
    except KeyError:
        known = ", ".join(sorted(_RECIPES)) or "(none)"
        raise KeyError(f"unknown recipe {name!r}; known: {known}") from None


# --------------------------------------------------------------------------- #
# Pipeline context — what a recipe is handed at run time
# --------------------------------------------------------------------------- #


def _estimate_tokens(text: str) -> int:
    """A rough token estimate (~4 chars/token) for budget accounting."""
    return max(1, len(text) // 4)


@dataclass
class PipelineContext:
    """The runtime handed to a recipe (ADR-065 §1).

    Gives a recipe everything it needs to compose callable agents *as child Loom
    runs on the same event log*: the shared ``store``/``bus``, a
    :meth:`run_child` helper, the ``artifacts`` sink, the parent ``run_id``, the
    per-role ``models`` map, the ``budget``, and the ``stub`` flag (offline vs
    live). Every child worker run is a distinct ``run_id`` derived from the
    parent, and a parent-side breadcrumb event links it into the parent's log —
    so the fan-out is visible as one tree in the dashboard.
    """

    store: RunSink
    bus: Bus | None
    artifacts: ArtifactStore
    run_id: str
    models: dict[str, str]
    budget: CloudBudget
    stub: bool = False
    use_cache: bool = False
    used_cloud: bool = False
    _last_event_id: str | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def emit(
        self,
        etype: EventType,
        payload: dict[str, Any],
        *,
        caused_by: str | None = None,
    ) -> Event:
        """Append an event to the *parent* pipeline run (source=orchestrator).

        Chains ``caused_by`` off the previous parent event by default so the
        pipeline run reads as a coherent causal thread. Thread-safe: the fan-out
        stage calls this from worker threads, so parent-run appends and the
        ``_last_event_id`` cursor are guarded by a lock.
        """
        with self._lock:
            ev = Event.new(
                self.run_id,
                etype,
                SOURCE_ORCHESTRATOR,
                payload,
                caused_by=caused_by if caused_by is not None else self._last_event_id,
            )
            stored = self.store.append_event(ev)
            self._last_event_id = stored.id
            return stored

    def child_run_id(self, stage: str, worker_id: str) -> str:
        """Deterministic child ``run_id`` derived from the parent (shared session)."""
        return f"{self.run_id}:{stage}:{worker_id}"

    def run_child(
        self,
        spec: AgentSpec,
        input: str,
        *,
        stage: str,
        worker_id: str,
        llm: LLMClient | None = None,
        max_turns: int = 4,
    ) -> RunState:
        """Run ``spec`` as a child worker run on the shared event log, then charge.

        The child is a full Loom run (its own ``run_id``, its own RunStarted…
        RunFinished log) appended to the *same* store — so it shows up in
        ``store.list_runs`` and is replayable/watchable like any run. A
        parent-side ``ActionExecuted{action=spawn_worker}`` breadcrumb links it
        into the pipeline run's log. Cost is charged to ``stage`` (ADR-050 §6);
        a cloud model flips :attr:`used_cloud`, which drives the trust ceiling.
        """
        crid = self.child_run_id(stage, worker_id)
        self.emit(
            EventType.ACTION_EXECUTED,
            {
                "action": "spawn_worker",
                "args": {"stage": stage, "worker": worker_id, "child_run_id": crid},
            },
        )
        state = run_worker(
            spec,
            input,
            self.store,
            llm=llm,
            run_id=crid,
            worker_id=worker_id,
            max_turns=max_turns,
            unattended_confirm="deny",
            use_cache=self.use_cache,
        )
        used_cloud = spec.model_id != STUB_MODEL and not isinstance(llm, StubLLM)
        tokens = _estimate_tokens(input) + _estimate_tokens(state.result)
        # Local (stub/qwen-on-litellm) work is free in dollars; cloud accrues via
        # the harness's own accounting hook. Tokens are counted for every child —
        # they are the context actually processed, budgeted regardless of tier.
        # Guarded because the fan-out charges from parallel worker threads.
        with self._lock:
            if used_cloud:
                self.used_cloud = True
            self.budget.charge(role=stage, tokens=tokens)
        return state


# --------------------------------------------------------------------------- #
# Pipeline registry — name → PipelineSpec (twin of the agent registry)
# --------------------------------------------------------------------------- #


class PipelineRegistry:
    """A ``name → PipelineSpec`` table (twin of :mod:`loom.registry`)."""

    def __init__(self) -> None:
        self._specs: dict[str, PipelineSpec] = {}

    def register(self, spec: PipelineSpec) -> None:
        """Add or replace a pipeline spec (keyed by name)."""
        self._specs[spec.name] = spec

    def get(self, name: str, *, version: str | None = None) -> PipelineSpec:
        """Return the registered spec, optionally pinning ``version``.

        Raises ``KeyError`` for an unknown name and ``ValueError`` when a
        requested ``version`` does not match the registered spec.
        """
        try:
            spec = self._specs[name]
        except KeyError:
            raise KeyError(
                f"unknown pipeline {name!r}; known: {', '.join(self.names()) or '(none)'}"
            ) from None
        if version is not None and spec.version != version:
            raise ValueError(f"pipeline {name!r} is version {spec.version}, not {version}")
        return spec

    def names(self) -> list[str]:
        """Sorted list of registered pipeline names."""
        return sorted(self._specs)

    def all(self) -> list[PipelineSpec]:
        """All registered specs, sorted by name."""
        return [self._specs[n] for n in self.names()]


#: The default process-wide pipeline registry. Reference pipelines register into
#: it at import (see :mod:`loom.pipelines`).
registry = PipelineRegistry()


def new_run_id() -> str:
    """Fresh pipeline ``run_id`` (``pipe-<ULID>``)."""
    return f"pipe-{ULID()}"
