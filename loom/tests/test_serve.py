"""The served job mode — ``loom pipeline serve`` (ADR-065 §2, Mode-B gap #9).

Starts a real :class:`~loom.serve.PipelineServer` on an ephemeral port against the
real Postgres-backed ``EventStore`` (the conftest ``store`` fixture, which skips
cleanly when no local ``loom`` db is reachable), and drives it over HTTP with
httpx — the same wire path a deployed container's clients use. Every assertion is
against the real code path: a POSTed job is a genuine ``run_pipeline`` call whose
events land in the shared log.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import jsonschema
import pytest
from ulid import ULID

import loom.pipelines  # noqa: F401 - registers the reference pipelines
from loom.pipeline import (
    PipelineContext,
    PipelineResult,
    PipelineSpec,
    register_recipe,
    registry,
)
from loom.serve import JobState, PipelineServer
from loom.store import EventStore

# A small diff with a planted SQL-injection defect — the stub security reviewer
# deterministically catches it (see tests/test_code_review_pipeline.py).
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


@pytest.fixture
def server(store: EventStore) -> Iterator[PipelineServer]:
    """A serving PipelineServer on an ephemeral port, torn down after the test."""
    srv = PipelineServer(host="127.0.0.1", port=0, stub=True, store=store, bus=None)
    srv.start_background()
    try:
        yield srv
    finally:
        srv.shutdown()


def _base_url(srv: PipelineServer) -> str:
    host, port = srv.address
    return f"http://{host}:{port}"


def _poll_until_terminal(
    client: httpx.Client, base: str, job_id: str, timeout: float = 30.0
) -> dict[str, Any]:
    """Poll ``GET /jobs/<id>`` until the job reaches done/failed (or time out)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"{base}/jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        if body["state"] in {JobState.DONE.value, JobState.FAILED.value}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


# --------------------------------------------------------------------------- #
# healthz + happy path
# --------------------------------------------------------------------------- #


def test_healthz_lists_registered_pipelines(server: PipelineServer) -> None:
    base = _base_url(server)
    with httpx.Client() as client:
        resp = client.get(f"{base}/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert "code-review" in body["pipelines"]
    assert isinstance(body["bus"], bool)


def test_post_code_review_job_runs_and_lands_in_the_log(
    server: PipelineServer, store: EventStore
) -> None:
    base = _base_url(server)
    with httpx.Client() as client:
        resp = client.post(
            f"{base}/jobs",
            json={"pipeline": "code-review", "input": {"diff": SQL_DIFF}, "stub": True},
        )
        assert resp.status_code == 202, resp.text
        submit = resp.json()
        assert submit["status"] == "accepted"
        job_id = submit["job_id"]
        assert job_id.startswith("job-")

        final = _poll_until_terminal(client, base, job_id)

    assert final["state"] == JobState.DONE.value, final
    result = final["result"]
    assert result["status"] == "ok"
    run_id = final["run_id"]
    assert run_id
    assert run_id == result["run_id"]

    # Output validates against the pinned code-review schema.
    from loom.pipelines.code_review import OUTPUT_SCHEMA

    jsonschema.validate(result["output"], OUTPUT_SCHEMA)
    assert result["output"]["verdict"] in {"approve", "request-changes", "comment"}

    # And the job is a real Loom run: its events are in the shared store.
    events = store.replay(run_id)
    assert events, "expected the served job's run to have events in the store"
    assert events[0].type.value == "RunStarted"


# --------------------------------------------------------------------------- #
# error surfaces
# --------------------------------------------------------------------------- #


def test_unknown_pipeline_is_400(server: PipelineServer) -> None:
    base = _base_url(server)
    with httpx.Client() as client:
        resp = client.post(f"{base}/jobs", json={"pipeline": "no-such-pipeline", "input": {}})
    assert resp.status_code == 400
    assert "no-such-pipeline" in resp.json()["error"]


def test_malformed_json_body_is_400(server: PipelineServer) -> None:
    base = _base_url(server)
    with httpx.Client() as client:
        resp = client.post(
            f"{base}/jobs",
            content=b"{not valid json",
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 400
    assert "error" in resp.json()


def test_input_must_be_an_object_is_400(server: PipelineServer) -> None:
    base = _base_url(server)
    with httpx.Client() as client:
        resp = client.post(f"{base}/jobs", json={"pipeline": "code-review", "input": [1, 2, 3]})
    assert resp.status_code == 400
    assert "object" in resp.json()["error"]


def test_unknown_job_id_is_404(server: PipelineServer) -> None:
    base = _base_url(server)
    with httpx.Client() as client:
        resp = client.get(f"{base}/jobs/job-does-not-exist")
    assert resp.status_code == 404
    assert "error" in resp.json()


# --------------------------------------------------------------------------- #
# bounded queue + concurrency cap — a purpose-built gated sleeper recipe
# --------------------------------------------------------------------------- #


class _GatedSleeper:
    """A recipe that blocks on a release event, recording peak concurrency.

    Each invocation increments a live counter (tracking the high-water mark), waits
    on a shared :class:`threading.Event`, then returns. Lets a test pin N jobs
    "in flight" simultaneously so the bounded-queue / concurrency-cap behavior is
    exercised deterministically.
    """

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self.live = 0
        self.peak = 0

    def __call__(self, job_input: dict[str, Any], ctx: PipelineContext) -> PipelineResult:
        with self._lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
        self.entered.set()
        # Block until the test releases us (bounded so a bug can't hang the suite).
        self.release.wait(timeout=30.0)
        with self._lock:
            self.live -= 1
        return PipelineResult(output={"ok": True})


def _register_sleeper() -> tuple[PipelineSpec, _GatedSleeper]:
    recipe = _GatedSleeper()
    name = f"test-serve-sleeper-{str(ULID()).lower()}"
    register_recipe(name, recipe)
    spec = PipelineSpec(
        name=name,
        description="gated sleeper for serve queue/concurrency tests",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        recipe=name,
    )
    registry.register(spec)
    return spec, recipe


def test_queue_full_returns_429(store: EventStore) -> None:
    spec, recipe = _register_sleeper()
    srv = PipelineServer(
        host="127.0.0.1", port=0, max_concurrent=1, max_queue=2, store=store, bus=None
    )
    srv.start_background()
    base = _base_url(srv)
    try:
        with httpx.Client() as client:
            # Fill capacity: max_queue=2 → two jobs accepted (1 running, 1 queued).
            accepted = []
            for _ in range(2):
                resp = client.post(f"{base}/jobs", json={"pipeline": spec.name, "input": {}})
                assert resp.status_code == 202, resp.text
                accepted.append(resp.json()["job_id"])
            # The first job is actually running (occupies the single worker).
            assert recipe.entered.wait(timeout=10.0)
            # A third submission exceeds queued+running == max_queue → shed loudly.
            resp = client.post(f"{base}/jobs", json={"pipeline": spec.name, "input": {}})
            assert resp.status_code == 429, resp.text
            assert resp.json()["error"] == "queue full"
        # Release the blocked jobs so shutdown drains cleanly.
        recipe.release.set()
    finally:
        recipe.release.set()
        srv.shutdown()


def test_concurrency_cap_is_respected(store: EventStore) -> None:
    spec, recipe = _register_sleeper()
    srv = PipelineServer(
        host="127.0.0.1", port=0, max_concurrent=2, max_queue=8, store=store, bus=None
    )
    srv.start_background()
    base = _base_url(srv)
    try:
        with httpx.Client() as client:
            for _ in range(6):
                resp = client.post(f"{base}/jobs", json={"pipeline": spec.name, "input": {}})
                assert resp.status_code == 202, resp.text
            # Give the pool a moment to pick jobs up, then release.
            assert recipe.entered.wait(timeout=10.0)
            time.sleep(0.5)
            recipe.release.set()
            # Let the queue drain.
            time.sleep(1.0)
        # Never more than max_concurrent jobs were simultaneously inside the recipe.
        assert recipe.peak <= 2, f"peak concurrency {recipe.peak} exceeded cap 2"
        assert recipe.peak >= 1
    finally:
        recipe.release.set()
        srv.shutdown()
