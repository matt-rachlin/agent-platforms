"""Slice-5 pluggability: versioned agent specs (register / resolve / swap), the
full 5-hook lifecycle firing through a real ``run_worker`` run, a PreToolUse
Block denying a tool end-to-end, skill registration/versioning/swap, and the
MCP version-skew shim (pinned RC vs kept fallback, malformed fails safe).

Everything runs offline (StubLLM + ListSink; hooks are real subprocesses).
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from loom import registry
from loom.events import EventType
from loom.hooks import HookEvent, HookRegistry, command_hook, rm_rf_hook
from loom.mcp_host import (
    PROTO_STATEFUL,
    PROTO_STATELESS,
    SUPPORTED_PROTOCOLS,
    ProtocolMode,
    negotiate_mode,
    parse_protocol_version,
    shim_protocol_version,
)
from loom.skills import Skill, SkillRegistry, render_l1
from loom.store import RunStatus
from loom.worker import (
    AgentSpec,
    ListSink,
    LLMResult,
    StubLLM,
    ToolCall,
    run_worker,
)

# --------------------------------------------------------------------------- #
# 1. Versioned agent specs
# --------------------------------------------------------------------------- #


def _spec(name: str, prompt: str) -> AgentSpec:
    return AgentSpec(name=name, system_prompt=prompt, tools=(), model_id="stub")


@pytest.fixture
def plug_name() -> Iterator[str]:
    name = "plug-test-agent"
    yield name
    with contextlib.suppress(KeyError):
        registry.unregister(name)


def test_register_versions_default_is_latest_registered(plug_name: str) -> None:
    registry.register(_spec(plug_name, "v1 prompt"), version="1")
    registry.register(_spec(plug_name, "v2 prompt"), version="2")
    assert registry.get(plug_name).system_prompt == "v2 prompt"
    assert registry.get(plug_name, version="1").system_prompt == "v1 prompt"
    assert registry.versions(plug_name) == ["1", "2"]


def test_swap_default_version_without_touching_runtime(plug_name: str) -> None:
    registry.register(_spec(plug_name, "v1 prompt"), version="1")
    registry.register(_spec(plug_name, "v2 prompt"), version="2")
    # The "runtime" is any subscriber calling the unchanged get(name) facade
    # (exactly what cli.py's `loom run` does). Swap the served version at the
    # registry; the subscriber's call shape never changes.
    registry.set_default(plug_name, "1")
    assert registry.get(plug_name).system_prompt == "v1 prompt"
    assert registry.resolve(plug_name).version == "1"
    assert registry.resolve(plug_name, "2").is_default is False


def test_register_without_default_does_not_steal_serving_slot(plug_name: str) -> None:
    registry.register(_spec(plug_name, "stable"), version="1")
    registry.register(_spec(plug_name, "canary"), version="2", default=False)
    assert registry.get(plug_name).system_prompt == "stable"
    assert registry.get(plug_name, version="2").system_prompt == "canary"


def test_unregister_default_repoints_to_highest_remaining(plug_name: str) -> None:
    registry.register(_spec(plug_name, "v1"), version="1")
    registry.register(_spec(plug_name, "v10"), version="10")
    registry.register(_spec(plug_name, "v2"), version="2")  # default now "2"
    registry.unregister(plug_name, version="2")
    assert registry.get(plug_name).system_prompt == "v10"  # numeric-aware: 10 > 1


def test_unknown_name_and_version_raise_keyerror(plug_name: str) -> None:
    with pytest.raises(KeyError, match="unknown agent spec"):
        registry.get("no-such-spec")
    registry.register(_spec(plug_name, "p"), version="1")
    with pytest.raises(KeyError, match="unknown version"):
        registry.get(plug_name, version="99")


def test_builtin_specs_still_resolvable_via_slice0_surface() -> None:
    # The original get/names/register contract survives the versioned upgrade.
    assert {"echo", "shell"} <= set(registry.names())
    assert registry.get("echo").model_id == "stub"
    assert registry.get("echo", version="1").name == "echo"
    assert registry.resolve("shell").is_default is True


def test_list_specs_reports_every_version(plug_name: str) -> None:
    registry.register(_spec(plug_name, "v1"), version="1")
    registry.register(_spec(plug_name, "v2"), version="2")
    rows = [r for r in registry.list_specs() if r.spec.name == plug_name]
    assert [(r.version, r.is_default) for r in rows] == [("1", False), ("2", True)]


# --- the CLI seam: register(app) mounts `loom registry ...`; cli.py untouched - #


def test_register_app_mounts_registry_cli(plug_name: str) -> None:
    registry.register(_spec(plug_name, "cli-visible"), version="3")
    app = typer.Typer()
    registry.register(app)  # the runtime's single opt-in call
    runner = CliRunner()

    listed = runner.invoke(app, ["registry", "list"])
    assert listed.exit_code == 0
    assert "echo@1" in listed.output
    assert f"{plug_name}@3" in listed.output

    shown = runner.invoke(app, ["registry", "show", plug_name])
    assert shown.exit_code == 0
    assert "version: 3 (default)" in shown.output

    missing = runner.invoke(app, ["registry", "show", "no-such-spec"])
    assert missing.exit_code == 1


# --------------------------------------------------------------------------- #
# 2. All five lifecycle hooks fire through run_worker; a Block denies a tool
# --------------------------------------------------------------------------- #

SHELL_SPEC = AgentSpec(
    name="plug-shell", system_prompt="test", tools=("shell_exec",), model_id="stub"
)


def _recorder_command(log: Path) -> tuple[str, ...]:
    """A real subprocess hook that appends the event name it saw to ``log``."""
    return (
        sys.executable,
        "-c",
        (
            "import sys, json; d = json.load(sys.stdin); "
            "open(sys.argv[1], 'a').write(d['hook_event_name'] + chr(10))"
        ),
        str(log),
    )


def _tool_then_final(command: str = "echo hi") -> StubLLM:
    return StubLLM(
        [
            LLMResult(
                content="",
                tool_calls=(ToolCall(id="c1", name="shell_exec", arguments={"command": command}),),
            ),
            LLMResult(content="all done"),
        ]
    )


def test_all_five_hooks_fire_at_the_right_points(tmp_path: Path) -> None:
    log = tmp_path / "fired.log"
    reg = HookRegistry()
    for event in HookEvent:
        reg.register(command_hook(event, _recorder_command(log), name=f"rec-{event.value}"))

    sink = ListSink()
    state = run_worker(
        SHELL_SPEC, "go", sink, llm=_tool_then_final(), hooks=reg, unattended_confirm="allow"
    )
    assert state.status is RunStatus.FINISHED

    fired = log.read_text(encoding="utf-8").split()
    # Each of the five fired exactly once for a one-tool run…
    assert sorted(fired) == sorted(e.value for e in HookEvent)
    # …and at the right point in the lifecycle.
    assert fired[0] == "SessionStart"
    assert fired[1] == "UserPromptSubmit"
    assert fired.index("PreToolUse") < fired.index("PostToolUse")
    assert fired[-1] == "Stop"


def test_pre_tool_use_block_cleanly_denies_the_tool() -> None:
    reg = HookRegistry()
    reg.register(rm_rf_hook())

    sink = ListSink()
    state = run_worker(
        SHELL_SPEC,
        "clean up",
        sink,
        llm=_tool_then_final("rm -rf /tmp/loom-plug"),
        hooks=reg,
        unattended_confirm="allow",
    )

    types = [e.type for e in sink.events]
    # The tool was never dispatched — no request/response/execution triad…
    assert EventType.TOOL_REQUESTED not in types
    assert EventType.TOOL_RESPONDED not in types
    assert EventType.ACTION_EXECUTED not in types
    # …the model saw the reason as the tool result…
    observed = next(e for e in sink.events if e.type is EventType.OBSERVATION_RECEIVED)
    assert "[blocked by hook block_rm_rf" in str(observed.payload["observation"])
    # …and the run continued to a clean finish (deny ≠ crash).
    assert state.status is RunStatus.FINISHED


def test_benign_tool_sails_through_the_same_hook_set() -> None:
    reg = HookRegistry()
    reg.register(rm_rf_hook())
    sink = ListSink()
    run_worker(
        SHELL_SPEC, "go", sink, llm=_tool_then_final(), hooks=reg, unattended_confirm="allow"
    )
    assert EventType.TOOL_REQUESTED in [e.type for e in sink.events]


# --------------------------------------------------------------------------- #
# 3. Skill registry — register / version / swap
# --------------------------------------------------------------------------- #


def _skill(name: str, version: str, description: str) -> Skill:
    return Skill(
        name=name,
        description=description,
        path=Path(f"/s/{name}/SKILL.md"),
        directory=Path(f"/s/{name}"),
        version=version,
    )


def test_skill_registers_and_swaps_versions() -> None:
    reg = SkillRegistry()
    reg.register(_skill("alpha", "1", "does alpha, v1"))
    reg.register(_skill("alpha", "2", "does alpha, v2"))
    assert reg.get("alpha").description == "does alpha, v2"
    assert reg.versions("alpha") == ["1", "2"]

    reg.set_default("alpha", "1")  # the swap: no runtime edit, same get() facade
    assert reg.get("alpha").description == "does alpha, v1"
    assert reg.get("alpha", version="2").description == "does alpha, v2"


def test_skill_registry_active_feeds_l1_with_default_versions_only() -> None:
    reg = SkillRegistry()
    reg.register(_skill("alpha", "1", "old alpha"))
    reg.register(_skill("alpha", "2", "new alpha"))
    reg.register(_skill("beta", "1", "does beta"))
    block = render_l1(reg.active())
    assert "new alpha" in block
    assert "old alpha" not in block
    assert "does beta" in block


def test_skill_discover_registers_frontmatter_versions(tmp_path: Path) -> None:
    d = tmp_path / "gamma"
    d.mkdir()
    (d / "SKILL.md").write_text(
        "---\nname: gamma\ndescription: does gamma\nversion: 3\n---\n\nbody\n",
        encoding="utf-8",
    )
    reg = SkillRegistry()
    found = reg.discover([tmp_path])
    assert [s.name for s in found] == ["gamma"]
    assert reg.get("gamma").version == "3"


def test_skill_unknown_lookups_raise_keyerror() -> None:
    reg = SkillRegistry()
    with pytest.raises(KeyError, match="unknown skill"):
        reg.get("nope")
    reg.register(_skill("alpha", "1", "d"))
    with pytest.raises(KeyError, match="unknown version"):
        reg.get("alpha", version="9")
    with pytest.raises(KeyError, match="unregistered version"):
        reg.set_default("alpha", "9")


# --------------------------------------------------------------------------- #
# 4. MCP version-skew shim — pinned RC, kept fallback, malformed fails safe
# --------------------------------------------------------------------------- #


def test_shim_picks_the_pinned_rc_for_a_modern_server() -> None:
    assert shim_protocol_version(PROTO_STATELESS) == PROTO_STATELESS
    assert shim_protocol_version("2026-09-01") == PROTO_STATELESS  # newer than the RC


def test_shim_falls_back_to_the_kept_older_version() -> None:
    assert shim_protocol_version(PROTO_STATEFUL) == PROTO_STATEFUL
    assert shim_protocol_version("2025-06-18") == PROTO_STATEFUL


def test_shim_always_answers_a_supported_protocol() -> None:
    for advertised in ("2026-07-28", "2027-01-01", "2024-11-05", "", "banana"):
        assert shim_protocol_version(advertised) in SUPPORTED_PROTOCOLS


def test_malformed_version_fails_safe_to_stateful() -> None:
    # Pre-hardening, lexicographic compare let "banana" sort above the RC and
    # select the modern shape; a garbage advertisement must fall back instead.
    for bad in ("", "banana", "v2", "2026-7-1", "2026-07-28-rc1"):
        assert parse_protocol_version(bad) is None
        assert negotiate_mode(bad) is ProtocolMode.STATEFUL
        assert shim_protocol_version(bad) == PROTO_STATEFUL


def test_prefer_stateful_still_forces_the_fallback() -> None:
    assert shim_protocol_version(PROTO_STATELESS, prefer=ProtocolMode.STATEFUL) == PROTO_STATEFUL
