"""Pipeline job harness — the headless stdin→stdout IO surface (ADR-065 §2).

:func:`run_pipeline` is Mode-B's entry point: it turns a structured job input +
a :class:`~loom.pipeline.PipelineSpec` into a validated :class:`PipelineResult`,
emitting a top-level Loom run the whole time. A pipeline run **is** an ordinary
Loom run — its ``RunStarted``…``RunFinished`` log and every child worker run land
in the same Postgres+Valkey backbone, so the headless job is observable in the
dashboard and steerable via the control plane exactly like an interactive run
(the ADR-065 unification).

Flow (and the exit-code taxonomy the CLI maps onto):

1. Validate ``job_input`` against ``spec.input_schema`` → :class:`BadInput`
   (exit **2**) on mismatch, *before* any run is started.
2. Emit ``RunStarted`` on a fresh pipeline ``run_id`` (source = orchestrator).
3. Execute the recipe under a per-pipeline :class:`~loom.pipeline.CloudBudget`
   + wall-clock cap. :class:`~loom.pipeline.BudgetExceeded` → ``RunErrored`` +
   status ``budget_exceeded`` (exit **3**), partial result returned.
4. Validate the recipe's ``output`` against ``spec.output_schema`` →
   :class:`BadOutput` → ``RunErrored`` + status ``errored`` (exit **1**).
5. Persist the artifact manifest; emit ``RunFinished``; return the result with
   its ``cost``, ``run_id``, and ``trust``.

Trust (ADR-050 §2a): when any **cloud** model participated the result is capped
at ``validity_passed`` — a research pipeline is cloud-orchestrated, so a
*verified* result would require the **delocalize** path (re-derive on a trusted
local model) or the **distillation** path (train a local model to reproduce the
workflow) before it could claim ``verified``. Pure-local/stub runs carry
``local``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import jsonschema
from jsonschema import ValidationError

from loom.artifacts import ArtifactStore
from loom.events import SOURCE_ORCHESTRATOR, Event, EventType
from loom.pipeline import (
    TRUST_VALIDITY_PASSED,
    BudgetExceeded,
    CloudBudget,
    PipelineContext,
    PipelineResult,
    PipelineSpec,
    PipelineStatus,
    new_run_id,
    resolve_recipe,
)

if TYPE_CHECKING:
    from pathlib import Path

    from loom.bus import Bus
    from loom.commands import FactStore
    from loom.worker import RunSink

#: Trust label for a pipeline run that used no cloud model at all.
TRUST_LOCAL = "local"

#: status → process exit code (ADR-065 §2 taxonomy).
_EXIT_CODES: dict[PipelineStatus, int] = {
    PipelineStatus.OK: 0,
    PipelineStatus.BAD_INPUT: 2,
    PipelineStatus.FAILED: 1,
    PipelineStatus.ERRORED: 1,
    PipelineStatus.BUDGET_EXCEEDED: 3,
}


class BadInput(Exception):
    """Job input did not validate against the pipeline's ``input_schema``."""


class BadOutput(Exception):
    """Recipe output did not validate against the pipeline's ``output_schema``."""


def exit_code_for(status: PipelineStatus) -> int:
    """Map a :class:`PipelineStatus` to its process exit code (ADR-065 §2)."""
    return _EXIT_CODES.get(status, 1)


def validate_input(spec: PipelineSpec, job_input: dict[str, Any]) -> None:
    """Validate ``job_input`` against ``spec.input_schema`` or raise :class:`BadInput`."""
    try:
        jsonschema.validate(job_input, spec.input_schema)
    except ValidationError as exc:
        raise BadInput(exc.message) from exc


def validate_output(spec: PipelineSpec, output: dict[str, Any]) -> None:
    """Validate ``output`` against ``spec.output_schema`` or raise :class:`BadOutput`."""
    try:
        jsonschema.validate(output, spec.output_schema)
    except ValidationError as exc:
        raise BadOutput(exc.message) from exc


def run_pipeline(
    spec: PipelineSpec,
    job_input: dict[str, Any],
    store: RunSink,
    bus: Bus | None = None,
    *,
    budget: CloudBudget | None = None,
    artifact_root: Path | str | None = None,
    stub: bool = False,
    use_cache: bool = False,
    resumed_from: str | None = None,
) -> PipelineResult:
    """Run ``spec`` on ``job_input``, emitting a top-level Loom run.

    Validates IO against the pinned JSON schemas, executes the (hand-scripted)
    recipe under a per-pipeline budget, persists artifacts, and returns a
    :class:`PipelineResult` carrying ``status``, ``cost``, ``run_id``, and
    ``trust``. Fails loudly and distinctly on bad input (:class:`BadInput`,
    raised before any run starts), budget-exceeded (status ``budget_exceeded``),
    bad output, and recipe error (both status ``errored`` with a ``RunErrored``
    fact) — never a silent hang.

    ``use_cache`` (default off) opts the child worker runs into the
    content-addressed LLM-response cache (``worker.run_worker``) — an identical
    LLM request re-serves the prior response with no token spend. It is a
    deployment/production optimization; **eval never enables it** (a cache would
    collapse the per-seed pass^k reliability measurement to a trivial 1.0), which
    holds automatically because ``run_eval`` does not pass it.
    """
    # 1. Input validation — before any run is started (nothing to observe yet).
    validate_input(spec, job_input)

    run_id = new_run_id()
    budget = budget if budget is not None else CloudBudget.from_resources(spec.resources)
    artifacts = ArtifactStore(run_id, root=artifact_root)

    # 2. Top-level RunStarted — this pipeline run is a Loom run. The payload
    # records full job provenance (pipeline/version/job_input/stub) so a crashed
    # job is resumable from its log alone (resume_pipeline, gap #10).
    goal = f"{spec.name}@{spec.version}: {spec.description}".strip()
    started_payload: dict[str, Any] = {
        "agent": spec.name,
        "goal": goal,
        "pipeline": spec.name,
        "version": spec.version,
        "job_input": job_input,
        "stub": stub,
    }
    if resumed_from is not None:
        started_payload["resumed_from"] = resumed_from
    started = _emit(store, run_id, EventType.RUN_STARTED, started_payload)

    ctx = PipelineContext(
        store=store,
        bus=bus,
        artifacts=artifacts,
        run_id=run_id,
        models=dict(spec.models),
        budget=budget,
        stub=stub,
        use_cache=use_cache,
    )
    ctx._last_event_id = started.id
    recipe = resolve_recipe(spec.recipe)

    # 3. Execute the recipe under the budget + time cap.
    try:
        result = recipe(job_input, ctx)
        budget.check_time()
    except BudgetExceeded as exc:
        return _fail(store, ctx, spec, budget, PipelineStatus.BUDGET_EXCEEDED, str(exc))
    except Exception as exc:  # recipe blew up — loud, logged, distinct status
        return _fail(store, ctx, spec, budget, PipelineStatus.ERRORED, f"recipe error: {exc}")

    # 4. Output validation.
    try:
        validate_output(spec, result.output)
    except BadOutput as exc:
        return _fail(store, ctx, spec, budget, PipelineStatus.ERRORED, f"bad output: {exc}")

    # 5. Persist artifacts + finish.
    artifacts.write_manifest()
    trust = TRUST_VALIDITY_PASSED if ctx.used_cloud else TRUST_LOCAL
    result.status = PipelineStatus.OK
    result.run_id = run_id
    result.cost = budget.to_cost()
    result.trust = trust
    if not result.artifacts:
        result.artifacts = artifacts.refs()
    _emit(
        store,
        run_id,
        EventType.RUN_FINISHED,
        {"result": f"pipeline {spec.name} ok ({len(result.artifacts)} artifacts, trust={trust})"},
        caused_by=ctx._last_event_id,
    )
    return result


def resume_pipeline(
    run_id: str,
    store: FactStore,
    bus: Bus | None = None,
    *,
    artifact_root: Path | str | None = None,
    use_cache: bool = True,
) -> PipelineResult:
    """Resume a crashed/interrupted pipeline job from its event log (gap #10).

    The log IS the checkpoint (context-package §3), realized through the
    content-addressed cache rather than a checkpoint table: resuming re-runs the
    pipeline under ``use_cache=True`` on a FRESH run linked back via
    ``resumed_from``, so every stage whose LLM requests are byte-identical to the
    original run re-serves from the cache with **no token spend**, and execution
    proceeds for real from the point the original run stopped. Tools re-execute
    (the cache safety boundary) — a resume is a cheap *re-derivation*, not a
    state restore, so it stays correct even when the world changed under the
    crashed run. The same property makes resuming an already-``finished`` run a
    near-free idempotent re-derivation rather than an error.

    Requires the original ``RunStarted`` to carry job provenance
    (``pipeline``/``job_input``/``stub`` — recorded by :func:`run_pipeline`);
    raises :class:`ValueError` for an unknown run or one that predates
    provenance recording. The pipeline must be registered (import
    ``loom.pipelines`` first, as the CLI does).
    """
    events = store.replay(run_id)
    if not events:
        raise ValueError(f"unknown run {run_id!r}: no events in the log")
    started = next((e for e in events if e.type is EventType.RUN_STARTED), None)
    if started is None:
        raise ValueError(f"run {run_id!r} has no RunStarted event")
    payload = started.payload
    name = payload.get("pipeline")
    job_input = payload.get("job_input")
    if not isinstance(name, str) or not isinstance(job_input, dict):
        raise ValueError(
            f"run {run_id!r} predates resume support: RunStarted carries no "
            "pipeline/job_input provenance (re-run the job once on the current "
            "harness to make it resumable)"
        )
    version = payload.get("version")
    from loom.pipeline import registry

    spec = registry.get(name, version=version if isinstance(version, str) else None)
    return run_pipeline(
        spec,
        job_input,
        store,
        bus,
        artifact_root=artifact_root,
        stub=bool(payload.get("stub")),
        use_cache=use_cache,
        resumed_from=run_id,
    )


def _emit(
    store: RunSink,
    run_id: str,
    etype: EventType,
    payload: dict[str, Any],
    *,
    caused_by: str | None = None,
) -> Event:
    """Append an orchestrator-sourced event to the pipeline run."""
    return store.append_event(
        Event.new(run_id, etype, SOURCE_ORCHESTRATOR, payload, caused_by=caused_by)
    )


def _fail(
    store: RunSink,
    ctx: PipelineContext,
    spec: PipelineSpec,
    budget: CloudBudget,
    status: PipelineStatus,
    error: str,
) -> PipelineResult:
    """Emit ``RunErrored`` on the pipeline run and return a partial result."""
    _emit(
        store,
        ctx.run_id,
        EventType.RUN_ERRORED,
        {"error": error},
        caused_by=ctx._last_event_id,
    )
    ctx.artifacts.write_manifest()
    trust = TRUST_VALIDITY_PASSED if ctx.used_cloud else TRUST_LOCAL
    return PipelineResult(
        output={},
        artifacts=ctx.artifacts.refs(),
        status=status,
        cost=budget.to_cost(),
        run_id=ctx.run_id,
        trust=trust,
        error=error,
    )
