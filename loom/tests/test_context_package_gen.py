"""The ``context-package-gen`` reference pipeline + the ADR-065 unification test.

The stub path runs the whole decompose → fan-out → synthesize workflow offline
(no network, no tokens) over the real event-sourced code path — every stage is a
genuine :func:`loom.worker.run_worker` child run. The unification test proves the
headless job emits the same event log an interactive run does: the parent
pipeline run and every child worker run land in ``store.list_runs`` and replay to
finished states, so the dashboard could watch the batch job live.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import loom.pipelines  # noqa: F401 - registers context-package-gen
from loom.bus import Bus
from loom.pipeline import registry
from loom.pipeline_run import run_pipeline
from loom.store import RunStatus, project
from loom.worker import ListSink

QUESTION = "How do vector databases handle filtered search?"


def _run_stub(store: ListSink, tmp_path: Path, n: int = 3):
    spec = registry.get("context-package-gen")
    return run_pipeline(
        spec,
        {"question": QUESTION, "n_subdomains": n},
        store,
        Bus(),
        stub=True,
        artifact_root=tmp_path,
    )


def test_stub_end_to_end_produces_valid_output(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, n=3)
    assert result.status.value == "ok"
    out = result.output
    assert len(out["subdomains"]) == 3
    assert QUESTION in out["package_markdown"]
    assert len(out["sources"]) == 3
    # every subdomain appears in the synthesized package
    for sub in out["subdomains"]:
        assert sub in out["package_markdown"]


def test_stub_writes_package_and_per_subdomain_artifacts(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, n=3)
    names = {a.name for a in result.artifacts}
    assert "context-package.md" in names
    # one artifact per subdomain plus the package
    assert len(result.artifacts) == 4
    # the package artifact is a real .md file on disk
    pkg = next(a for a in result.artifacts if a.name == "context-package.md")
    body = Path(pkg.path).read_text()
    assert body.startswith("# Context package:")


def test_n_subdomains_controls_fanout(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, n=5)
    assert len(result.output["subdomains"]) == 5
    assert len(result.artifacts) == 6  # package + 5 subdomain briefs


def test_stub_trust_is_local(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, n=2)
    # no cloud model participated → local (not validity_passed)
    assert result.trust == "local"


def test_bad_input_rejected(tmp_path: Path) -> None:
    from loom.pipeline_run import BadInput

    store = ListSink()
    spec = registry.get("context-package-gen")
    with pytest.raises(BadInput):
        run_pipeline(spec, {"n_subdomains": 3}, store, Bus(), stub=True, artifact_root=tmp_path)


def test_unification_parent_and_children_in_event_log(tmp_path: Path) -> None:
    """The headless job emits the same event log an interactive run does.

    A stub pipeline run's parent run and every child worker run appear in
    ``store.list_runs`` and replay to a terminal state — exactly what the
    dashboard reads. This is the ADR-065 unification, proven offline.
    """
    store = ListSink()
    result = _run_stub(store, tmp_path, n=3)
    parent = result.run_id

    listed = {s.run_id for s in store.list_runs(limit=50)}
    # parent pipeline run is present …
    assert parent in listed
    # … and it finished
    assert project(store.replay(parent)).status is RunStatus.FINISHED

    # every child worker run (decompose + 3 gather + synthesize) is its own run,
    # linked to the parent by the shared run_id prefix, and each replays to
    # finished — i.e. the whole fan-out is watchable as one tree.
    child_ids = [rid for rid in listed if rid.startswith(parent + ":")]
    assert len(child_ids) == 5
    stages = {rid.split(":")[1] for rid in child_ids}
    assert stages == {"decompose", "gather", "synthesize"}
    for cid in child_ids:
        events = store.replay(cid)
        assert events, f"child {cid} has no events"
        assert project(events).status is RunStatus.FINISHED

    # the parent log carries a spawn_worker breadcrumb per child (the link the
    # dashboard renders as the run tree)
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
    spec = registry.get("context-package-gen")
    result = run_pipeline(
        spec,
        {"question": QUESTION, "n_subdomains": 2},
        store,
        Bus(),
        stub=False,
        artifact_root=tmp_path,
    )
    assert result.status.value == "ok"
    assert result.output["package_markdown"].strip()
    # a cloud/proxy model participated → trust caps at validity_passed
    assert result.trust == "validity_passed"
