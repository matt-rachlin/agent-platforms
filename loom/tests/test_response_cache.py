"""Content-addressed LLM-response cache-serve layer.

Proves the serve layer on the REAL event-sourced code path: StubLLM (with its
`.calls` token-spend counter) + the real Postgres-backed EventStore for the
cross-run `request_hash` lookup (skips cleanly with no `loom` db, per conftest).

The two load-bearing invariants under test:

* **tool_calls survive the cache** — a cache hit reconstructs the FULL prior turn
  (content *and* tool calls), never silently dropping a tool-call turn.
* **tool results are NEVER cached** — cache-serve is LLMResponded-only; a
  reconstructed tool call still dispatches for real, so its observation reflects
  the tool's *current* world, not a stale cached output.
"""

from __future__ import annotations

from pathlib import Path

from ulid import ULID

from loom.events import EventType
from loom.store import EventStore, RunStatus, project
from loom.worker import (
    AgentSpec,
    ListSink,
    LLMResult,
    StubLLM,
    ToolCall,
    llm_result_from_payload,
    run_worker,
    serialize_tool_calls,
)

SHELL_SPEC = AgentSpec(name="c-shell", system_prompt="test", tools=("shell_exec",), model_id="stub")
NO_TOOL_SPEC = AgentSpec(name="c-plain", system_prompt="test", tools=(), model_id="stub")


def _uid() -> str:
    return str(ULID())


def _tool_script() -> list[LLMResult]:
    return [
        LLMResult(
            content="",
            tool_calls=(ToolCall(id="c1", name="shell_exec", arguments={"command": "echo hi"}),),
        ),
        LLMResult(content="all done"),
    ]


def _llm_responses(store: EventStore, run_id: str) -> list[dict[str, object]]:
    return [e.payload for e in store.replay(run_id) if e.type is EventType.LLM_RESPONDED]


# --- helper units (offline, no Postgres) ------------------------------------ #


def test_serialize_tool_calls_round_trips() -> None:
    calls = (ToolCall(id="c1", name="shell_exec", arguments={"command": "echo hi"}),)
    payload = {"model": "m", "text": "x", "tool_calls": serialize_tool_calls(calls)}
    assert llm_result_from_payload(payload) == LLMResult(content="x", tool_calls=calls)


def test_llm_result_from_payload_is_replay_safe() -> None:
    # An old LLMResponded event predating the enrichment has no tool_calls key.
    assert llm_result_from_payload({"model": "m", "text": "hi"}) == LLMResult(
        content="hi", tool_calls=()
    )


def test_llm_responded_payload_carries_tool_calls_when_off() -> None:
    # Enrichment is unconditional: the payload can reconstruct the turn even with
    # the cache off (this is the fix that makes caching *correct* later).
    sink = ListSink()
    run_worker(
        SHELL_SPEC,
        "go",
        sink,
        llm=StubLLM(_tool_script()),
        run_id="r-enrich",
        unattended_confirm="allow",
    )
    resp = next(e for e in sink.events if e.type is EventType.LLM_RESPONDED)
    assert resp.payload["tool_calls"] == [
        {"id": "c1", "name": "shell_exec", "arguments": {"command": "echo hi"}}
    ]


def test_listsink_degrades_to_no_cache() -> None:
    # A sink without find_cached_response must fall through to the model call.
    sink = ListSink()
    llm1 = StubLLM([LLMResult("hi")])
    run_worker(NO_TOOL_SPEC, "go", sink, llm=llm1, run_id="r-d1", use_cache=True)
    llm2 = StubLLM([LLMResult("hi")])
    run_worker(NO_TOOL_SPEC, "go", sink, llm=llm2, run_id="r-d2", use_cache=True)
    assert llm1.calls == 1
    assert llm2.calls == 1  # no cache capability → model called again
    assert not any(
        e.payload.get("cached") for e in sink.events if e.type is EventType.LLM_RESPONDED
    )


# --- cross-run cache-serve (needs Postgres; skips otherwise) ---------------- #


def test_cache_hit_serves_without_token_spend(store: EventStore) -> None:
    goal = f"say ready {_uid()}"  # unique → run 1 is the only prior source
    r1, r2 = f"run-{_uid()}", f"run-{_uid()}"

    llm1 = StubLLM([LLMResult("hello back")])
    s1 = run_worker(NO_TOOL_SPEC, goal, store, llm=llm1, run_id=r1, use_cache=True)
    assert llm1.calls == 1

    # A DIFFERENT scripted answer — if the model were consulted the result would
    # change; a correct cache hit ignores it entirely.
    llm2 = StubLLM([LLMResult("this must never surface")])
    s2 = run_worker(NO_TOOL_SPEC, goal, store, llm=llm2, run_id=r2, use_cache=True)

    assert llm2.calls == 0  # ZERO additional token spend
    resp2 = _llm_responses(store, r2)
    assert resp2
    assert all(p.get("cached") is True for p in resp2)
    assert resp2[0]["cache_source_run"] == r1
    assert s2.result == s1.result == "hello back"


def test_tool_calls_survive_the_cache(store: EventStore) -> None:
    # The subtle-bug guard: a first turn that returns a tool call, re-run from
    # cache, must reproduce the SAME tool triad — proving the reconstruction
    # carries tool_calls (not just {model, text}).
    goal = f"go {_uid()}"
    r1, r2 = f"run-{_uid()}", f"run-{_uid()}"

    run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=StubLLM(_tool_script()),
        run_id=r1,
        unattended_confirm="allow",
        use_cache=True,
    )

    # A trap stub that would emit NO tool call and finish immediately if it were
    # ever consulted. The run only reproduces the triad if both turns are served
    # from cache with tool_calls reconstructed.
    trap = StubLLM([LLMResult("model was called — cache miss!")])
    s2 = run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=trap,
        run_id=r2,
        unattended_confirm="allow",
        use_cache=True,
    )

    assert trap.calls == 0  # both turns served from cache, zero token spend
    assert [e.type for e in store.replay(r2)] == [
        EventType.RUN_STARTED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.ACTION_PROPOSED,
        EventType.TOOL_REQUESTED,
        EventType.TOOL_RESPONDED,
        EventType.ACTION_EXECUTED,
        EventType.OBSERVATION_RECEIVED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.MESSAGE_EMITTED,
        EventType.RUN_FINISHED,
    ]
    assert s2.last_observation == "hi"
    assert s2.result == "all done"

    resp = _llm_responses(store, r2)
    assert resp[0]["cached"] is True
    assert resp[0]["tool_calls"] == [
        {"id": "c1", "name": "shell_exec", "arguments": {"command": "echo hi"}}
    ]


def test_default_off_is_unchanged(store: EventStore) -> None:
    goal = f"go {_uid()}"
    r1, r2 = f"run-{_uid()}", f"run-{_uid()}"

    llm1 = StubLLM([LLMResult("hello back")])
    run_worker(NO_TOOL_SPEC, goal, store, llm=llm1, run_id=r1)  # use_cache defaults False
    llm2 = StubLLM([LLMResult("hello back")])
    run_worker(NO_TOOL_SPEC, goal, store, llm=llm2, run_id=r2)

    assert llm1.calls == 1
    assert llm2.calls == 1  # both spent tokens — no serving
    responses = _llm_responses(store, r1) + _llm_responses(store, r2)
    assert not any(p.get("cached") for p in responses)
    assert [e.type for e in store.replay(r2)] == [
        EventType.RUN_STARTED,
        EventType.LLM_REQUESTED,
        EventType.LLM_RESPONDED,
        EventType.MESSAGE_EMITTED,
        EventType.RUN_FINISHED,
    ]


def test_tool_results_are_not_cached(store: EventStore, tmp_path: Path) -> None:
    # Safety boundary: only the LLM turn is served from cache; the tool actually
    # re-executes, so its observation reflects the NEW world, never a stale cache.
    statefile = tmp_path / "state.txt"
    statefile.write_text("v1")
    goal = f"read {_uid()}"
    r1, r2 = f"run-{_uid()}", f"run-{_uid()}"

    def script() -> list[LLMResult]:
        return [
            LLMResult(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="shell_exec", arguments={"command": f"cat {statefile}"}),
                ),
            ),
            LLMResult(content="done"),
        ]

    s1 = run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=StubLLM(script()),
        run_id=r1,
        unattended_confirm="allow",
        use_cache=True,
    )
    assert s1.last_observation == "v1"

    # The tool's world changes between the two runs.
    statefile.write_text("v2")

    llm2 = StubLLM([LLMResult("final after divergent observation")])
    s2 = run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=llm2,
        run_id=r2,
        unattended_confirm="allow",
        use_cache=True,
    )

    # The turn-1 LLM response WAS served from cache (reconstructed tool call)...
    resp = _llm_responses(store, r2)
    assert resp[0].get("cached") is True
    # ...but the TOOL re-executed and observed the NEW content — never cached.
    tool_resp = next(e for e in store.replay(r2) if e.type is EventType.TOOL_RESPONDED)
    assert tool_resp.payload["result"] == "v2"
    assert s2.last_observation == "v2"
    # Turn 2's request hash now includes the "v2" observation → cache MISS, so
    # exactly one real model call happened (the divergent final turn).
    assert resp[1].get("cached") is not True
    assert llm2.calls == 1


def test_cache_served_run_replays_identically(store: EventStore) -> None:
    goal = f"go {_uid()}"
    r1, r2 = f"run-{_uid()}", f"run-{_uid()}"

    run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=StubLLM(_tool_script()),
        run_id=r1,
        unattended_confirm="allow",
        use_cache=True,
    )
    s2 = run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=StubLLM([LLMResult("trap")]),
        run_id=r2,
        unattended_confirm="allow",
        use_cache=True,
    )

    reprojected = project(store.replay(r2))
    assert reprojected == s2  # a fresh replay+project yields the identical RunState
    assert reprojected.status is RunStatus.FINISHED
