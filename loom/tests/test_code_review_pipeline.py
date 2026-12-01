"""The ``code-review`` reference pipeline + its ADR-065 unification tests.

The stub path runs the whole scope → fan-out → synthesize workflow offline (no
network, no tokens) over the real event-sourced code path — every stage is a
genuine :func:`loom.worker.run_worker` child run. The stub reviewers are content
detectors, so a diff with a planted defect is deterministically caught, and the
``dimensions`` override skips the scope stage entirely.
"""

from __future__ import annotations

from pathlib import Path

import jsonschema
import pytest

import loom.pipelines  # noqa: F401 - registers code-review
from loom.bus import Bus
from loom.pipeline import registry
from loom.pipeline_run import BadInput, run_pipeline
from loom.pipelines.code_review import OUTPUT_SCHEMA
from loom.store import RunStatus, project
from loom.worker import ListSink

# A diff with an unparameterized-SQL defect (the security dimension must catch it).
SQL_DIFF = """\
diff --git a/app/users.py b/app/users.py
--- a/app/users.py
+++ b/app/users.py
@@ -10,6 +10,8 @@ def get_user(conn, user_id):
     cursor = conn.cursor()
+    query = "SELECT * FROM users WHERE id = " + user_id
+    cursor.execute(query)
     return cursor.fetchone()
"""

# A clean diff with no detectable planted defect.
CLEAN_DIFF = """\
diff --git a/app/util.py b/app/util.py
--- a/app/util.py
+++ b/app/util.py
@@ -1,2 +1,4 @@ def greet(name):
+    message = f"hello {name}"
+    return message
"""


def _run_stub(store: ListSink, tmp_path: Path, job_input: dict[str, object]):
    spec = registry.get("code-review")
    return run_pipeline(spec, job_input, store, Bus(), stub=True, artifact_root=tmp_path)


def test_stub_end_to_end_validates_against_output_schema(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": SQL_DIFF})
    assert result.status.value == "ok"
    # output validates against the pinned OUTPUT_SCHEMA
    jsonschema.validate(result.output, OUTPUT_SCHEMA)
    assert result.output["verdict"] in {"approve", "request-changes", "comment"}
    assert result.output["summary"].strip()


def test_stub_catches_planted_sql_injection(tmp_path: Path) -> None:
    """The stub reviewers deterministically surface the planted defect."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": SQL_DIFF})
    findings = result.output["findings"]
    assert findings, "expected at least one finding for a diff with a planted defect"
    # the security dimension caught the unparameterized SQL construct
    sec = [f for f in findings if f["dimension"] == "security"]
    assert sec, "security reviewer did not surface the SQL-injection defect"
    blob = " ".join(f["summary"] for f in findings)
    assert "SELECT * FROM users WHERE id = " in blob
    # a critical/high defect drives a request-changes verdict
    assert result.output["verdict"] == "request-changes"


def test_stub_writes_review_report_artifact(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": SQL_DIFF})
    names = {a.name for a in result.artifacts}
    assert "review-report.md" in names
    report = next(a for a in result.artifacts if a.name == "review-report.md")
    body = Path(report.path).read_text()
    assert body.startswith("# Code review report")
    assert "SELECT * FROM users WHERE id = " in body


def test_stub_clean_diff_approves(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": CLEAN_DIFF})
    # no detectable defect → no findings → approve
    assert result.output["findings"] == []
    assert result.output["verdict"] == "approve"


def test_stub_trust_is_local(tmp_path: Path) -> None:
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": SQL_DIFF})
    assert result.trust == "local"


def test_bad_input_rejected(tmp_path: Path) -> None:
    store = ListSink()
    spec = registry.get("code-review")
    with pytest.raises(BadInput):
        run_pipeline(
            spec, {"context": "no diff here"}, store, Bus(), stub=True, artifact_root=tmp_path
        )


def test_dimensions_override_skips_scope(tmp_path: Path) -> None:
    """An explicit ``dimensions`` list is used verbatim — no scope child runs."""
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": SQL_DIFF, "dimensions": ["security"]})
    parent = result.run_id
    listed = {s.run_id for s in store.list_runs(limit=50)}
    child_ids = [rid for rid in listed if rid.startswith(parent + ":")]
    stages = {rid.split(":")[1] for rid in child_ids}
    # only the one requested reviewer + synthesize — no scope stage at all
    assert "scope" not in stages
    assert stages == {"review", "synthesize"}
    # exactly one reviewer ran (the single overridden dimension)
    review_children = [rid for rid in child_ids if rid.split(":")[1] == "review"]
    assert len(review_children) == 1
    # and it still caught the defect through the security lens
    assert result.output["findings"]
    assert result.output["findings"][0]["dimension"] == "security"


def test_unification_parent_and_children_in_event_log(tmp_path: Path) -> None:
    """The headless job emits the same event log an interactive run does.

    The parent pipeline run and every child worker run appear in
    ``store.list_runs`` and replay to a terminal state — the scope → review →
    synthesize fan-out triad is watchable as one tree.
    """
    store = ListSink()
    result = _run_stub(store, tmp_path, {"diff": SQL_DIFF})
    parent = result.run_id

    listed = {s.run_id for s in store.list_runs(limit=50)}
    assert parent in listed
    assert project(store.replay(parent)).status is RunStatus.FINISHED

    # scope (1) + review (4 default dimensions) + synthesize (1) = 6 children
    child_ids = [rid for rid in listed if rid.startswith(parent + ":")]
    assert len(child_ids) == 6
    stages = {rid.split(":")[1] for rid in child_ids}
    assert stages == {"scope", "review", "synthesize"}
    for cid in child_ids:
        events = store.replay(cid)
        assert events, f"child {cid} has no events"
        assert project(events).status is RunStatus.FINISHED

    # the parent log carries a spawn_worker breadcrumb per child
    spawns = [
        e
        for e in store.replay(parent)
        if e.type.value == "ActionExecuted" and e.payload.get("action") == "spawn_worker"
    ]
    assert len(spawns) == 6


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
    spec = registry.get("code-review")
    result = run_pipeline(
        spec,
        {"diff": SQL_DIFF, "dimensions": ["security", "correctness"]},
        store,
        Bus(),
        stub=False,
        artifact_root=tmp_path,
    )
    assert result.status.value == "ok"
    jsonschema.validate(result.output, OUTPUT_SCHEMA)
    assert result.trust == "validity_passed"
