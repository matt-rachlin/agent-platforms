"""Pipeline job harness — IO validation, exit-code taxonomy, budget, trust."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from loom.bus import Bus
from loom.events import EventType
from loom.pipeline import (
    BudgetExceeded,
    CloudBudget,
    PipelineContext,
    PipelineResult,
    PipelineSpec,
    PipelineStatus,
    Resources,
    register_recipe,
)
from loom.pipeline_run import (
    BadInput,
    exit_code_for,
    run_pipeline,
)
from loom.worker import ListSink

_OBJ_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"x": {"type": "integer"}},
    "required": ["x"],
    "additionalProperties": False,
}
_OUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"y": {"type": "integer"}},
    "required": ["y"],
    "additionalProperties": False,
}


def _spec(recipe: str) -> PipelineSpec:
    return PipelineSpec(
        name=f"toy-{recipe}",
        input_schema=_OBJ_SCHEMA,
        output_schema=_OUT_SCHEMA,
        recipe=recipe,
        resources=Resources(max_tokens=1_000),
    )


def _register_good() -> str:
    def recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
        ctx.emit(EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "working"})
        ctx.budget.charge(role="work", tokens=5)
        return PipelineResult(output={"y": job_input["x"] * 2})

    register_recipe("good", recipe)
    return "good"


def _register_bad_output() -> str:
    def recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
        return PipelineResult(output={"wrong": "field"})

    register_recipe("bad-output", recipe)
    return "bad-output"


def _register_raises() -> str:
    def recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
        raise RuntimeError("boom")

    register_recipe("raises", recipe)
    return "raises"


def _register_over_budget() -> str:
    def recipe(job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
        ctx.budget.charge(role="work", tokens=10_000)  # blows a small cap
        return PipelineResult(output={"y": 1})  # pragma: no cover - never reached

    register_recipe("over-budget", recipe)
    return "over-budget"


def test_exit_code_taxonomy() -> None:
    assert exit_code_for(PipelineStatus.OK) == 0
    assert exit_code_for(PipelineStatus.BAD_INPUT) == 2
    assert exit_code_for(PipelineStatus.FAILED) == 1
    assert exit_code_for(PipelineStatus.ERRORED) == 1
    assert exit_code_for(PipelineStatus.BUDGET_EXCEEDED) == 3


def test_good_run_validates_and_finishes(tmp_path: Path) -> None:
    spec = _spec(_register_good())
    store = ListSink()
    result = run_pipeline(spec, {"x": 21}, store, Bus(), stub=True, artifact_root=tmp_path)
    assert result.status is PipelineStatus.OK
    assert result.output == {"y": 42}
    assert result.run_id.startswith("pipe-")
    assert result.cost.tokens == 5
    # a local-only run carries the local trust label
    assert result.trust == "local"
    # the pipeline run emitted RunStarted … RunFinished on its own log
    types = [e.type for e in store.replay(result.run_id)]
    assert types[0] is EventType.RUN_STARTED
    assert types[-1] is EventType.RUN_FINISHED


def test_bad_input_raises_before_any_run(tmp_path: Path) -> None:
    spec = _spec(_register_good())
    store = ListSink()
    with pytest.raises(BadInput):
        run_pipeline(spec, {"x": "not-an-int"}, store, Bus(), stub=True, artifact_root=tmp_path)
    # nothing was appended — the run never started
    assert store.events == []


def test_missing_required_input_is_bad_input(tmp_path: Path) -> None:
    spec = _spec(_register_good())
    with pytest.raises(BadInput):
        run_pipeline(spec, {}, ListSink(), Bus(), stub=True, artifact_root=tmp_path)


def test_bad_output_errors(tmp_path: Path) -> None:
    spec = _spec(_register_bad_output())
    store = ListSink()
    result = run_pipeline(spec, {"x": 1}, store, Bus(), stub=True, artifact_root=tmp_path)
    assert result.status is PipelineStatus.ERRORED
    assert "bad output" in result.error
    assert store.replay(result.run_id)[-1].type is EventType.RUN_ERRORED


def test_recipe_error_errors(tmp_path: Path) -> None:
    spec = _spec(_register_raises())
    store = ListSink()
    result = run_pipeline(spec, {"x": 1}, store, Bus(), stub=True, artifact_root=tmp_path)
    assert result.status is PipelineStatus.ERRORED
    assert "boom" in result.error
    assert store.replay(result.run_id)[-1].type is EventType.RUN_ERRORED


def test_budget_exceeded_is_distinct_status(tmp_path: Path) -> None:
    spec = PipelineSpec(
        name="tiny-budget",
        input_schema=_OBJ_SCHEMA,
        output_schema=_OUT_SCHEMA,
        recipe=_register_over_budget(),
        resources=Resources(max_tokens=1),
    )
    store = ListSink()
    result = run_pipeline(spec, {"x": 1}, store, Bus(), stub=True, artifact_root=tmp_path)
    assert result.status is PipelineStatus.BUDGET_EXCEEDED
    assert exit_code_for(result.status) == 3
    assert store.replay(result.run_id)[-1].type is EventType.RUN_ERRORED


def test_explicit_budget_override(tmp_path: Path) -> None:
    spec = _spec(_register_good())
    store = ListSink()
    result = run_pipeline(
        spec,
        {"x": 2},
        store,
        Bus(),
        stub=True,
        artifact_root=tmp_path,
        budget=CloudBudget(max_tokens=2),
    )
    # good recipe charges 5 tokens > 2 → budget-exceeded via the override
    assert result.status is PipelineStatus.BUDGET_EXCEEDED


def test_budget_exceeded_via_context_charge_typed() -> None:
    budget = CloudBudget(max_tokens=1)
    with pytest.raises(BudgetExceeded):
        budget.charge(role="x", tokens=2)
