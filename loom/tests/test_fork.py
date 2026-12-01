"""Fork & replay (Slice 6): prefix copy, RunForked marker, coherent projection,
and the R4 property — a replay of the shared prefix is served from the
content-addressed cache with ZERO token re-spend.

Offline tests run against a per-run in-memory store; the cache-serve and CLI
tests use the real Postgres-backed EventStore (skip cleanly with no `loom` db,
per conftest).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest
import typer
from typer.testing import CliRunner
from ulid import ULID

from loom.events import Event, EventType
from loom.fork import ForkPoint, fork_run, lineage, register, replay_run
from loom.store import EventStore, RunStatus, project
from loom.worker import AgentSpec, LLMResult, StubLLM, ToolCall, resume_run, run_worker

SHELL_SPEC = AgentSpec(name="f-shell", system_prompt="test", tools=("shell_exec",), model_id="stub")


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


@dataclass
class _MemStore:
    """Per-run gap-free in-memory store — EventStore's seq semantics, offline.

    (The worker's ``ListSink`` assigns seq globally across runs; fork needs the
    real per-run contract, so this tiny twin mirrors the store.)
    """

    logs: dict[str, list[Event]] = field(default_factory=dict)

    def append_event(self, event: Event) -> Event:
        log = self.logs.setdefault(event.run_id, [])
        stored = event.with_seq(len(log))
        log.append(stored)
        return stored

    def replay(self, run_id: str) -> list[Event]:
        return list(self.logs.get(run_id, []))


def _run_parent(store: _MemStore | EventStore, run_id: str, goal: str) -> list[Event]:
    run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=StubLLM(_tool_script()),
        run_id=run_id,
        unattended_confirm="allow",
    )
    return store.replay(run_id)


def _obs_seq(events: list[Event]) -> int:
    return next(e.seq for e in events if e.type is EventType.OBSERVATION_RECEIVED)


# --------------------------------------------------------------------------- #
# fork_run — offline
# --------------------------------------------------------------------------- #


def test_fork_copies_prefix_and_emits_runforked() -> None:
    store = _MemStore()
    parent = _run_parent(store, "parent-1", "go")
    at = _obs_seq(parent)

    fork_id = fork_run(store, "parent-1", at)
    forked = store.replay(fork_id)

    # prefix copied in order + the marker appended after it, seq gap-free
    assert [e.type for e in forked] == [e.type for e in parent[: at + 1]] + [EventType.RUN_FORKED]
    assert [e.seq for e in forked] == list(range(at + 2))
    assert [e.payload for e in forked[: at + 1]] == [e.payload for e in parent[: at + 1]]

    marker = forked[-1]
    assert marker.payload == {"parent_run_id": "parent-1", "forked_at_seq": at}
    assert marker.caused_by == forked[at].id  # linked to the fork point


def test_fork_mints_fresh_ids_and_remaps_caused_by() -> None:
    store = _MemStore()
    parent = _run_parent(store, "parent-2", "go")
    at = _obs_seq(parent)

    fork_id = fork_run(store, "parent-2", at)
    forked = store.replay(fork_id)

    parent_ids = {e.id for e in parent}
    copied = forked[: at + 1]
    assert parent_ids.isdisjoint({e.id for e in copied})  # events.id is globally unique

    # caused_by is remapped onto the NEW ids, preserving the causal shape
    old_to_new = {p.id: c.id for p, c in zip(parent, copied, strict=False)}
    for old, new in zip(parent[: at + 1], copied, strict=True):
        expected = old_to_new.get(old.caused_by, old.caused_by) if old.caused_by else None
        assert new.caused_by == expected
    # request hashes are preserved verbatim (the R4 enabler)
    assert [e.request_hash for e in copied] == [e.request_hash for e in parent[: at + 1]]
    # original timestamps preserved on copies
    assert [e.timestamp for e in copied] == [e.timestamp for e in parent[: at + 1]]


def test_fork_validates_inputs() -> None:
    store = _MemStore()
    parent = _run_parent(store, "parent-3", "go")
    last = parent[-1].seq

    with pytest.raises(ValueError, match="unknown run"):
        fork_run(store, "no-such-run", 0)
    with pytest.raises(ValueError, match="out of range"):
        fork_run(store, "parent-3", -1)
    with pytest.raises(ValueError, match="out of range"):
        fork_run(store, "parent-3", last + 1)
    with pytest.raises(ValueError, match="already has events"):
        fork_run(store, "parent-3", 0, new_run_id="parent-3")


def test_projection_of_forked_run_is_coherent() -> None:
    store = _MemStore()
    parent = _run_parent(store, "parent-4", "go")
    at = _obs_seq(parent)

    # mid-run fork: still running, prefix state intact, provenance recorded
    mid = project(store.replay(fork_run(store, "parent-4", at)))
    prefix = project(parent[: at + 1])
    assert mid.status is RunStatus.RUNNING
    assert mid.agent == "f-shell"
    assert mid.goal == "go"
    assert mid.messages == prefix.messages
    assert mid.last_observation == prefix.last_observation == "hi"
    assert not mid.awaiting_confirmation
    assert mid.parent_run_id == "parent-4"
    assert mid.forked_at_seq == at
    assert mid.last_seq == at + 1  # the RunForked marker

    # full-log fork: terminal state carries over
    full = project(store.replay(fork_run(store, "parent-4", parent[-1].seq)))
    assert full.status is RunStatus.FINISHED
    assert full.result == project(parent).result == "all done"


def test_fork_of_fork_lineage() -> None:
    store = _MemStore()
    parent = _run_parent(store, "parent-5", "go")
    at = _obs_seq(parent)

    f1 = fork_run(store, "parent-5", at)
    f1_last = store.replay(f1)[-1].seq
    f2 = fork_run(store, f1, f1_last)

    # the run's OWN fork point is the last marker (the copied ancestor marker loses)
    state = project(store.replay(f2))
    assert state.parent_run_id == f1
    assert lineage(store, f2) == [
        ForkPoint(parent_run_id=f1, forked_at_seq=f1_last),
        ForkPoint(parent_run_id="parent-5", forked_at_seq=at),
    ]
    assert lineage(store, "parent-5") == []


def test_replay_run_summary() -> None:
    store = _MemStore()
    parent = _run_parent(store, "parent-6", "go")
    at = _obs_seq(parent)
    fork_id = fork_run(store, "parent-6", at)

    summary = replay_run(store, fork_id)
    assert summary.run_id == fork_id
    assert [e.seq for e in summary.events] == list(range(at + 2))
    assert summary.fork == ForkPoint(parent_run_id="parent-6", forked_at_seq=at)
    assert summary.counts[EventType.RUN_FORKED.value] == 1
    assert summary.llm_turns == 1  # one LLM turn inside the copied prefix
    assert summary.cached_turns == 0  # parent ran live; copies inherit its payloads
    assert summary.state.status is RunStatus.RUNNING

    empty = replay_run(store, "no-such-run")
    assert empty.events == []
    assert empty.state.status is RunStatus.IDLE
    assert empty.fork is None


# --------------------------------------------------------------------------- #
# Postgres-backed: R4 zero re-spend, resumability, CLI (skip with no loom db)
# --------------------------------------------------------------------------- #


def test_fork_persists_with_unique_ids(store: EventStore, run_id: str) -> None:
    # Against the real schema (id UNIQUE): copies must be re-identified or the
    # INSERTs would violate the constraint.
    parent = _run_parent(store, run_id, f"go {_uid()}")
    at = _obs_seq(parent)
    fork_id = fork_run(store, run_id, at)
    forked = store.replay(fork_id)
    assert [e.seq for e in forked] == list(range(at + 2))
    assert forked[-1].type is EventType.RUN_FORKED


def test_forked_prefix_replay_is_cache_served_zero_respend(store: EventStore, run_id: str) -> None:
    # R4: the shared prefix is content-addressed, so re-deriving the forked
    # timeline serves every prefix LLM turn from the cache — a trap stub proves
    # the model is never consulted (zero token re-spend).
    goal = f"go {_uid()}"  # unique goal → this pair of runs is the only source
    parent = _run_parent(store, run_id, goal)
    at = _obs_seq(parent)
    fork_id = fork_run(store, run_id, at)

    # the copies stay content-addressed (request_hash preserved verbatim)
    copied = store.replay(fork_id)[: at + 1]
    assert [e.request_hash for e in copied] == [e.request_hash for e in parent[: at + 1]]

    trap = StubLLM([LLMResult("cache miss — the model was consulted!")])
    replay_id = f"test-{_uid()}"
    state = run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=trap,
        run_id=replay_id,
        unattended_confirm="allow",
        use_cache=True,
    )

    assert trap.calls == 0  # ZERO token re-spend across the whole shared timeline
    assert state.status is RunStatus.FINISHED
    assert state.result == "all done"
    responses = [e for e in store.replay(replay_id) if e.type is EventType.LLM_RESPONDED]
    assert responses
    assert all(e.payload.get("cached") is True for e in responses)
    # either the parent original or the forked copy is a valid cache source
    assert all(e.payload.get("cache_source_run") in {run_id, fork_id} for e in responses)
    # tools are never cache-served: the prefix's tool re-executed for real
    tool_resp = next(e for e in store.replay(replay_id) if e.type is EventType.TOOL_RESPONDED)
    assert tool_resp.payload["result"] == "hi"


def test_forked_run_is_resumable(store: EventStore, run_id: str) -> None:
    # A fork is a first-class run: the log is its checkpoint, so resume_run can
    # pick it up at the fork point and drive it to a (divergent) terminal state.
    parent = _run_parent(store, run_id, f"go {_uid()}")
    fork_id = fork_run(store, run_id, _obs_seq(parent))

    llm = StubLLM([LLMResult("divergent ending")])
    state = resume_run(fork_id, store, spec=SHELL_SPEC, llm=llm)

    assert llm.calls == 1
    assert state.status is RunStatus.FINISHED
    assert state.result == "divergent ending"
    final = store.project(fork_id)
    assert final.result == "divergent ending"
    assert final.parent_run_id == run_id  # provenance survives the continuation
    assert store.project(run_id).result == "all done"  # the parent is untouched


def test_cli_fork_and_replay(store: EventStore, run_id: str) -> None:
    _run_parent(store, run_id, f"cli {_uid()}")
    app = typer.Typer()
    register(app)
    runner = CliRunner()

    forked = runner.invoke(app, ["fork", run_id, "--at", "0"])
    assert forked.exit_code == 0, forked.output
    fork_id = forked.output.splitlines()[0].split("→")[-1].strip()

    shown = runner.invoke(app, ["replay", fork_id])
    assert shown.exit_code == 0, shown.output
    assert "RunForked" in shown.output
    assert f"forked from  = {run_id} @ seq 0" in shown.output

    machine = runner.invoke(app, ["replay", fork_id, "--json"])
    assert machine.exit_code == 0
    events = [json.loads(line) for line in machine.output.splitlines() if line.strip()]
    assert [e["seq"] for e in events] == [0, 1]
    assert events[-1]["type"] == "RunForked"
    assert events[-1]["payload"] == {"parent_run_id": run_id, "forked_at_seq": 0}

    assert runner.invoke(app, ["replay", f"no-such-{_uid()}"]).exit_code == 1
    assert runner.invoke(app, ["fork", run_id, "--at", "9999"]).exit_code == 2
