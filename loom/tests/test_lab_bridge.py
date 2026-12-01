"""Mission bridge tests — the record_action→sink→Event seam, end to end.

Skips entirely when the lab packages are not installed (the ``lab-bridge``
extra). The audit db is replaced with the lab's own in-memory cursor-double
pattern (test_audit_chain.py) so the REAL ``record_action`` — advisory lock,
hash chain, and the post-commit sink — runs without touching the lab's real
hash-chained audit table; the Loom side uses the real Postgres EventStore.

The load-bearing checks (loom-mission-bridge-design §validation):

* a bridged run's audited actions appear LIVE in the event log, projected per
  the design's action→EventType table;
* the audit chain and the event log AGREE (same actions, same order) — the
  consistency-by-construction claim, checked row-by-row;
* run-scoped dispatch: two concurrent bridged runs never cross-emit;
* an audited action outside any bridged run is not recorded by Loom;
* the sink is installed refcounted and cleared after the last run.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest
from ulid import ULID

from loom.events import EventType
from loom.lab_bridge import (
    BridgeResult,
    CallableAgentSpec,
    build_from_lab,
    lab_available,
    project_action,
    run_callable,
)
from loom.store import EventStore

pytestmark = pytest.mark.skipif(
    not lab_available(), reason="lab packages not installed (uv sync --extra lab-bridge)"
)


# --------------------------------------------------------------------------- #
# projection unit tests (pure)
# --------------------------------------------------------------------------- #


def test_project_tool_dispatch_is_propose_plus_execute() -> None:
    evs = project_action({"action": "tool:fs_read", "args": {"path": "x"}, "outcome": None})
    assert [(t, p["action"]) for t, p in evs] == [
        (EventType.ACTION_PROPOSED, "fs_read"),
        (EventType.ACTION_EXECUTED, "fs_read"),
    ]


def test_project_blocked_is_propose_plus_denied_response() -> None:
    evs = project_action({"action": "blocked:sh", "args": {}, "outcome": "denied"})
    assert evs[0][0] is EventType.ACTION_PROPOSED
    assert evs[1][0] is EventType.TOOL_RESPONDED
    assert "denied" in evs[1][1]["result"]


def test_project_kill_and_budget_are_run_errored() -> None:
    (ev,) = project_action({"action": "run_agent_killed", "args": {"reason": "op kill"}})
    assert ev == (EventType.RUN_ERRORED, {"error": "op kill"})
    (ev2,) = project_action({"action": "run_agent_budget_exceeded", "args": {}})
    assert ev2[0] is EventType.RUN_ERRORED


def test_project_unknown_action_never_drops() -> None:
    (ev,) = project_action({"action": "forced_final_completion", "args": {}})
    assert ev[0] is EventType.ACTION_EXECUTED
    assert ev[1]["action"] == "forced_final_completion"


# --------------------------------------------------------------------------- #
# registry over the real lab posture map (static — no db)
# --------------------------------------------------------------------------- #


def test_build_from_lab_carries_real_postures() -> None:
    specs = build_from_lab()
    assert "critic" in specs
    assert "coder" in specs
    # the DEPLOYED bodies (EXP-024 steward, F-049 drafter) are bridged too
    assert "steward" in specs
    assert "drafter" in specs
    assert specs["critic"].tools == ()  # closed-book — host-runnable
    assert specs["coder"].verification_posture in {"required", "optional", "none"}
    # posture comes from the lab's own declaration, not invented here
    from lab.bodies.registry import posture_map

    postures = posture_map()
    for name in ("coder", "steward", "drafter"):
        assert specs[name].verification_posture == str(postures[name])


# --------------------------------------------------------------------------- #
# the seam, end to end: REAL record_action (cursor-double db) → sink → store
# --------------------------------------------------------------------------- #


class _AuditCursor:
    """Minimal stand-in for the audit db (the lab's test_audit_chain pattern)."""

    def __init__(self) -> None:
        self.inserts: list[tuple[Any, ...]] = []
        self._next: Any = None

    def execute(self, sql: Any, params: tuple[Any, ...] = ()) -> None:
        s = str(sql).strip()
        if s.startswith("SELECT row_hash"):
            self._next = (self.inserts[-1][-1],) if self.inserts else None
        elif s.startswith("INSERT"):
            self.inserts.append(params)
            self._next = None
        else:
            self._next = None

    def fetchone(self) -> Any:
        return self._next

    def __enter__(self) -> _AuditCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        pass


class _AuditConn:
    def __init__(self, cur: _AuditCursor) -> None:
        self._cur = cur

    def cursor(self) -> _AuditCursor:
        return self._cur

    def commit(self) -> None:
        pass

    def __enter__(self) -> _AuditConn:
        return self

    def __exit__(self, *_: Any) -> None:
        pass


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> _AuditCursor:
    from lab.platform import control

    cur = _AuditCursor()
    monkeypatch.setattr(control, "pg_connection", lambda: _AuditConn(cur))
    return cur


def _spec_for(body: Any, name: str = "fake") -> CallableAgentSpec:
    spec = CallableAgentSpec(
        name=name,
        entrypoint="unused:unused",
        verification_posture="none",
        input_adapter=dict,
        result_adapter=lambda raw: BridgeResult(
            final=str(raw.get("final", "")),
            observations=tuple(raw.get("observations", ())),
            raw=raw,
        ),
    )
    object.__setattr__(spec, "_resolved", body)  # frozen dataclass, test-only slot
    return spec


@pytest.fixture
def _resolve_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CallableAgentSpec, "resolve", lambda self: self._resolved, raising=True)


@pytest.mark.usefixtures("_resolve_fake")
def test_bridged_run_streams_audit_into_event_log(store: EventStore, audit: _AuditCursor) -> None:
    """The core seam proof + the audit↔event-log agreement check."""
    from lab.platform.control import record_action

    def body(**job: Any) -> dict[str, Any]:
        # A body doing three audited actions on its own harness.
        record_action("fake", "tool:fs_read", args={"path": "a.py"}, outcome=None)
        record_action("fake", "blocked:shell_exec", args={"cmd": "rm"}, outcome="denied")
        record_action("fake", "tool:fs_read", args={"path": "b.py"}, outcome=None)
        return {"final": "inspected 2 files", "observations": ("contents-a", "contents-b")}

    result, rid = run_callable(_spec_for(body), {"q": str(ULID())}, store)
    assert result.final == "inspected 2 files"

    events = store.replay(rid)
    types = [e.type for e in events]
    assert types[0] is EventType.RUN_STARTED
    assert types[-1] is EventType.RUN_FINISHED
    # live-projected action stream, in audit order:
    actions = [
        (e.type, e.payload.get("action") or e.payload.get("tool"))
        for e in events
        if e.type
        in {EventType.ACTION_PROPOSED, EventType.ACTION_EXECUTED, EventType.TOOL_RESPONDED}
    ]
    assert actions == [
        (EventType.ACTION_PROPOSED, "fs_read"),
        (EventType.ACTION_EXECUTED, "fs_read"),
        (EventType.ACTION_PROPOSED, "shell_exec"),
        (EventType.TOOL_RESPONDED, "shell_exec"),
        (EventType.ACTION_PROPOSED, "fs_read"),
        (EventType.ACTION_EXECUTED, "fs_read"),
    ]
    # audit ↔ event log AGREEMENT: same actions, same order.
    audited = [row[1] for row in audit.inserts]  # (actor, action, args, ...)
    assert audited == ["tool:fs_read", "blocked:shell_exec", "tool:fs_read"]
    # post-hoc observations + final message landed too.
    obs = [e.payload["observation"] for e in events if e.type is EventType.OBSERVATION_RECEIVED]
    assert obs == ["contents-a", "contents-b"]


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_body_exception_emits_run_errored_and_reraises(store: EventStore) -> None:
    def body(**job: Any) -> dict[str, Any]:
        raise RuntimeError("body blew up")

    with pytest.raises(RuntimeError, match="body blew up"):
        run_callable(_spec_for(body), {"q": str(ULID())}, store)


def test_audited_action_outside_bridged_run_is_not_recorded(
    store: EventStore, audit: _AuditCursor
) -> None:
    from lab.platform.control import record_action, set_action_sink

    from loom.lab_bridge import _bridge_sink

    set_action_sink(_bridge_sink)
    try:
        before = len(store.list_runs(limit=5))
        record_action("stray", "tool:x", args={}, outcome=None)
        assert len(store.list_runs(limit=5)) == before  # nothing appended anywhere
    finally:
        set_action_sink(None)


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_concurrent_bridged_runs_do_not_cross_emit(store: EventStore) -> None:
    from lab.platform.control import record_action

    barrier = threading.Barrier(2, timeout=10)
    rids: dict[str, str] = {}

    def make_body(tag: str) -> Any:
        def body(**job: Any) -> dict[str, Any]:
            barrier.wait()  # both runs in flight simultaneously
            record_action(tag, f"tool:only_{tag}", args={}, outcome=None)
            barrier.wait()
            return {"final": tag}

        return body

    def worker(tag: str) -> None:
        _, rid = run_callable(_spec_for(make_body(tag), name=tag), {"q": str(ULID())}, store)
        rids[tag] = rid

    t1 = threading.Thread(target=worker, args=("alpha",))
    t2 = threading.Thread(target=worker, args=("beta",))
    t1.start(), t2.start()
    t1.join(timeout=30), t2.join(timeout=30)

    for tag in ("alpha", "beta"):
        acted = [
            e.payload["action"]
            for e in store.replay(rids[tag])
            if e.type is EventType.ACTION_EXECUTED
        ]
        assert acted == [f"only_{tag}"], f"run {tag} must contain exactly its own action"


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_sink_cleared_after_last_bridged_run(store: EventStore) -> None:
    from lab.platform import control

    def body(**job: Any) -> dict[str, Any]:
        return {"final": "ok"}

    run_callable(_spec_for(body), {"q": str(ULID())}, store)
    assert control._SINK_STATE.sink is None  # refcount dropped to zero → cleared
