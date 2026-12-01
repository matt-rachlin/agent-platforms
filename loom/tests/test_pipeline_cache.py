"""Pipeline-level wiring of the content-addressed LLM cache (Mode-B).

Proves ``use_cache`` threads ``run_pipeline`` -> ``PipelineContext`` ->
``run_child`` -> ``run_worker`` so a re-run of an identical stub pipeline job
serves its child LLM turns from the cache. Uses the real Postgres-backed
``EventStore`` (cross-run lookup); skips cleanly with no ``loom`` db.

Also pins the safety invariant that ``run_pipeline`` defaults ``use_cache`` off
(byte-for-byte prior behavior) — the property the eval path relies on so a
reliability measurement is never collapsed by caching.
"""

from __future__ import annotations

from ulid import ULID

from loom.events import EventType
from loom.pipeline_run import run_pipeline
from loom.store import EventStore


def _cached_llm_events(store: EventStore, run_id: str) -> list[dict[str, object]]:
    """The ``LLM_RESPONDED`` payloads of a run that were served from cache."""
    out: list[dict[str, object]] = []
    for ev in _all_events(store, run_id):
        if ev.type == EventType.LLM_RESPONDED and ev.payload.get("cached") is True:
            out.append(ev.payload)
    return out


def _all_events(store: EventStore, run_id: str):
    """Every event across the pipeline run tree (parent + child run_ids).

    Children derive their run_id from the parent's, so a prefix match gathers the
    whole tree; the pipeline replay helper is per-run, so walk list_runs.
    """
    events = []
    for summary in store.list_runs(limit=200):
        if summary.run_id == run_id or summary.run_id.startswith(run_id):
            events.extend(store.replay(summary.run_id))
    return events


def _spec():
    import loom.pipelines  # noqa: F401 - registers the reference pipelines
    from loom.pipeline import registry as pipeline_registry

    return pipeline_registry.get("code-review")


def _unique_job() -> dict[str, object]:
    """A code-review job whose diff carries a per-call nonce IN THE FILE NAME.

    The cross-run cache is global in the shared ``loom`` db, so a fixed diff
    would collide with prior runs' SQL-injection fixtures and give the *first*
    run a spurious hit. The nonce must reach EVERY stage's request: a comment
    line in the diff body only uniquifies the reviewer stage — the synthesize
    stage's request is built from the findings, which carry the *file path* but
    not comment lines. Nonce-ing the file name flows through the finding into
    the synth request too, so run 1 is a guaranteed miss on all stages and
    run 2 with the same nonce a guaranteed hit.
    """
    fname = f"db_{ULID()}.py"
    return {
        "diff": (
            f"--- a/{fname}\n+++ b/{fname}\n@@ -1,2 +1,3 @@\n def get_user(user_id):\n"
            f'+    q = f"SELECT * FROM users WHERE id = {{user_id}}"\n'
            f"+    return db.execute(q)\n"
        ),
        "dimensions": ["security"],
    }


def test_pipeline_use_cache_serves_second_run(store: EventStore) -> None:
    spec = _spec()
    job = _unique_job()
    first = run_pipeline(spec, job, store, stub=True, use_cache=True)
    assert first.status.value == "ok"
    # First run populates the cache; nothing served yet (unique nonce -> no prior).
    assert _cached_llm_events(store, first.run_id) == []

    second = run_pipeline(spec, job, store, stub=True, use_cache=True)
    assert second.status.value == "ok"
    # The identical job re-serves its child LLM turn(s) from the cache.
    assert _cached_llm_events(store, second.run_id), "expected cache-served LLM turns on re-run"
    # And the deployable output is unchanged by caching.
    assert second.output == first.output


def test_pipeline_default_off_never_caches(store: EventStore) -> None:
    spec = _spec()
    job = _unique_job()
    run_pipeline(spec, job, store, stub=True)  # default use_cache=False
    second = run_pipeline(spec, job, store, stub=True)  # default off again
    assert _cached_llm_events(store, second.run_id) == []
