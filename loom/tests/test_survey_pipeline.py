"""The ``survey`` reference pipeline + its ADR-065 unification tests.

The stub path runs the whole fan-out → matrix → recommend workflow offline (no
network, no tokens) over the real event-sourced code path — every stage is a
genuine :func:`loom.worker.run_worker` child run. The stub briefs/cells are
content-derived and the stub ranking follows one stated rule (the first input
item wins), so the structured-comparison output is deterministic and assertable.
"""

from __future__ import annotations

from pathlib import Path

import jsonschema
import pytest

import loom.pipelines  # noqa: F401 - registers survey
from loom.bus import Bus
from loom.pipeline import registry
from loom.pipeline_run import BadInput, run_pipeline
from loom.pipelines.survey import DEFAULT_CRITERIA, OUTPUT_SCHEMA
from loom.store import RunStatus, project
from loom.worker import ListSink

ITEMS = ["Qdrant", "Weaviate", "Milvus"]
QUESTION = "Which vector database should we adopt for filtered ANN search?"


def _run_stub(store: ListSink, tmp_path: Path, job_input: dict[str, object]):
    spec = registry.get("survey")
    return run_pipeline(spec, job_input, store, Bus(), stub=True, artifact_root=tmp_path)


def test_stub_end_to_end_validates_against_output_schema(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "items": ITEMS})
    assert result.status.value == "ok"
    jsonschema.validate(result.output, OUTPUT_SCHEMA)


def test_ranking_is_permutation_and_first_item_wins(tmp_path: Path) -> None:
    """The stub rule: the first input item ranks first; ranking is a permutation."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "items": ITEMS})
    ranking = result.output["recommendation"]["ranking"]
    # exact permutation of the input items — no dropped/invented/duplicated member
    assert sorted(ranking) == sorted(ITEMS)
    assert len(ranking) == len(ITEMS)
    # stated stub rule: the incumbent (first input item) wins
    assert ranking[0] == ITEMS[0]
    # the remaining items follow alphabetically (the rest of the stub rule)
    assert ranking[1:] == sorted(ITEMS[1:])
    assert result.output["recommendation"]["rationale"].strip()


def test_matrix_covers_every_item_and_criterion(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "items": ITEMS})
    matrix = result.output["matrix"]
    assert [row["item"] for row in matrix] == ITEMS  # every item, in input order
    for row in matrix:
        criteria = [cell["criterion"] for cell in row["cells"]]
        assert criteria == list(DEFAULT_CRITERIA)
        for cell in row["cells"]:
            assert cell["summary"].strip()


def test_custom_criteria_flow_through(tmp_path: Path) -> None:
    store = ListSink()
    criteria = ["performance", "ecosystem"]
    result = _run_stub(
        store, tmp_path, {"question": QUESTION, "items": ITEMS, "criteria": criteria}
    )
    for row in result.output["matrix"]:
        assert [cell["criterion"] for cell in row["cells"]] == criteria


def test_stub_writes_survey_and_brief_artifacts(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "items": ITEMS})
    names = {a.name for a in result.artifacts}
    assert "survey.md" in names
    # one brief artifact per item
    brief_names = {n for n in names if n.startswith("brief-")}
    assert len(brief_names) == len(ITEMS)
    survey = next(a for a in result.artifacts if a.name == "survey.md")
    body = Path(survey.path).read_text()
    assert body.startswith("# Survey:")
    for item in ITEMS:
        assert item in body
    # briefs field mirrors the artifacts
    assert [b["item"] for b in result.output["briefs"]] == ITEMS


def test_stub_trust_is_local(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "items": ITEMS})
    assert result.trust == "local"


def test_bad_input_rejected(tmp_path: Path) -> None:
    store = ListSink()
    spec = registry.get("survey")
    # missing items
    with pytest.raises(BadInput):
        run_pipeline(spec, {"question": QUESTION}, store, Bus(), stub=True, artifact_root=tmp_path)
    # too few items (< 2)
    with pytest.raises(BadInput):
        run_pipeline(
            spec,
            {"question": QUESTION, "items": ["only-one"]},
            store,
            Bus(),
            stub=True,
            artifact_root=tmp_path,
        )
    # missing question
    with pytest.raises(BadInput):
        run_pipeline(spec, {"items": ITEMS}, store, Bus(), stub=True, artifact_root=tmp_path)


def test_unification_parent_and_children_in_event_log(tmp_path: Path) -> None:
    """The headless job emits the same event log an interactive run does: the
    per-item fan-out plus the matrix + recommend stages are one watchable tree."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"question": QUESTION, "items": ITEMS})
    parent = result.run_id

    listed = {s.run_id for s in store.list_runs(limit=50)}
    assert parent in listed
    assert project(store.replay(parent)).status is RunStatus.FINISHED

    # brief (3 items) + matrix (1) + recommend (1) = 5 children
    child_ids = [rid for rid in listed if rid.startswith(parent + ":")]
    assert len(child_ids) == len(ITEMS) + 2
    stages = {rid.split(":")[1] for rid in child_ids}
    assert stages == {"brief", "matrix", "recommend"}
    for cid in child_ids:
        events = store.replay(cid)
        assert events, f"child {cid} has no events"
        assert project(events).status is RunStatus.FINISHED

    spawns = [
        e
        for e in store.replay(parent)
        if e.type.value == "ActionExecuted" and e.payload.get("action") == "spawn_worker"
    ]
    assert len(spawns) == len(ITEMS) + 2


def test_two_item_survey(tmp_path: Path) -> None:
    store = ListSink()
    items = ["FastAPI", "Django"]
    result = _run_stub(store, tmp_path, {"question": "Which framework?", "items": items})
    jsonschema.validate(result.output, OUTPUT_SCHEMA)
    assert sorted(result.output["recommendation"]["ranking"]) == sorted(items)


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
    spec = registry.get("survey")
    result = run_pipeline(
        spec,
        {"question": QUESTION, "items": ITEMS},
        store,
        stub=False,
        artifact_root=tmp_path,
    )
    assert result.status.value == "ok"
    jsonschema.validate(result.output, OUTPUT_SCHEMA)
    # the permutation invariant holds even on the live path (non-permutation
    # replies fall back to the deterministic stub ranking)
    assert sorted(result.output["recommendation"]["ranking"]) == sorted(ITEMS)
    assert result.trust == "validity_passed"
