"""Run-to-run diff: alignment classes (same/changed/only_in_*), the divergence
point, token/model deltas, and the `loom diff` CLI.

Runs against the real local `loom` Postgres via the shared `store` fixture
(skips cleanly when unreachable). Every test builds its runs under tracked
unique run_ids and deletes those rows on teardown.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import pytest
import typer
from typer.testing import CliRunner
from ulid import ULID

from loom.diff import DiffEntry, RunDiff, diff_runs, register, render_diff
from loom.events import Event, EventType, worker_source
from loom.fork import fork_run
from loom.store import EventStore

MakeRunId = Callable[[], str]


@pytest.fixture
def make_run_id(store: EventStore) -> Iterator[MakeRunId]:
    """Unique tracked run_ids; rows created under them are deleted on teardown."""
    ids: list[str] = []

    def make() -> str:
        rid = f"test-diff-{ULID()}"
        ids.append(rid)
        return rid

    yield make
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM events WHERE run_id = ANY(%s)", (ids,))


def _append(
    store: EventStore,
    run_id: str,
    type: EventType,
    payload: dict[str, Any],
    *,
    source: str = worker_source("w1"),
    request_hash: str | None = None,
) -> Event:
    return store.append_event(Event.new(run_id, type, source, payload, request_hash=request_hash))


def _build_run(store: EventStore, run_id: str, *, model: str, answer: str) -> list[Event]:
    """A small canonical run: start → LLM turn → tool turn → message → finish."""
    _append(
        store,
        run_id,
        EventType.RUN_STARTED,
        {"agent": "differ", "goal": "compare"},
        source="orchestrator",
    )
    req = _append(
        store,
        run_id,
        EventType.LLM_REQUESTED,
        {"model": model, "messages": [{"role": "user", "content": "x" * 80}]},
    )
    _append(
        store,
        run_id,
        EventType.LLM_RESPONDED,
        {"model": model, "text": answer},
        request_hash=req.request_hash,
    )
    tool = _append(
        store, run_id, EventType.TOOL_REQUESTED, {"tool": "shell_exec", "args": {"command": "ls"}}
    )
    _append(
        store,
        run_id,
        EventType.TOOL_RESPONDED,
        {"tool": "shell_exec", "result": "ok"},
        request_hash=tool.request_hash,
    )
    _append(store, run_id, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": answer})
    _append(store, run_id, EventType.RUN_FINISHED, {"result": answer}, source="orchestrator")
    return store.replay(run_id)


def _kinds(diff: RunDiff) -> list[str]:
    return [e.kind for e in diff.entries]


# --------------------------------------------------------------------------- #
# diff_runs — alignment classes
# --------------------------------------------------------------------------- #


def test_identical_runs_diff_all_same(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    events_a = _build_run(store, a, model="stub-x", answer="done")
    _build_run(store, b, model="stub-x", answer="done")

    diff = diff_runs(store, a, b)
    assert diff.identical is True
    assert diff.divergence is None
    assert _kinds(diff) == ["same"] * len(events_a)
    assert diff.counts == {
        "same": len(events_a),
        "changed": 0,
        "only_in_a": 0,
        "only_in_b": 0,
    }
    assert diff.len_a == diff.len_b == len(events_a)
    assert diff.token_delta == 0
    assert diff.tokens_a == diff.tokens_b > 0
    assert diff.models_a == diff.models_b == ("stub-x",)
    assert diff.model_deltas == ()
    # entries align position-by-position on seq
    assert [(e.a_seq, e.b_seq) for e in diff.entries] == [(i, i) for i in range(len(events_a))]


def test_fork_diffs_same_prefix_then_only_in_b(store: EventStore, make_run_id: MakeRunId) -> None:
    parent, fork_id = make_run_id(), make_run_id()
    parent_events = _build_run(store, parent, model="stub-x", answer="done")
    last = parent_events[-1].seq

    fork_run(store, parent, last, new_run_id=fork_id)
    # the fork continues past where the parent stopped
    _append(store, fork_id, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "extra"})

    diff = diff_runs(store, parent, fork_id)
    n = len(parent_events)
    # identical copied prefix → same; RunForked marker + continuation → only_in_b
    assert _kinds(diff) == ["same"] * n + ["only_in_b", "only_in_b"]
    assert [e.type for e in diff.entries[n:]] == ["RunForked", "MessageEmitted"]
    assert diff.divergence is not None
    assert diff.divergence.index == n
    assert diff.divergence.kind == "only_in_b"
    assert diff.divergence.a_seq is None
    assert diff.divergence.b_seq == n  # first seq past the copied prefix
    assert diff.counts["same"] == n
    assert diff.counts["only_in_b"] == 2
    assert diff.identical is False


def test_changed_model_turn_shows_model_delta(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    long_answer = "y" * 400
    _build_run(store, a, model="stub-a", answer="done")
    _build_run(store, b, model="stub-b", answer=long_answer)

    diff = diff_runs(store, a, b)
    # start same; LLM request+response changed (model), tool turn same,
    # message + finish changed (different answer text)
    assert _kinds(diff) == ["same", "changed", "changed", "same", "same", "changed", "changed"]
    assert diff.divergence is not None
    assert diff.divergence.index == 1
    assert (diff.divergence.a_seq, diff.divergence.b_seq) == (1, 1)

    # exactly the LLM turn carries the model delta (set-model steering surface)
    assert [(d.type, d.model_a, d.model_b) for d in diff.model_deltas] == [
        ("LLMRequested", "stub-a", "stub-b"),
        ("LLMResponded", "stub-a", "stub-b"),
    ]
    assert diff.models_a == ("stub-a",)
    assert diff.models_b == ("stub-b",)
    changed_llm_req = diff.entries[1]
    assert "model: stub-a → stub-b" in changed_llm_req.detail

    # B's answer is 10x longer → positive estimated token delta
    assert diff.token_delta > 0
    assert diff.tokens_b > diff.tokens_a
    assert diff.llm_divergences == 2
    assert diff.message_divergences == 1
    assert diff.tool_divergences == 0


def test_same_tool_request_different_result_is_changed(
    store: EventStore, make_run_id: MakeRunId
) -> None:
    a, b = make_run_id(), make_run_id()
    for rid, result in ((a, "exit 0"), (b, "exit 1: boom")):
        _append(
            store, rid, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator"
        )
        req = _append(
            store,
            rid,
            EventType.TOOL_REQUESTED,
            {"tool": "shell_exec", "args": {"command": "make"}},
        )
        _append(
            store,
            rid,
            EventType.TOOL_RESPONDED,
            {"tool": "shell_exec", "result": result},
            request_hash=req.request_hash,
        )
        _append(store, rid, EventType.RUN_FINISHED, {"result": "ok"}, source="orchestrator")

    diff = diff_runs(store, a, b)
    # identical request (same request_hash) → same; response aligned as the same
    # logical step (it carries that request_hash) but with a different result
    assert _kinds(diff) == ["same", "same", "changed", "same"]
    changed = diff.entries[2]
    assert changed.type == "ToolResponded"
    assert "result differs" in changed.detail
    assert diff.tool_divergences == 1
    assert diff.divergence is not None
    assert diff.divergence.index == 2


def test_cache_served_response_counts_as_same(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    for rid, extra in ((a, {}), (b, {"cached": True, "cache_source_run": a})):
        req = _append(
            store,
            rid,
            EventType.LLM_REQUESTED,
            {"model": "stub-x", "messages": [{"role": "user", "content": "hi"}]},
        )
        _append(
            store,
            rid,
            EventType.LLM_RESPONDED,
            {"model": "stub-x", "text": "hello", **extra},
            request_hash=req.request_hash,
        )

    diff = diff_runs(store, a, b)
    # cached/cache_source_run are volatile cache-serve markers, not content
    assert diff.identical is True
    assert _kinds(diff) == ["same", "same"]


def test_run_a_longer_tail_is_only_in_a(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    for rid in (a, b):
        _append(
            store, rid, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator"
        )
    _append(store, a, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": "more"})
    _append(store, a, EventType.RUN_FINISHED, {"result": "ok"}, source="orchestrator")

    diff = diff_runs(store, a, b)
    assert _kinds(diff) == ["same", "only_in_a", "only_in_a"]
    assert diff.divergence is not None
    assert diff.divergence.kind == "only_in_a"
    assert diff.divergence.a_seq == 1
    assert diff.divergence.b_seq is None


def test_lcs_resyncs_after_mid_run_divergence(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    for rid, text in ((a, "alpha"), (b, "beta")):
        _append(
            store, rid, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator"
        )
        _append(store, rid, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": text})
        _append(
            store, rid, EventType.TOOL_REQUESTED, {"tool": "shell_exec", "args": {"command": "ls"}}
        )
        _append(store, rid, EventType.RUN_FINISHED, {"result": "ok"}, source="orchestrator")

    diff = diff_runs(store, a, b)
    # one changed message mid-run must NOT cascade the identical tail into only_in_*
    assert _kinds(diff) == ["same", "changed", "same", "same"]
    assert diff.message_divergences == 1
    assert diff.counts["only_in_a"] == diff.counts["only_in_b"] == 0


def test_inserted_event_in_b_is_only_in_b(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    for rid in (a, b):
        _append(
            store, rid, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator"
        )
    _append(store, b, EventType.MESSAGE_EMITTED, {"role": "user", "text": "injected steer"})
    for rid in (a, b):
        _append(
            store, rid, EventType.TOOL_REQUESTED, {"tool": "shell_exec", "args": {"command": "ls"}}
        )
        _append(store, rid, EventType.RUN_FINISHED, {"result": "ok"}, source="orchestrator")

    diff = diff_runs(store, a, b)
    # the insertion shows as one only_in_b; the shared tail re-syncs to same
    assert _kinds(diff) == ["same", "only_in_b", "same", "same"]
    assert diff.entries[1].type == "MessageEmitted"


def test_diff_runs_unknown_run_raises(store: EventStore, make_run_id: MakeRunId) -> None:
    a = make_run_id()
    _append(store, a, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator")
    with pytest.raises(ValueError, match="unknown run"):
        diff_runs(store, a, f"no-such-{ULID()}")
    with pytest.raises(ValueError, match="unknown run"):
        diff_runs(store, f"no-such-{ULID()}", a)


# --------------------------------------------------------------------------- #
# render_diff — context collapse
# --------------------------------------------------------------------------- #


def test_render_collapses_same_context(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    for rid in (a, b):
        _append(
            store, rid, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator"
        )
        for i in range(10):
            _append(store, rid, EventType.MESSAGE_EMITTED, {"role": "assistant", "text": f"m{i}"})
    _append(store, b, EventType.RUN_FINISHED, {"result": "late"}, source="orchestrator")

    diff = diff_runs(store, a, b)
    text = render_diff(diff, context=2)
    assert "… 9 identical events …" in text  # 11 same, only the 2 nearest the divergence shown
    assert "+ a:   · b:  11 RunFinished" in text
    # negative context shows every entry, no collapse
    full = render_diff(diff, context=-1)
    assert "identical events" not in full
    assert full.count("= a:") == 11


# --------------------------------------------------------------------------- #
# CLI — loom diff
# --------------------------------------------------------------------------- #


def _cli_app() -> typer.Typer:
    """A typer app with `diff` mounted as a subcommand (like the real `loom` app).

    register() adds a single command; a second no-op command keeps typer in
    subcommand mode so `invoke(app, ["diff", …])` matches the production CLI.
    """
    app = typer.Typer()
    register(app)

    @app.command()
    def noop() -> None:  # pragma: no cover - never invoked
        pass

    return app


def test_cli_diff_human_and_json(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    _build_run(store, a, model="stub-a", answer="done")
    _build_run(store, b, model="stub-b", answer="done elsewhere")

    app = _cli_app()
    runner = CliRunner()

    human = runner.invoke(app, ["diff", a, b])
    assert human.exit_code == 0, human.output
    assert f"diff {a} ↔ {b}" in human.output
    assert "divergence: entry 1 (changed) at a seq 1 / b seq 1" in human.output
    assert "model Δ" in human.output
    assert "stub-a → stub-b" in human.output

    machine = runner.invoke(app, ["diff", a, b, "--json"])
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.output)
    assert payload["run_a"] == a
    assert payload["run_b"] == b
    assert payload["identical"] is False
    assert payload["counts"]["changed"] >= 2
    assert payload["divergence"]["index"] == 1
    assert [d["model_b"] for d in payload["model_deltas"]] == ["stub-b", "stub-b"]
    # entries validate back into the frozen model
    assert all(DiffEntry.model_validate(e).index == i for i, e in enumerate(payload["entries"]))


def test_cli_diff_identical_runs(store: EventStore, make_run_id: MakeRunId) -> None:
    a, b = make_run_id(), make_run_id()
    _build_run(store, a, model="stub-x", answer="done")
    _build_run(store, b, model="stub-x", answer="done")

    res = CliRunner().invoke(_cli_app(), ["diff", a, b])
    assert res.exit_code == 0, res.output
    assert "divergence: none — the runs are identical" in res.output


def test_cli_diff_unknown_run_exits_1(store: EventStore, make_run_id: MakeRunId) -> None:
    a = make_run_id()
    _append(store, a, EventType.RUN_STARTED, {"agent": "t", "goal": "g"}, source="orchestrator")
    res = CliRunner().invoke(_cli_app(), ["diff", a, f"no-such-{ULID()}"])
    assert res.exit_code == 1
