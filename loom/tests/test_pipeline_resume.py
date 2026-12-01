"""Pipeline checkpoint-resume (Mode-B design gap #10).

The log IS the checkpoint, realized through the content-addressed cache: a
resume re-runs the job under ``use_cache=True`` on a fresh run linked via
``resumed_from``, so stages identical to the original re-serve their LLM turns
with no token spend, and execution proceeds for real from the crash point.

The core proof uses a purpose-built flaky recipe: stage 1 completes, then the
recipe crashes on attempt 1 and succeeds on attempt 2. The resumed run must (a)
finish OK, (b) serve stage 1 from cache (zero stub-LLM calls for it), and (c)
carry the ``resumed_from`` link. Uses the real Postgres-backed EventStore
(cross-run cache lookup); skips cleanly with no ``loom`` db, per conftest.
"""

from __future__ import annotations

from typing import Any

import pytest
from ulid import ULID

from loom.events import EventType
from loom.pipeline import (
    PipelineContext,
    PipelineResult,
    PipelineSpec,
    register_recipe,
    registry,
)
from loom.pipeline_run import resume_pipeline, run_pipeline
from loom.store import EventStore
from loom.worker import STUB_MODEL, AgentSpec, LLMResult, StubLLM


def _stage_spec(name: str) -> AgentSpec:
    return AgentSpec(
        name=name,
        system_prompt=f"You are stage {name}. Do the work and stop.",
        tools=(),
        model_id=STUB_MODEL,
    )


class _Flaky:
    """A two-stage recipe that crashes between stages on its first attempt."""

    def __init__(self, nonce: str) -> None:
        self.nonce = nonce
        self.attempts = 0
        self.stage1_llm_calls = 0

    def __call__(self, job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
        self.attempts += 1

        class _CountingStub(StubLLM):
            def complete(
                inner, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
            ) -> LLMResult:
                self.stage1_llm_calls += 1
                return super(_CountingStub, inner).complete(model, messages, tools)

        s1 = ctx.run_child(
            _stage_spec("s1"),
            f"stage one for {self.nonce}",
            stage="s1",
            worker_id="w1",
            llm=_CountingStub([LLMResult(content=f"stage one done for {self.nonce}")]),
        )
        if self.attempts == 1:
            raise RuntimeError("simulated crash between stages")
        s2 = ctx.run_child(
            _stage_spec("s2"),
            f"stage two continues from: {s1.result}",
            stage="s2",
            worker_id="w1",
            llm=StubLLM([LLMResult(content=f"stage two done for {self.nonce}")]),
        )
        return PipelineResult(output={"result": s2.result})


def _register_flaky() -> tuple[PipelineSpec, _Flaky, str]:
    """Register a uniquely-named flaky pipeline (hermetic against re-runs)."""
    nonce = str(ULID())
    name = f"test-resume-flaky-{nonce.lower()}"
    recipe = _Flaky(nonce)
    register_recipe(name, recipe)
    spec = PipelineSpec(
        name=name,
        description="flaky two-stage recipe for resume tests",
        input_schema={"type": "object"},
        output_schema={
            "type": "object",
            "properties": {"result": {"type": "string"}},
            "required": ["result"],
        },
        recipe=name,
    )
    registry.register(spec)
    return spec, recipe, nonce


def _llm_events(store: EventStore, run_id: str, stage: str) -> list[dict[str, Any]]:
    child = f"{run_id}:{stage}:w1"
    return [ev.payload for ev in store.replay(child) if ev.type is EventType.LLM_RESPONDED]


def test_resume_completes_crashed_run_serving_stage1_from_cache(store: EventStore) -> None:
    spec, recipe, nonce = _register_flaky()

    first = run_pipeline(spec, {}, store, stub=True, use_cache=True)
    assert first.status.value == "errored"
    assert "simulated crash" in (first.error or "")
    calls_after_crash = recipe.stage1_llm_calls
    assert calls_after_crash >= 1

    resumed = resume_pipeline(first.run_id, store)
    assert resumed.status.value == "ok"
    assert resumed.output == {"result": f"stage two done for {nonce}"}
    # (a) stage 1 re-served from cache: its stub LLM was never consulted again…
    assert recipe.stage1_llm_calls == calls_after_crash
    # …and the resumed run's stage-1 turn is marked cached, sourced from run 1.
    s1 = _llm_events(store, resumed.run_id, "s1")
    assert s1
    assert s1[-1]["cached"] is True
    assert s1[-1]["cache_source_run"].startswith(first.run_id)
    # (b) the resume run is linked back to the crashed run.
    started = store.replay(resumed.run_id)[0]
    assert started.type is EventType.RUN_STARTED
    assert started.payload["resumed_from"] == first.run_id


def test_run_started_carries_job_provenance(store: EventStore) -> None:
    spec, _recipe, nonce = _register_flaky()
    job = {"note": nonce}
    result = run_pipeline(spec, job, store, stub=True)
    assert result.status.value == "errored"  # attempt 1 always crashes
    started = store.replay(result.run_id)[0]
    assert started.payload["pipeline"] == spec.name
    assert started.payload["version"] == spec.version
    assert started.payload["job_input"] == job
    assert started.payload["stub"] is True
    assert "resumed_from" not in started.payload


def test_resume_unknown_run_raises(store: EventStore) -> None:
    with pytest.raises(ValueError, match="unknown run"):
        resume_pipeline(f"no-such-run-{ULID()}", store)


def test_resume_pre_provenance_run_raises(store: EventStore) -> None:
    """A run whose RunStarted predates provenance recording refuses clearly."""
    from loom.events import SOURCE_ORCHESTRATOR, Event

    run_id = f"legacy-{ULID()}"
    store.append_event(
        Event.new(run_id, EventType.RUN_STARTED, SOURCE_ORCHESTRATOR, {"agent": "old", "goal": "g"})
    )
    with pytest.raises(ValueError, match="predates resume support"):
        resume_pipeline(run_id, store)
