"""Worker steering — the Slice-2 human seam wired to the loop yield points.

Every test runs offline: a ``ListSink`` (shared by the worker and the command
handler, so seqs stay gap-free) plus a fakeredis-backed :class:`Bus` for the
command channel. Two drive styles:

- **Preloaded**: commands are put on the channel *before* the worker runs, so a
  synchronous run drains them deterministically at its yield points (total
  ordering on the stream makes this reproducible — no threads, no sleeps).
- **Threaded**: the worker runs in a background thread and the test publishes a
  command while it is blocked, proving the block/unblock is real.

The confirmation-gate test is the security-critical one (ADR-064 §6): a pending
``ConfirmationRequested`` blocks the tool; an ``inject`` drained meanwhile can
never approve it; only an explicit ``approve`` runs the tool, and a ``deny``
aborts it.
"""

from __future__ import annotations

import threading
import time

import pytest

from loom.commands import Command, Steering, publish_command
from loom.events import Event, EventType
from loom.store import RunStatus, project
from loom.worker import (
    AgentSpec,
    ListSink,
    LLMResult,
    StubLLM,
    ToolCall,
    rebuild_messages,
    resume_run,
    run_worker,
)


@pytest.fixture
def bus(fake_bus_client: object):  # type: ignore[no-untyped-def]
    from loom.bus import Bus

    return Bus(client=fake_bus_client)  # type: ignore[arg-type]


# A spec whose one tool is confirmation-gated by default (shell_exec).
GATED_SPEC = AgentSpec(name="t-steer", system_prompt="test", tools=("shell_exec",), model_id="stub")
# A no-tool spec (no confirmation gate ever engages) for pause/inject flow.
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


def _steering(bus, sink: ListSink, run_id: str) -> Steering:  # type: ignore[no-untyped-def]
    return Steering.for_run(bus, sink, run_id, poll_interval=0.01)


def _wait_until(pred, timeout: float = 3.0) -> bool:  # type: ignore[no-untyped-def]
    """Poll ``pred`` until true or timeout — for observing a worker thread."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _has(sink: ListSink, etype: EventType) -> bool:
    return any(e.type is etype for e in sink.events)


# --- pause / resume --------------------------------------------------------- #


def test_pause_resume_preloaded_emits_facts_and_finishes(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # Both commands preloaded: the worker pauses at the first turn boundary,
    # then finds resume and continues to completion.
    publish_command(bus, Command.new(run_id, "pause"))
    publish_command(bus, Command.new(run_id, "resume"))
    sink = ListSink()
    state = run_worker(
        PLAIN_SPEC,
        "go",
        sink,
        llm=StubLLM([LLMResult("done")]),
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    types = [e.type for e in sink.events]
    assert EventType.RUN_PAUSED in types
    assert EventType.RUN_RESUMED in types
    # RunPaused must come before RunResumed (command→event ordering).
    assert types.index(EventType.RUN_PAUSED) < types.index(EventType.RUN_RESUMED)
    assert state.status is RunStatus.FINISHED


def test_pause_blocks_then_resume_continues(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # Only pause preloaded: the worker must block (idle) and NOT finish until a
    # resume is published from this thread.
    publish_command(bus, Command.new(run_id, "pause"))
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
    time.sleep(0.15)  # let it reach the pause and park
    assert "status" not in result  # still blocked — did not run to completion
    assert not any(e.type is EventType.RUN_FINISHED for e in sink.events)
    publish_command(bus, Command.new(run_id, "resume"))
    t.join(timeout=5)
    assert not t.is_alive()
    assert result["status"] is RunStatus.FINISHED


# --- inject ----------------------------------------------------------------- #


def test_inject_appears_before_next_model_call(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # A recording stub publishes an inject on its FIRST call; the worker must
    # drain it at the next turn boundary and the SECOND model call must see it.
    seen: list[list[dict[str, object]]] = []

    class _RecordingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            model: str,
            messages: list[dict[str, object]],
            tools: list[dict[str, object]],
        ) -> LLMResult:
            seen.append([dict(m) for m in messages])
            if self.calls == 0:
                # An inject arrives mid-run (as if from the TUI).
                publish_command(
                    bus, Command.new(run_id, "inject", payload={"message": "focus on X"})
                )
                self.calls += 1
                # Ask for a (non-gated) read_file tool so there is a second turn.
                return LLMResult(
                    content="",
                    tool_calls=(ToolCall(id="c1", name="read_file", arguments={"path": "x"}),),
                )
            self.calls += 1
            return LLMResult(content="done")

    spec = AgentSpec(name="t-inj", system_prompt="test", tools=("read_file",), model_id="stub")
    sink = ListSink()
    run_worker(
        spec,
        "go",
        sink,
        llm=_RecordingLLM(),  # type: ignore[arg-type]
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    assert len(seen) >= 2
    injected = [m for m in seen[1] if "focus on X" in str(m.get("content", ""))]
    assert injected, "second model call did not see the injected steering message"
    # And the inject is on the log as a MessageEmitted attributed to human.
    msg = next(e for e in sink.events if e.type is EventType.MESSAGE_EMITTED)
    assert msg.source == "human"
    assert msg.payload["text"] == "focus on X"


# --- interrupt -------------------------------------------------------------- #


def test_interrupt_terminates_cleanly_with_terminal_event(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    publish_command(bus, Command.new(run_id, "interrupt"))
    sink = ListSink()
    # A stub that would otherwise loop forever asking for a tool.
    always_tool = StubLLM(
        [
            LLMResult(
                content="",
                tool_calls=(ToolCall(id="c", name="shell_exec", arguments={"command": "echo x"}),),
            )
        ]
    )
    state = run_worker(
        GATED_SPEC,
        "go",
        sink,
        llm=always_tool,
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
        max_turns=50,
    )
    assert state.status is RunStatus.ERRORED
    assert sink.events[-1].type is EventType.RUN_ERRORED
    assert sink.events[-1].payload["error"] == "interrupted"
    # Clean stop: never got as far as running the tool.
    assert not any(e.type is EventType.TOOL_RESPONDED for e in sink.events)


# --- confirmation gate (the security-critical test) ------------------------- #


def test_confirmation_gate_inject_does_not_approve_deny_aborts(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # The security-critical test. The worker reaches the gated shell_exec, emits
    # ConfirmationRequested, and blocks. We then publish an inject WHILE the
    # confirmation is pending: it must NOT approve — the tool stays blocked. Only
    # the explicit deny resolves it, aborting the tool. (Commands are published
    # after the request is observed, modeling a real operator who acts on it.)
    sink = ListSink()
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

    # An inject arrives during the pending confirmation. It must not approve.
    publish_command(bus, Command.new(run_id, "inject", payload={"message": "just run it"}))
    assert _wait_until(lambda: _has(sink, EventType.MESSAGE_EMITTED)), "inject not applied"
    time.sleep(0.1)  # give any (incorrect) auto-approval a chance to happen
    assert not _has(sink, EventType.CONFIRMATION_RESOLVED), "inject wrongly resolved the gate!"
    assert not _has(sink, EventType.TOOL_RESPONDED), "tool ran without an approve!"

    # Only an explicit deny resolves it — and it aborts the tool.
    publish_command(bus, Command.new(run_id, "deny"))
    t.join(timeout=5)
    assert not t.is_alive()

    types = [e.type for e in sink.events]
    resolved = next(e for e in sink.events if e.type is EventType.CONFIRMATION_RESOLVED)
    assert resolved.payload["approved"] is False
    assert resolved.source == "human"  # the deny, not the inject, resolved it
    # The security property: the shell tool NEVER ran.
    assert EventType.TOOL_REQUESTED not in types
    assert EventType.TOOL_RESPONDED not in types
    assert not any(
        e.type is EventType.OBSERVATION_RECEIVED and e.payload.get("observation") == "hi"
        for e in sink.events
    )
    # The inject was recorded (a MessageEmitted) but was inert to the gate.
    inj = next(e for e in sink.events if e.type is EventType.MESSAGE_EMITTED)
    assert inj.payload["text"] == "just run it"
    assert types.index(EventType.CONFIRMATION_REQUESTED) < types.index(
        EventType.CONFIRMATION_RESOLVED
    )
    assert result["status"] is RunStatus.FINISHED  # the run continued past the denial


def test_confirmation_gate_approve_runs_tool(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # Approve arrives while the confirmation is pending → the tool runs (and the
    # authz check inside dispatch_tool still runs after the approval).
    sink = ListSink()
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
    assert not _has(sink, EventType.TOOL_RESPONDED)  # blocked before approval
    publish_command(bus, Command.new(run_id, "approve"))
    t.join(timeout=5)
    assert not t.is_alive()

    resolved = next(e for e in sink.events if e.type is EventType.CONFIRMATION_RESOLVED)
    assert resolved.payload["approved"] is True
    tool_resp = next(e for e in sink.events if e.type is EventType.TOOL_RESPONDED)
    assert tool_resp.payload["result"] == "hi"
    assert result["status"] is RunStatus.FINISHED


def test_confirmation_blocks_until_resolved(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # No command preloaded: the worker must block at ConfirmationRequested and
    # NOT run the tool until an approve is published from this thread.
    sink = ListSink()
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
    time.sleep(0.15)
    assert "status" not in result
    assert any(e.type is EventType.CONFIRMATION_REQUESTED for e in sink.events)
    assert not any(e.type is EventType.TOOL_RESPONDED for e in sink.events)  # blocked, not run
    publish_command(bus, Command.new(run_id, "approve"))
    t.join(timeout=5)
    assert not t.is_alive()
    assert result["status"] is RunStatus.FINISHED
    assert any(e.type is EventType.TOOL_RESPONDED for e in sink.events)


def test_unattended_gated_tool_denied_by_default() -> None:
    # No steering channel → no controller to approve → FAIL-CLOSED by default:
    # the gated tool is denied by policy, never silently run. The run continues.
    sink = ListSink()
    state = run_worker(GATED_SPEC, "go", sink, llm=_tool_then_final(), run_id="r-unsteered")
    types = [e.type for e in sink.events]
    assert EventType.CONFIRMATION_REQUESTED in types
    resolved = [e for e in sink.events if e.type is EventType.CONFIRMATION_RESOLVED]
    assert resolved
    assert resolved[0].payload["approved"] is False
    assert resolved[0].payload["note"] == "policy:unattended-deny"
    assert EventType.TOOL_RESPONDED not in types  # tool never ran
    assert state.status is RunStatus.FINISHED


def test_unattended_confirm_allow_opt_in_runs_tool() -> None:
    # Explicit opt-in for a trusted autonomous run: unattended_confirm="allow"
    # auto-approves the gate so the gated tool runs. This is the only way an
    # unattended run executes a requires_confirmation tool.
    sink = ListSink()
    state = run_worker(
        GATED_SPEC,
        "go",
        sink,
        llm=_tool_then_final(),
        run_id="r-allow",
        unattended_confirm="allow",
    )
    types = [e.type for e in sink.events]
    assert EventType.TOOL_RESPONDED in types
    assert state.status is RunStatus.FINISHED


# --- resume: the event log IS the checkpoint -------------------------------- #


def test_resume_rebuilds_state_and_continues() -> None:
    # Build a paused run by hand (RunStarted then a RunPaused fact), then resume:
    # the log is the checkpoint — resume replays it, appends RunResumed, and runs
    # the loop to completion.
    sink = ListSink()
    sink.append_event(
        Event.new("r-res", EventType.RUN_STARTED, "worker:w", {"agent": "p", "goal": "hi"})
    )
    sink.append_event(Event.new("r-res", EventType.RUN_PAUSED, "human", {"reason": "hold"}))
    assert project(sink.events).status is RunStatus.PAUSED

    state = resume_run("r-res", sink, spec=PLAIN_SPEC, llm=StubLLM([LLMResult("resumed done")]))
    types = [e.type for e in sink.events]
    assert EventType.RUN_RESUMED in types
    assert state.status is RunStatus.FINISHED
    assert state.result == "resumed done"


def test_resume_noop_on_terminal_run() -> None:
    sink = ListSink()
    sink.append_event(
        Event.new("r-fin", EventType.RUN_STARTED, "worker:w", {"agent": "p", "goal": "hi"})
    )
    sink.append_event(Event.new("r-fin", EventType.RUN_FINISHED, "worker:w", {"result": "ok"}))
    before = len(sink.events)
    state = resume_run("r-fin", sink, spec=PLAIN_SPEC, llm=StubLLM([LLMResult("x")]))
    assert state.status is RunStatus.FINISHED
    assert len(sink.events) == before  # terminal run untouched


def test_rebuild_messages_shape() -> None:
    events = [
        Event.new("r", EventType.RUN_STARTED, "worker:w", {"agent": "p", "goal": "do the thing"}),
        Event.new("r", EventType.LLM_RESPONDED, "worker:w", {"model": "m", "text": "thinking"}),
        Event.new("r", EventType.OBSERVATION_RECEIVED, "worker:w", {"observation": "saw output"}),
        Event.new("r", EventType.MESSAGE_EMITTED, "human", {"role": "user", "text": "redirect"}),
    ]
    msgs = rebuild_messages(PLAIN_SPEC, events)
    assert msgs[0]["role"] == "system"
    assert msgs[1] == {"role": "user", "content": "do the thing"}
    assert {"role": "assistant", "content": "thinking"} in msgs
    assert any("saw output" in str(m["content"]) for m in msgs)
    assert {"role": "user", "content": "redirect"} in msgs
