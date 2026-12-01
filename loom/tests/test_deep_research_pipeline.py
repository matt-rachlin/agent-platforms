"""The ``deep-research`` reference pipeline + its ADR-065 unification tests.

The stub path runs the whole draft → iterative-deepen-loop → finalize workflow
offline (no network, no tokens) over the real event-sourced code path — every
stage is a genuine :func:`loom.worker.run_worker` child run. The loop is REAL
control flow: the gap check decides continuation, so the stub converges in
exactly two rounds for a researchable question and in one round when there is
nothing to deepen — both are asserted here.
"""

from __future__ import annotations

from pathlib import Path

import jsonschema
import pytest

import loom.pipelines  # noqa: F401 - registers deep-research
from loom.bus import Bus
from loom.pipeline import registry
from loom.pipeline_run import BadInput, run_pipeline
from loom.pipelines.deep_research import GAP_PHRASE_A, GAP_PHRASE_B, OUTPUT_SCHEMA
from loom.store import RunStatus, project
from loom.worker import ListSink

QUESTION = "How does the Raft consensus algorithm elect a leader?"


def _run_stub(store: ListSink, tmp_path: Path, job_input: dict[str, object]):
    spec = registry.get("deep-research")
    return run_pipeline(spec, job_input, store, Bus(), stub=True, artifact_root=tmp_path)


def test_stub_end_to_end_validates_against_output_schema(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION})
    assert result.status.value == "ok"
    jsonschema.validate(result.output, OUTPUT_SCHEMA)


def test_loop_converges_in_two_rounds_and_addresses_gaps(tmp_path: Path) -> None:
    """A researchable question: round 1 finds two gaps + deepens, round 2 sees them
    addressed and returns NONE — exactly two rounds, gaps incorporated verbatim."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION})
    out = result.output
    assert out["rounds_used"] == 2
    assert len(out["rounds"]) == 2
    # round 1 found two gaps and deepened
    round1 = out["rounds"][0]
    assert round1["round"] == 1
    assert len(round1["gaps"]) == 2
    assert round1["addressed"] is True
    # round 2 converged (no gaps, no deepen)
    round2 = out["rounds"][1]
    assert round2["round"] == 2
    assert round2["gaps"] == []
    assert round2["addressed"] is False
    # every round-1 gap string survives verbatim into the final answer
    for gap in round1["gaps"]:
        assert gap in out["answer"]
    assert GAP_PHRASE_A in out["answer"]
    assert GAP_PHRASE_B in out["answer"]


def test_loop_early_exit_when_no_gaps(tmp_path: Path) -> None:
    """The new control shape is REAL: a question with no researchable terms yields
    no gaps at round 1, so the loop stops at round 1 (rounds_used == 1)."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": "Is it ok?"})
    out = result.output
    assert out["rounds_used"] == 1
    assert len(out["rounds"]) == 1
    assert out["rounds"][0]["gaps"] == []
    assert out["rounds"][0]["addressed"] is False
    jsonschema.validate(out, OUTPUT_SCHEMA)


def test_max_rounds_cap_honored(tmp_path: Path) -> None:
    """With max_rounds=1 the loop deepens once and stops at the cap without a
    terminal NONE round — rounds_used never exceeds max_rounds."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "max_rounds": 1})
    out = result.output
    assert out["rounds_used"] == 1
    assert len(out["rounds"]) == 1
    assert out["rounds"][0]["addressed"] is True  # deepened, hit the cap
    assert GAP_PHRASE_A in out["answer"]


def test_stub_writes_answer_and_log_artifacts(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION})
    names = {a.name for a in result.artifacts}
    assert {"research-answer.md", "research-log.md"} <= names
    log = next(a for a in result.artifacts if a.name == "research-log.md")
    body = Path(log.path).read_text()
    assert "Round 1" in body
    assert "Round 2" in body


def test_stub_trust_is_local(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION})
    assert result.trust == "local"


def test_bad_input_rejected(tmp_path: Path) -> None:
    store = ListSink()
    spec = registry.get("deep-research")
    # missing question
    with pytest.raises(BadInput):
        run_pipeline(spec, {"max_rounds": 2}, store, Bus(), stub=True, artifact_root=tmp_path)
    # max_rounds over the schema cap
    with pytest.raises(BadInput):
        run_pipeline(
            spec,
            {"question": QUESTION, "max_rounds": 9},
            store,
            Bus(),
            stub=True,
            artifact_root=tmp_path,
        )


def test_unification_parent_and_children_in_event_log(tmp_path: Path) -> None:
    """The headless job emits the same event log an interactive run does: draft,
    the per-round gap/deepen children, and finalize are one watchable tree."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION})
    parent = result.run_id

    listed = {s.run_id for s in store.list_runs(limit=50)}
    assert parent in listed
    assert project(store.replay(parent)).status is RunStatus.FINISHED

    # draft(1) + gap-01 + deepen-01 + gap-02 + finalize = 5 children (2-round run)
    child_ids = [rid for rid in listed if rid.startswith(parent + ":")]
    assert len(child_ids) == 5
    stages = {rid.split(":")[1] for rid in child_ids}
    assert stages == {"draft", "gap", "deepen", "finalize"}
    for cid in child_ids:
        events = store.replay(cid)
        assert events, f"child {cid} has no events"
        assert project(events).status is RunStatus.FINISHED

    spawns = [
        e
        for e in store.replay(parent)
        if e.type.value == "ActionExecuted" and e.payload.get("action") == "spawn_worker"
    ]
    assert len(spawns) == 5


def _litellm_up() -> bool:
    import httpx

    from loom.worker import LITELLM_BASE_URL

    try:
        httpx.get(f"{LITELLM_BASE_URL}/health/liveliness", timeout=2.0)
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _litellm_up(), reason="litellm proxy not reachable")
def test_live_end_to_end(tmp_path: Path) -> None:
    """A real (non-stub) run through the litellm proxy — skips when it is down."""
    store = ListSink()
    spec = registry.get("deep-research")
    result = run_pipeline(
        spec,
        {"question": QUESTION, "max_rounds": 2},
        store,
        stub=False,
        artifact_root=tmp_path,
    )
    assert result.status.value == "ok"
    jsonschema.validate(result.output, OUTPUT_SCHEMA)
    assert 1 <= result.output["rounds_used"] <= 2
    assert result.trust == "validity_passed"
