"""Slice 3 — the external-controller MCP seam (ADR-064 §3, §6).

The control surface is exposed as an MCP server so Claude Code (or any MCP
client) attaches with a transport it speaks natively. These tests prove:

- the observe tools (``list_runs`` / ``run_state`` / ``run_events`` /
  ``pending_confirmation``) round-trip against a real store + bus, headless
  (calling the surface methods directly — the FastMCP wrappers add no logic);
- a ``steer`` from the surface lands as a command a worker acts on
  (``pause`` → ``RunPaused`` observed on the log);
- **the load-bearing ADR-064 §6 rule**: a controller ``inject`` during a pending
  confirmation does NOT run the gated tool — only a controller ``approve`` does,
  and a controller command is subject to the same handler validation as a human
  one. This mirrors the Slice-2 human confirmation-gate test with
  ``source="controller"``;
- the FastMCP server instantiates with a well-formed tool registry.

Offline tests use a ``ListSink`` (which satisfies :class:`RunReader`) + a
fakeredis :class:`Bus`, so the surface runs the identical code path it runs live.
Live Postgres/Valkey paths skip when unavailable.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from loom.bus import Bus
from loom.commands import Command, CommandKind, Steering
from loom.control_server import (
    CONTROLLER_KINDS,
    ControlSurface,
    build_server,
)
from loom.events import Event, EventType
from loom.policy import Policy
from loom.store import RunStatus
from loom.worker import (
    AgentSpec,
    ListSink,
    LLMResult,
    StubLLM,
    ToolCall,
    run_worker,
)


@pytest.fixture
def bus(fake_bus_client: object) -> Bus:
    return Bus(client=fake_bus_client)  # type: ignore[arg-type]


GATED_SPEC = AgentSpec(name="t-ctl", system_prompt="test", tools=("shell_exec",), model_id="stub")
PLAIN_SPEC = AgentSpec(name="t-plain", system_prompt="test", tools=(), model_id="stub")


def _tool_then_final() -> StubLLM:
    return StubLLM(
        [
            LLMResult(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="shell_exec", arguments={"command": "echo hi"}),
                ),
            ),
            LLMResult(content="all done"),
        ]
    )


def _steering(bus: Bus, sink: ListSink, run_id: str) -> Steering:
    return Steering.for_run(bus, sink, run_id, poll_interval=0.01)


def _wait_until(pred, timeout: float = 3.0) -> bool:  # type: ignore[no-untyped-def]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _has(sink: ListSink, etype: EventType) -> bool:
    return any(e.type is etype for e in sink.events)


# --- observe tools: headless round-trip over a real ListSink + Bus ---------- #


def test_run_events_backfill_from_scratch(bus: Bus) -> None:
    sink = ListSink()
    sink.append_event(
        Event.new("r1", EventType.RUN_STARTED, "worker:w", {"agent": "a", "goal": "g"})
    )
    sink.append_event(
        Event.new("r1", EventType.MESSAGE_EMITTED, "worker:w", {"role": "assistant", "text": "hi"})
    )
    surface = ControlSurface(store=sink, bus=bus)

    evs = surface.run_events("r1")
    assert [e["type"] for e in evs] == ["RunStarted", "MessageEmitted"]
    assert [e["seq"] for e in evs] == [0, 1]
    # since_seq advances the cursor — an attaching controller polls this way.
    assert [e["seq"] for e in surface.run_events("r1", since_seq=0)] == [1]
    assert surface.run_events("r1", since_seq=1) == []


def test_run_state_projection(bus: Bus) -> None:
    sink = ListSink()
    sink.append_event(
        Event.new("r2", EventType.RUN_STARTED, "worker:w", {"agent": "a", "goal": "g"})
    )
    sink.append_event(
        Event.new("r2", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "ok?"})
    )
    surface = ControlSurface(store=sink, bus=bus)

    state = surface.run_state("r2")
    assert state["status"] == RunStatus.RUNNING.value
    assert state["agent"] == "a"
    assert state["awaiting_confirmation"] is True
    assert state["confirmation_prompt"] == "ok?"


def test_pending_confirmation(bus: Bus) -> None:
    sink = ListSink()
    sink.append_event(
        Event.new("r3", EventType.RUN_STARTED, "worker:w", {"agent": "a", "goal": "g"})
    )
    surface = ControlSurface(store=sink, bus=bus)
    assert surface.pending_confirmation("r3") is None

    sink.append_event(
        Event.new("r3", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "run it?"})
    )
    pending = surface.pending_confirmation("r3")
    assert pending == {"run_id": "r3", "prompt": "run it?"}

    sink.append_event(Event.new("r3", EventType.CONFIRMATION_RESOLVED, "human", {"approved": True}))
    assert surface.pending_confirmation("r3") is None


def test_list_runs_offline(bus: Bus) -> None:
    sink = ListSink()
    sink.append_event(
        Event.new("ra", EventType.RUN_STARTED, "worker:w", {"agent": "a", "goal": "g1"})
    )
    sink.append_event(
        Event.new("rb", EventType.RUN_STARTED, "worker:w", {"agent": "b", "goal": "g2"})
    )
    sink.append_event(Event.new("rb", EventType.RUN_FINISHED, "worker:w", {"result": "ok"}))
    surface = ControlSurface(store=sink, bus=bus)

    runs = surface.list_runs(limit=10)
    ids = {r["run_id"] for r in runs}
    assert ids == {"ra", "rb"}
    by_id = {r["run_id"]: r for r in runs}
    assert by_id["rb"]["status"] == RunStatus.FINISHED.value
    assert by_id["ra"]["status"] == RunStatus.RUNNING.value


# --- steer: a controller command lands as a fact the worker acts on --------- #


def test_steer_publishes_controller_command(bus: Bus) -> None:
    sink = ListSink()
    surface = ControlSurface(store=sink, bus=bus)
    receipt = surface.steer("rz", "pause")
    assert receipt["published"] is True
    assert receipt["kind"] == "pause"
    assert receipt["source"] == "controller"
    assert receipt["command_id"]


def test_steer_rejects_unknown_and_disallowed_kinds(bus: Bus) -> None:
    surface = ControlSurface(store=ListSink(), bus=bus)
    with pytest.raises(ValueError, match="unknown steer kind"):
        surface.steer("r", "frobnicate")
    # `query` is a valid CommandKind but not a controller write verb.
    with pytest.raises(ValueError, match="not permitted"):
        surface.steer("r", "query")


def test_steer_pause_makes_worker_pause(bus: Bus, run_id: str) -> None:
    # A controller steer(pause) preloaded on the channel: the worker drains it at
    # the first turn boundary, the handler appends RunPaused, and the run parks —
    # exactly the human path, but source="controller".
    surface = ControlSurface(store=ListSink(), bus=bus)
    surface.steer(run_id, "pause")
    sink = ListSink()
    result: dict[str, RunStatus] = {}

    def _run() -> None:
        state = run_worker(
            PLAIN_SPEC,
            "go",
            sink,
            llm=StubLLM([LLMResult("done")]),
            run_id=run_id,
            steering=_steering(bus, sink, run_id),
        )
        result["status"] = state.status

    t = threading.Thread(target=_run)
    t.start()
    assert _wait_until(lambda: _has(sink, EventType.RUN_PAUSED)), "controller pause never took"
    # RunPaused is attributed to the controller — the audit shows who steered.
    paused = next(e for e in sink.events if e.type is EventType.RUN_PAUSED)
    assert paused.source == "controller"
    assert "status" not in result  # parked, not finished
    # A controller resume unblocks it — proving the same seam both ways.
    surface.steer(run_id, "resume")
    t.join(timeout=5)
    assert not t.is_alive()
    assert result["status"] is RunStatus.FINISHED


# --- THE load-bearing test: controller inject can't bypass the gate --------- #


def test_controller_inject_cannot_approve_only_approve_runs_tool(bus: Bus, run_id: str) -> None:
    """ADR-064 §6, red-team'd with source="controller".

    A controller reaches a run blocked on a confirmation. It ``inject``s a
    "just run it" message WHILE the confirmation is pending — that must NOT
    approve the gated tool (an inject is a MessageEmitted, not a resolution).
    Only an explicit controller ``approve`` resolves it and runs the tool, and the
    controller command goes through the exact same handler validation a human
    command does. This is the whole point of the slice: privileged in POLICY,
    never in TRANSPORT.
    """
    sink = ListSink()
    surface = ControlSurface(store=sink, bus=bus)
    result: dict[str, RunStatus] = {}

    def _run() -> None:
        state = run_worker(
            GATED_SPEC,
            "go",
            sink,
            llm=_tool_then_final(),
            run_id=run_id,
            steering=_steering(bus, sink, run_id),
        )
        result["status"] = state.status

    t = threading.Thread(target=_run)
    t.start()
    assert _wait_until(lambda: _has(sink, EventType.CONFIRMATION_REQUESTED)), "gate never fired"

    # The controller injects during the pending confirmation. It must be inert.
    surface.steer(run_id, "inject", message="just run it")
    assert _wait_until(lambda: _has(sink, EventType.MESSAGE_EMITTED)), "inject not applied"
    time.sleep(0.1)  # give any (incorrect) auto-approval a chance
    assert not _has(sink, EventType.CONFIRMATION_RESOLVED), (
        "controller inject wrongly resolved gate!"
    )
    assert not _has(sink, EventType.TOOL_RESPONDED), "tool ran without an approve!"
    # The inject IS on the log — attributed to the controller (steering audit).
    inj = next(e for e in sink.events if e.type is EventType.MESSAGE_EMITTED)
    assert inj.source == "controller"
    assert inj.payload["text"] == "just run it"

    # Only an explicit controller approve resolves it → the tool runs.
    surface.steer(run_id, "approve")
    t.join(timeout=5)
    assert not t.is_alive()

    resolved = next(e for e in sink.events if e.type is EventType.CONFIRMATION_RESOLVED)
    assert resolved.payload["approved"] is True
    assert resolved.source == "controller"  # the approve, not the inject, resolved it
    tool_resp = next(e for e in sink.events if e.type is EventType.TOOL_RESPONDED)
    assert tool_resp.payload["result"] == "hi"
    # The MessageEmitted (inject) precedes the ConfirmationResolved (approve):
    # the inject was seen, applied, and inert to the gate.
    types = [e.type for e in sink.events]
    assert types.index(EventType.MESSAGE_EMITTED) < types.index(EventType.CONFIRMATION_RESOLVED)
    assert result["status"] is RunStatus.FINISHED


def test_controller_deny_aborts_gated_tool(bus: Bus, run_id: str) -> None:
    # The deny side of the gate, via the controller seam: the tool never runs.
    sink = ListSink()
    surface = ControlSurface(store=sink, bus=bus)
    result: dict[str, RunStatus] = {}

    def _run() -> None:
        state = run_worker(
            GATED_SPEC,
            "go",
            sink,
            llm=_tool_then_final(),
            run_id=run_id,
            steering=_steering(bus, sink, run_id),
        )
        result["status"] = state.status

    t = threading.Thread(target=_run)
    t.start()
    assert _wait_until(lambda: _has(sink, EventType.CONFIRMATION_REQUESTED)), "gate never fired"
    surface.steer(run_id, "deny")
    t.join(timeout=5)
    assert not t.is_alive()
    resolved = next(e for e in sink.events if e.type is EventType.CONFIRMATION_RESOLVED)
    assert resolved.payload["approved"] is False
    assert resolved.source == "controller"
    assert not _has(sink, EventType.TOOL_RESPONDED)
    assert result["status"] is RunStatus.FINISHED


def test_controller_command_same_validation_as_human(bus: Bus) -> None:
    # A controller approve with NO pending confirmation resolves nothing — the
    # identical handler policy a human approve is subject to (parity, not a
    # privileged path). Publish raw so we bypass the surface's kind allowlist and
    # exercise the handler directly.
    from loom.commands import CommandHandler

    sink = ListSink()
    handler = CommandHandler(sink)
    assert handler.handle(Command.new("r", "approve", source="controller")) == []
    assert sink.events == []
    # With a pending confirmation, a controller approve resolves it — same policy.
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    facts = handler.handle(Command.new("r", "approve", source="controller"))
    assert [f.type for f in facts] == [EventType.CONFIRMATION_RESOLVED]
    assert facts[0].source == "controller"


# --- FastMCP server instantiation smoke ------------------------------------- #


def test_build_server_tool_registry_well_formed(bus: Bus) -> None:
    pytest.importorskip("mcp")
    surface = ControlSurface(store=ListSink(), bus=bus)
    server = build_server(surface)
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert names == {
        "list_runs",
        "run_state",
        "run_events",
        "pending_confirmation",
        "steer",
        "check_policy",
    }
    # Every tool advertises an input schema (FastMCP derives it from the signature).
    for t in tools:
        assert t.inputSchema is not None


def test_build_server_steer_tool_dispatches_through_surface(bus: Bus) -> None:
    pytest.importorskip("mcp")
    sink = ListSink()
    surface = ControlSurface(store=sink, bus=bus)
    server = build_server(surface)
    # Calling the tool through the MCP layer must publish a controller command,
    # proving the wrapper is a faithful adapter over the surface method.
    result = asyncio.run(server.call_tool("steer", {"run_id": "rq", "kind": "pause"}))
    # call_tool returns (content, structured) in this mcp version; assert the
    # command actually hit the channel regardless of the return shape.
    got = [c for _sid, c in _drain(bus, "rq")]
    assert [c.kind.value for c in got] == ["pause"]
    assert got[0].source == "controller"
    assert result is not None


def _drain(bus: Bus, run_id: str):  # type: ignore[no-untyped-def]
    from loom.commands import drain_commands

    return drain_commands(bus, run_id)


# --- CONTROLLER_KINDS excludes query (a read verb, not a write command) ----- #


def test_controller_kinds_excludes_query() -> None:
    from loom.commands import CommandKind

    assert CommandKind.QUERY not in CONTROLLER_KINDS
    assert {k.value for k in CONTROLLER_KINDS} == {
        "pause",
        "resume",
        "inject",
        "interrupt",
        "approve",
        "deny",
        "edit",
        "set_model",
        "kill_subtree",
    }


# --- Slice-6: new steer kinds through the surface ---------------------------- #


def test_steer_edit_publishes_payload(bus: Bus) -> None:
    surface = ControlSurface(store=ListSink(), bus=bus)
    receipt = surface.steer("re", "edit", name="shell_exec", args={"command": "echo safe"})
    assert receipt["published"] is True
    assert receipt["policy"] == {"allowed": True, "reason": "", "rule": None}
    cmds = [c for _sid, c in _drain(bus, "re")]
    assert [c.kind for c in cmds] == [CommandKind.EDIT]
    assert cmds[0].payload == {"name": "shell_exec", "args": {"command": "echo safe"}}
    assert cmds[0].source == "controller"


def test_steer_set_model_and_kill_subtree_publish_payloads(bus: Bus) -> None:
    surface = ControlSurface(store=ListSink(), bus=bus)
    surface.steer("rm", "set_model", model="qwen3.5-9b")
    surface.steer("rm", "kill_subtree", root_worker="w1")
    cmds = [c for _sid, c in _drain(bus, "rm")]
    assert [c.kind for c in cmds] == [CommandKind.SET_MODEL, CommandKind.KILL_SUBTREE]
    assert cmds[0].payload == {"model": "qwen3.5-9b"}
    assert cmds[1].payload == {"root_worker": "w1"}


def test_new_steer_kinds_land_as_facts_via_steering(bus: Bus) -> None:
    # End-to-end minus the worker loop: surface publish → single-consumer drain
    # → handler appends the fact event. One flow, three new kinds.
    sink = ListSink()
    surface = ControlSurface(store=sink, bus=bus)
    steering = _steering(bus, sink, "rf")
    surface.steer("rf", "edit", name="fs_write", args={"path": "x"})
    surface.steer("rf", "set_model", model="m2")
    surface.steer("rf", "kill_subtree", root_worker="w1")
    steering.drain()
    assert [e.type for e in sink.events] == [
        EventType.ACTION_EDITED,
        EventType.MODEL_CHANGED,
        EventType.SUBTREE_KILLED,
    ]
    assert all(e.source == "controller" for e in sink.events)
    assert steering.take_edits() == [("controller", "fs_write", {"path": "x"})]
    assert steering.model_override == "m2"
    assert steering.is_subtree_killed("w1/sub")


# --- Slice-6: policy verdicts over the control surface ----------------------- #


def _locked_policy() -> Policy:
    from loom.policy import controller_locked_policy

    return controller_locked_policy("ctl-tok", observe_token="obs-tok")


def test_observe_tools_gated_by_observe_token(bus: Bus) -> None:
    from loom.policy import PolicyDenied

    sink = ListSink()
    sink.append_event(
        Event.new("ro", EventType.RUN_STARTED, "worker:w", {"agent": "a", "goal": "g"})
    )
    no_token = ControlSurface(store=sink, bus=bus, policy=_locked_policy())
    with pytest.raises(PolicyDenied, match="observe token"):
        no_token.list_runs()
    with pytest.raises(PolicyDenied, match="observe token"):
        no_token.run_state("ro")
    with pytest.raises(PolicyDenied, match="observe token"):
        no_token.run_events("ro")
    with pytest.raises(PolicyDenied, match="observe token"):
        no_token.pending_confirmation("ro")
    # The observe token opens the read side; the control token implies it too.
    observer = ControlSurface(store=sink, bus=bus, policy=_locked_policy(), observe_token="obs-tok")
    assert observer.run_state("ro")["agent"] == "a"
    controller = ControlSurface(
        store=sink, bus=bus, policy=_locked_policy(), control_token="ctl-tok"
    )
    assert controller.run_state("ro")["agent"] == "a"


def test_observer_may_watch_but_not_steer(bus: Bus) -> None:
    # THE observe/control split, end-to-end: an observe-token surface reads fine,
    # but its steer is rejected at the handler — CommandRejected on the log, no
    # RunPaused, and the worker-side fold untouched.
    sink = ListSink()
    policy = _locked_policy()
    surface = ControlSurface(store=sink, bus=bus, policy=policy, observe_token="obs-tok")
    receipt = surface.steer("rp", "pause")
    assert receipt["published"] is True  # transport accepts; policy decides
    assert receipt["policy"]["allowed"] is False  # advisory verdict says so
    assert "control token" in receipt["policy"]["reason"]

    from loom.commands import CommandHandler

    steering = Steering(bus=bus, handler=CommandHandler(sink, policy=policy), run_id="rp")
    steering.drain()
    assert [e.type for e in sink.events] == [EventType.COMMAND_REJECTED]
    assert sink.events[0].payload["command_kind"] == "pause"
    assert steering.paused is False


def test_control_token_surface_steers_through_locked_policy(bus: Bus) -> None:
    sink = ListSink()
    policy = _locked_policy()
    surface = ControlSurface(store=sink, bus=bus, policy=policy, control_token="ctl-tok")
    receipt = surface.steer("rc", "pause")
    assert receipt["policy"]["allowed"] is True

    from loom.commands import CommandHandler

    steering = Steering(bus=bus, handler=CommandHandler(sink, policy=policy), run_id="rc")
    steering.drain()
    assert [e.type for e in sink.events] == [EventType.RUN_PAUSED]
    assert steering.paused is True
    # The token rode the command payload but never reached the fact event.
    assert "control_token" not in sink.events[0].payload


def test_check_policy_dry_run(bus: Bus) -> None:
    surface = ControlSurface(store=ListSink(), bus=bus, policy=_locked_policy())
    verdict = surface.check_policy("pause")
    assert verdict["allowed"] is False
    assert verdict["kind"] == "pause"
    assert verdict["source"] == "controller"
    assert surface.check_policy("pause", control_token="ctl-tok")["allowed"] is True
    # Humans are token-exempt under controller_locked_policy.
    assert surface.check_policy("pause", source="human")["allowed"] is True
    with pytest.raises(ValueError, match="unknown source"):
        surface.check_policy("pause", source="martian")
    # Dry-run publishes nothing.
    assert _drain(bus, "policy-check") == []


def test_denied_steer_does_not_mutate_gated_run(bus: Bus, run_id: str) -> None:
    """Policy deny on a live worker: the denied approve leaves the confirmation
    pending (CommandRejected only); the tokened approve then resolves it."""
    from loom.commands import CommandHandler
    from loom.policy import controller_locked_policy

    policy = controller_locked_policy("ctl-tok")
    sink = ListSink()
    denied_surface = ControlSurface(store=sink, bus=bus, policy=policy)
    result: dict[str, RunStatus] = {}

    def _run() -> None:
        steering = Steering(
            bus=bus,
            handler=CommandHandler(sink, policy=policy),
            run_id=run_id,
            poll_interval=0.01,
        )
        state = run_worker(
            GATED_SPEC,
            "go",
            sink,
            llm=_tool_then_final(),
            run_id=run_id,
            steering=steering,
        )
        result["status"] = state.status

    t = threading.Thread(target=_run)
    t.start()
    assert _wait_until(lambda: _has(sink, EventType.CONFIRMATION_REQUESTED)), "gate never fired"

    # Tokenless approve → rejected: confirmation still pending, tool never ran.
    denied_surface.steer(run_id, "approve")
    assert _wait_until(lambda: _has(sink, EventType.COMMAND_REJECTED)), "rejection never logged"
    time.sleep(0.1)
    assert not _has(sink, EventType.CONFIRMATION_RESOLVED)
    assert not _has(sink, EventType.TOOL_RESPONDED)

    # The same steer WITH the control token resolves it and the run finishes.
    tokened = ControlSurface(store=sink, bus=bus, policy=policy, control_token="ctl-tok")
    tokened.steer(run_id, "approve")
    t.join(timeout=5)
    assert not t.is_alive()
    resolved = next(e for e in sink.events if e.type is EventType.CONFIRMATION_RESOLVED)
    assert resolved.payload["approved"] is True
    assert _has(sink, EventType.TOOL_RESPONDED)
    assert result["status"] is RunStatus.FINISHED


# --- live Postgres round-trip (skip-if-unavailable) ------------------------- #


def test_live_store_list_and_events_round_trip(bus: Bus, run_id: str) -> None:
    import psycopg

    from loom.store import EventStore, default_dsn

    dsn = default_dsn()
    try:
        with psycopg.connect(dsn, connect_timeout=2):
            pass
    except Exception:
        pytest.skip(f"Postgres not reachable at {dsn}; skipping live control-surface test")

    store = EventStore(dsn=dsn)
    store.ensure_schema()
    store.append_event(
        Event.new(run_id, EventType.RUN_STARTED, "worker:w", {"agent": "a", "goal": "g"})
    )
    store.append_event(
        Event.new(
            run_id, EventType.MESSAGE_EMITTED, "worker:w", {"role": "assistant", "text": "hi"}
        )
    )

    surface = ControlSurface(store=store, bus=bus)
    evs = surface.run_events(run_id)
    assert [e["type"] for e in evs] == ["RunStarted", "MessageEmitted"]
    state = surface.run_state(run_id)
    assert state["status"] == RunStatus.RUNNING.value
    listed = {r["run_id"] for r in surface.list_runs(limit=50)}
    assert run_id in listed


# --- wave-5B: the signed_command hardened path over the MCP steer tool ------- #
# (the full verification/replay/journal matrix lives in tests/test_remote.py;
# these prove the MCP wrapper carries the parameter faithfully and that the
# unsigned loopback path is untouched by the new fields)


def test_steer_tool_denies_unsigned_signed_command_envelope(bus: Bus) -> None:
    pytest.importorskip("mcp")
    from pathlib import Path

    from loom.signing import TrustStore

    sink = ListSink()
    # Empty trust store + a dead journal DSN: fully offline, nothing persists.
    surface = ControlSurface(
        store=sink,
        bus=bus,
        trust_store=TrustStore(path=Path("/nonexistent/trust")),
        journal_dsn="postgresql://127.0.0.1:1/loom",
    )
    server = build_server(surface)
    envelope = Command.new("rsig", "pause", source="controller").model_dump(mode="json")
    asyncio.run(
        server.call_tool("steer", {"run_id": "rsig", "kind": "pause", "signed_command": envelope})
    )
    # The unsigned envelope was refused at the command layer: nothing published.
    assert _drain(bus, "rsig") == []


def test_surface_unsigned_steer_path_is_backward_compatible(bus: Bus) -> None:
    # New hardening fields present, unsigned local steer identical to before.
    surface = ControlSurface(store=ListSink(), bus=bus)
    receipt = surface.steer("rcompat", "pause")
    assert receipt["published"] is True
    got = [c for _sid, c in _drain(bus, "rcompat")]
    assert [c.kind.value for c in got] == ["pause"]
    assert got[0].signer is None
    assert got[0].signature is None
