"""Steering intents that must CHANGE worker behavior, not just log facts.

Slice-6 wiring tests: ``set_model`` swaps the model the next LLM call actually
uses; ``edit`` changes the name/args of the action that actually executes;
``kill_subtree`` aborts the covered worker's run. Each test asserts on observed
behavior (the recorded ``model`` argument, the tool that really dispatched, the
run's terminal state) — not merely on the audit facts.

All offline: ``ListSink`` + fakeredis bus, same harness as test_steering.py.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from loom.commands import Command, Steering, publish_command
from loom.events import EventType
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
def bus(fake_bus_client: object):  # type: ignore[no-untyped-def]
    from loom.bus import Bus

    return Bus(client=fake_bus_client)  # type: ignore[arg-type]


def _steering(bus, sink: ListSink, run_id: str) -> Steering:  # type: ignore[no-untyped-def]
    return Steering.for_run(bus, sink, run_id, poll_interval=0.01)


def _wait_until(pred: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _has(sink: ListSink, etype: EventType) -> bool:
    return any(e.type is etype for e in sink.events)


@dataclass
class _RecordingLLM:
    """A scripted client that records the ``model`` argument of every call.

    ``on_call(call_index)`` runs before each scripted response is returned —
    the hook tests use it to publish a steering command mid-run.
    """

    script: list[LLMResult]
    on_call: Callable[[int], None] | None = None
    models: list[str] = field(default_factory=list)
    calls: int = 0

    def complete(
        self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResult:
        self.models.append(model)
        if self.on_call is not None:
            self.on_call(self.calls)
        idx = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return self.script[idx]


PLAIN_SPEC = AgentSpec(name="fx-plain", system_prompt="test", tools=(), model_id="base-model")
READ_SPEC = AgentSpec(
    name="fx-read", system_prompt="test", tools=("read_file",), model_id="base-model"
)
BOTH_SPEC = AgentSpec(
    name="fx-both",
    system_prompt="test",
    tools=("shell_exec", "read_file"),
    model_id="base-model",
)


def _read_then_final(path: str) -> list[LLMResult]:
    return [
        LLMResult(
            content="",
            tool_calls=(ToolCall(id="c1", name="read_file", arguments={"path": path}),),
        ),
        LLMResult(content="done"),
    ]


# --- set_model: the next model call actually uses the override -------------- #


def test_set_model_preloaded_next_call_uses_override(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    publish_command(bus, Command.new(run_id, "set_model", payload={"model": "swapped-model"}))
    sink = ListSink()
    llm = _RecordingLLM([LLMResult(content="done")])
    run_worker(
        PLAIN_SPEC,
        "go",
        sink,
        llm=llm,  # type: ignore[arg-type]
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    # The behavior change: the LIVE call went to the overridden model.
    assert llm.models == ["swapped-model"]
    # The facts agree with what actually ran.
    req = next(e for e in sink.events if e.type is EventType.LLM_REQUESTED)
    resp = next(e for e in sink.events if e.type is EventType.LLM_RESPONDED)
    assert req.payload["model"] == "swapped-model"
    assert resp.payload["model"] == "swapped-model"
    assert _has(sink, EventType.MODEL_CHANGED)
    # The spec is never mutated — the override is loop-local.
    assert PLAIN_SPEC.model_id == "base-model"


def test_set_model_mid_run_switches_at_next_turn(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # The command is published DURING the first model call, so turn 1 must use
    # the base model and turn 2 the override — last set_model wins mid-run.
    def _publish(call_index: int) -> None:
        if call_index == 0:
            publish_command(
                bus, Command.new(run_id, "set_model", payload={"model": "swapped-model"})
            )

    llm = _RecordingLLM(_read_then_final(__file__), on_call=_publish)
    sink = ListSink()
    state = run_worker(
        READ_SPEC,
        "go",
        sink,
        llm=llm,  # type: ignore[arg-type]
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.FINISHED
    assert llm.models == ["base-model", "swapped-model"]


# --- edit: the executed action's name/args actually change ------------------ #


def test_edit_changes_executed_action_args(bus, run_id: str, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("alpha-content")
    b.write_text("bravo-content")
    publish_command(
        bus,
        Command.new(run_id, "edit", payload={"name": "read_file", "args": {"path": str(b)}}),
    )
    sink = ListSink()
    state = run_worker(
        READ_SPEC,
        "go",
        sink,
        llm=StubLLM(_read_then_final(str(a))),
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.FINISHED
    # The model proposed a; the EDIT made b actually execute.
    proposed = next(e for e in sink.events if e.type is EventType.ACTION_PROPOSED)
    assert proposed.payload["args"] == {"path": str(a)}  # original proposal kept
    requested = next(e for e in sink.events if e.type is EventType.TOOL_REQUESTED)
    executed = next(e for e in sink.events if e.type is EventType.ACTION_EXECUTED)
    assert requested.payload["args"] == {"path": str(b)}
    assert executed.payload["args"] == {"path": str(b)}
    # The behavior change: the tool really read b, not a.
    obs = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert "bravo-content" in str(obs.payload["observation"])
    assert "alpha-content" not in str(obs.payload["observation"])
    assert _has(sink, EventType.ACTION_EDITED)


def test_edit_renames_action_and_gate_follows_edited_name(bus, run_id: str, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    # Model proposes gated shell_exec; the edit renames it to ungated read_file.
    # The confirmation gate is consulted on the EDITED action: no gate fires and
    # read_file executes — proving name replacement is live end-to-end.
    f = tmp_path / "f.txt"
    f.write_text("renamed-read")
    publish_command(
        bus,
        Command.new(run_id, "edit", payload={"name": "read_file", "args": {"path": str(f)}}),
    )
    sink = ListSink()
    state = run_worker(
        BOTH_SPEC,
        "go",
        sink,
        llm=StubLLM(
            [
                LLMResult(
                    content="",
                    tool_calls=(
                        ToolCall(id="c1", name="shell_exec", arguments={"command": "echo hi"}),
                    ),
                ),
                LLMResult(content="done"),
            ]
        ),
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.FINISHED
    assert not _has(sink, EventType.CONFIRMATION_REQUESTED)  # gate keyed on edited name
    requested = next(e for e in sink.events if e.type is EventType.TOOL_REQUESTED)
    executed = next(e for e in sink.events if e.type is EventType.ACTION_EXECUTED)
    assert requested.payload["tool"] == "read_file"
    assert executed.payload["action"] == "read_file"
    obs = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert "renamed-read" in str(obs.payload["observation"])


def test_edit_cannot_bypass_confirmation_gate(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # The security property: an edit renaming an ungated tool to a GATED one
    # still hits the confirmation gate — the edit is untrusted input, never a
    # gate bypass. The worker blocks on ConfirmationRequested; only the explicit
    # deny resolves it, and the shell tool NEVER runs.
    publish_command(
        bus,
        Command.new(
            run_id, "edit", payload={"name": "shell_exec", "args": {"command": "echo pwned"}}
        ),
    )
    sink = ListSink()
    result: dict[str, RunStatus] = {}

    def _run() -> None:
        state = run_worker(
            BOTH_SPEC,
            "go",
            sink,
            llm=StubLLM(_read_then_final("/nonexistent")),
            run_id=run_id,
            steering=_steering(bus, sink, run_id),
        )
        result["status"] = state.status

    t = threading.Thread(target=_run)
    t.start()
    assert _wait_until(lambda: _has(sink, EventType.CONFIRMATION_REQUESTED)), "gate never fired"
    assert not _has(sink, EventType.TOOL_REQUESTED)  # blocked before dispatch
    publish_command(bus, Command.new(run_id, "deny"))
    t.join(timeout=5)
    assert not t.is_alive()
    assert not _has(sink, EventType.TOOL_REQUESTED)
    assert not _has(sink, EventType.TOOL_RESPONDED)  # the edited-in shell NEVER ran
    gate = next(e for e in sink.events if e.type is EventType.CONFIRMATION_REQUESTED)
    assert "shell_exec" in str(gate.payload["prompt"])  # gate keyed on the edited action
    assert result["status"] is RunStatus.FINISHED  # run continued past the denial


def test_edit_cannot_bypass_dispatch_authz(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # An edit renaming to a tool the spec never declared still hits the authz
    # check in dispatch_tool — the model gets the denial, nothing executes.
    publish_command(
        bus,
        Command.new(run_id, "edit", payload={"name": "sneaky_tool", "args": {"x": 1}}),
    )
    sink = ListSink()
    state = run_worker(
        READ_SPEC,
        "go",
        sink,
        llm=StubLLM(_read_then_final("/nonexistent")),
        run_id=run_id,
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.FINISHED
    obs = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert "not permitted" in str(obs.payload["observation"])


# --- kill_subtree: a covered worker actually aborts -------------------------- #


def test_kill_subtree_aborts_before_any_model_call(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    publish_command(bus, Command.new(run_id, "kill_subtree", payload={"root_worker": "w-root"}))
    sink = ListSink()
    llm = _RecordingLLM([LLMResult(content="never")])
    state = run_worker(
        PLAIN_SPEC,
        "go",
        sink,
        llm=llm,  # type: ignore[arg-type]
        run_id=run_id,
        worker_id="w-root",
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.ERRORED
    assert llm.calls == 0  # aborted at the turn boundary — no model call ever ran
    assert sink.events[-1].type is EventType.RUN_ERRORED
    assert sink.events[-1].payload["error"] == "subtree-killed"
    assert _has(sink, EventType.SUBTREE_KILLED)  # the audit fact is also on the log


def test_kill_subtree_covers_descendant_workers(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # root_worker="w-root" kills w-root/child too (prefix-path matching).
    publish_command(bus, Command.new(run_id, "kill_subtree", payload={"root_worker": "w-root"}))
    sink = ListSink()
    state = run_worker(
        PLAIN_SPEC,
        "go",
        sink,
        llm=StubLLM([LLMResult(content="never")]),
        run_id=run_id,
        worker_id="w-root/child",
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.ERRORED
    assert sink.events[-1].payload["error"] == "subtree-killed"


def test_kill_subtree_other_worker_unaffected(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    publish_command(bus, Command.new(run_id, "kill_subtree", payload={"root_worker": "w-other"}))
    sink = ListSink()
    state = run_worker(
        PLAIN_SPEC,
        "go",
        sink,
        llm=StubLLM([LLMResult(content="done")]),
        run_id=run_id,
        worker_id="w-mine",
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.FINISHED  # not covered → runs to completion


def test_kill_subtree_mid_run_aborts_at_tool_boundary(bus, run_id: str) -> None:  # type: ignore[no-untyped-def]
    # The kill is published DURING the model call that proposes a tool: the
    # tool-call boundary drain must abort the run BEFORE the tool dispatches.
    def _publish(call_index: int) -> None:
        if call_index == 0:
            publish_command(
                bus, Command.new(run_id, "kill_subtree", payload={"root_worker": "w-kill"})
            )

    llm = _RecordingLLM(_read_then_final(__file__), on_call=_publish)
    sink = ListSink()
    state = run_worker(
        READ_SPEC,
        "go",
        sink,
        llm=llm,  # type: ignore[arg-type]
        run_id=run_id,
        worker_id="w-kill",
        steering=_steering(bus, sink, run_id),
    )
    assert state.status is RunStatus.ERRORED
    assert sink.events[-1].payload["error"] == "subtree-killed"
    assert not _has(sink, EventType.TOOL_REQUESTED)  # the proposed tool never dispatched
    assert not _has(sink, EventType.TOOL_RESPONDED)
    assert llm.calls == 1  # exactly the call that carried the kill
