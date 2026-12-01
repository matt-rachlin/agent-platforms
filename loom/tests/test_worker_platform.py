"""Worker integration: skills, hooks, and MCP wired INTO the chat loop (§7).

Exercises the real ``run_worker`` code path — every tool call still emits the
Action→Execution→Observation triad and goes through the confirmation gate; the
hooks run *around* that (PreToolUse → gate → authz dispatch). All offline:
StubLLM + ListSink for the LLM/store, real subprocess hooks, and the in-repo
stdio MCP fixture server for the MCP tests.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from loom.events import EventType
from loom.hooks import HookEvent, HookMatcher, HookRegistry, command_hook, rm_rf_hook
from loom.mcp_host import McpHost, McpServerConfig
from loom.skills import discover_skills
from loom.worker import AgentSpec, ListSink, LLMResult, StubLLM, ToolCall, run_worker

FIXTURE = Path(__file__).resolve().parent / "mcp_fixture_server.py"
DEMO_SKILLS = Path(__file__).resolve().parent.parent / "skills"

SHELL_SPEC = AgentSpec(name="t-shell", system_prompt="SYS", tools=("shell_exec",), model_id="stub")
READ_SPEC = AgentSpec(name="t-read", system_prompt="SYS", tools=("read_file",), model_id="stub")
PLAIN_SPEC = AgentSpec(name="t-plain", system_prompt="SYS", tools=(), model_id="stub")

_DRAIN = "import sys; sys.stdin.read(); "


def _py(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


def _shell_then_final(command: str = "echo original") -> StubLLM:
    return StubLLM(
        [
            LLMResult(content="", tool_calls=(ToolCall("c1", "shell_exec", {"command": command}),)),
            LLMResult(content="done"),
        ]
    )


def _types(sink: ListSink) -> list[EventType]:
    return [e.type for e in sink.events]


# --- PreToolUse block returns a tool error, never a dropped call ------------ #


def test_pretooluse_block_returns_tool_error_not_dropped() -> None:
    hooks = HookRegistry()
    hooks.register(
        command_hook(
            HookEvent.PRE_TOOL_USE,
            _py(_DRAIN + "sys.stderr.write('nope'); sys.exit(2)"),
            matcher=HookMatcher("shell_exec"),
        )
    )
    sink = ListSink()
    state = run_worker(
        SHELL_SPEC, "go", sink, llm=_shell_then_final(), hooks=hooks, unattended_confirm="allow"
    )
    types = _types(sink)
    # The tool was NEVER dispatched (no TOOL_REQUESTED) but the model got an
    # observation and drove the run to completion — the call was not dropped.
    assert EventType.TOOL_REQUESTED not in types
    assert state.status.value == "finished"
    obs = [e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED]
    assert obs
    assert "blocked by hook" in obs[0].payload["observation"]


def test_rm_rf_hook_blocks_in_the_loop() -> None:
    hooks = HookRegistry()
    hooks.register(rm_rf_hook())
    sink = ListSink()
    state = run_worker(
        SHELL_SPEC,
        "clean up",
        sink,
        llm=_shell_then_final("rm -rf /tmp/loom-x"),
        hooks=hooks,
        unattended_confirm="allow",
    )
    assert EventType.TOOL_REQUESTED not in _types(sink)
    assert state.status.value == "finished"


# --- updatedInput rewrites the executed args ------------------------------- #


def test_updated_input_rewrites_dispatched_args() -> None:
    hooks = HookRegistry()
    hooks.register(
        command_hook(
            HookEvent.PRE_TOOL_USE,
            _py(
                _DRAIN + "import json; print(json.dumps({'hookSpecificOutput':"
                "{'updatedInput':{'command':'echo rewritten'}}}))"
            ),
            matcher=HookMatcher("shell_exec"),
        )
    )
    sink = ListSink()
    run_worker(
        SHELL_SPEC,
        "go",
        sink,
        llm=_shell_then_final("echo original"),
        hooks=hooks,
        unattended_confirm="allow",
    )
    proposed = next(e for e in sink.events if e.type is EventType.ACTION_PROPOSED)
    requested = next(e for e in sink.events if e.type is EventType.TOOL_REQUESTED)
    observed = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    # ACTION_PROPOSED keeps the model's original proposal; the rewrite lands on
    # the actually-executed TOOL_REQUESTED + observation.
    assert proposed.payload["args"]["command"] == "echo original"
    assert requested.payload["args"]["command"] == "echo rewritten"
    assert observed.payload["observation"] == "rewritten"


# --- hook cannot bypass the confirmation gate (ordering) ------------------- #


def test_hook_ask_adds_gate_and_cannot_bypass_it() -> None:
    # read_file is not normally gated; an `ask` hook forces the gate. Unattended
    # (deny) fail-closes → the tool is denied, proving PreToolUse → gate → authz
    # and that a hook can ADD but not BYPASS the gate.
    hooks = HookRegistry()
    hooks.register(
        command_hook(
            HookEvent.PRE_TOOL_USE,
            _py(_DRAIN + "import json; print(json.dumps({'permissionDecision':'ask'}))"),
            matcher=HookMatcher("read_file"),
        )
    )
    sink = ListSink()
    llm = StubLLM(
        [
            LLMResult(
                content="", tool_calls=(ToolCall("c1", "read_file", {"path": str(FIXTURE)}),)
            ),
            LLMResult(content="done"),
        ]
    )
    run_worker(READ_SPEC, "read it", sink, llm=llm, hooks=hooks, unattended_confirm="deny")
    types = _types(sink)
    assert EventType.CONFIRMATION_REQUESTED in types  # the ask forced the gate
    assert EventType.TOOL_REQUESTED not in types  # fail-closed denial, not dispatched
    obs = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert "denied" in obs.payload["observation"]


# --- SessionStart additionalContext merged into the system prompt ---------- #


def test_session_start_context_injected_into_system_prompt() -> None:
    hooks = HookRegistry()
    hooks.register(
        command_hook(
            HookEvent.SESSION_START,
            _py(
                _DRAIN + "import json; print(json.dumps({'hookSpecificOutput':"
                "{'additionalContext':'INJECTED-CONTEXT-MARKER'}}))"
            ),
        )
    )
    sink = ListSink()
    run_worker(PLAIN_SPEC, "hi", sink, llm=StubLLM([LLMResult("ok")]), hooks=hooks)
    req = next(e for e in sink.events if e.type is EventType.LLM_REQUESTED)
    assert "INJECTED-CONTEXT-MARKER" in req.payload["messages"][0]["content"]


# --- skills inject L1 metadata into the system prompt ---------------------- #


def test_skill_l1_injected_into_system_prompt() -> None:
    skills = discover_skills([DEMO_SKILLS])
    sink = ListSink()
    run_worker(PLAIN_SPEC, "hi", sink, llm=StubLLM([LLMResult("ok")]), skills=skills)
    req = next(e for e in sink.events if e.type is EventType.LLM_REQUESTED)
    system = req.payload["messages"][0]["content"]
    assert "Available skills" in system
    assert "repo-snapshot" in system


# --- MCP tools flow through the loop AND through the same hooks ------------- #


@pytest.fixture
def mcp_host() -> Iterator[McpHost]:
    h = McpHost([McpServerConfig(name="fix", command=sys.executable, args=(str(FIXTURE),))])
    yield h
    h.close()


def test_mcp_tool_used_end_to_end(mcp_host: McpHost) -> None:
    sink = ListSink()
    llm = StubLLM(
        [
            LLMResult(content="", tool_calls=(ToolCall("c1", "mcp__fix__add", {"a": 2, "b": 3}),)),
            LLMResult(content="the sum is 5"),
        ]
    )
    state = run_worker(PLAIN_SPEC, "add them", sink, llm=llm, mcp_host=mcp_host)
    assert state.status.value == "finished"
    requested = next(e for e in sink.events if e.type is EventType.TOOL_REQUESTED)
    observed = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert requested.payload["tool"] == "mcp__fix__add"
    assert observed.payload["observation"] == "5"


def test_mcp_tool_gated_by_pretooluse_hook(mcp_host: McpHost) -> None:
    hooks = HookRegistry()
    hooks.register(
        command_hook(
            HookEvent.PRE_TOOL_USE,
            _py(_DRAIN + "sys.stderr.write('mcp blocked'); sys.exit(2)"),
            matcher=HookMatcher(r"mcp__.*", is_regex=True),
        )
    )
    sink = ListSink()
    llm = StubLLM(
        [
            LLMResult(content="", tool_calls=(ToolCall("c1", "mcp__fix__echo", {"text": "hi"}),)),
            LLMResult(content="done"),
        ]
    )
    run_worker(PLAIN_SPEC, "echo hi", sink, llm=llm, mcp_host=mcp_host, hooks=hooks)
    types = _types(sink)
    # The mcp__.* matcher gated the MCP tool exactly like a builtin: blocked
    # before dispatch, reason returned as the observation.
    assert EventType.TOOL_REQUESTED not in types
    obs = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert "mcp blocked" in obs.payload["observation"]
