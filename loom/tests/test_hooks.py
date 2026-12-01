"""Hooks: matcher matching, exit-2 block, updatedInput rewrite, deny/ask,
additionalContext merge, per-hook timeout, and the shipped rm -rf example.

Every hook is a real external command (``python -c ...`` inline scripts or the
shipped ``loom.hook_scripts.block_rm_rf`` module) — the §7 stdin-JSON /
exit-code contract exercised end-to-end, no mocking of the subprocess boundary.
"""

from __future__ import annotations

import json as _json
import sys
from pathlib import Path

import pytest

from loom.hook_scripts.block_rm_rf import is_destructive
from loom.hooks import (
    Block,
    HookEvent,
    HookMatcher,
    HookRegistry,
    command_hook,
    load_hooks_config,
    post_tool_use_payload,
    pre_tool_use_payload,
    rm_rf_hook,
    session_start_payload,
)


def _py(code: str) -> tuple[str, ...]:
    """An inline-python hook command."""
    return (sys.executable, "-c", code)


# stdin-reading hooks (they consume the JSON payload the runtime writes).
_DRAIN = "import sys; sys.stdin.read(); "

BLOCK_HOOK = _py(_DRAIN + "sys.stderr.write('blocked: nope'); sys.exit(2)")
ALLOW_HOOK = _py(_DRAIN + "sys.exit(0)")
DENY_HOOK = _py(
    _DRAIN
    + "import json; print(json.dumps({'hookSpecificOutput':"
    + "{'permissionDecision':'deny','permissionDecisionReason':'policy says no'}}))"
)
ASK_HOOK = _py(
    _DRAIN + "import json; print(json.dumps({'hookSpecificOutput':{'permissionDecision':'ask'}}))"
)
REWRITE_HOOK = _py(
    _DRAIN
    + "import json; print(json.dumps({'hookSpecificOutput':"
    + "{'updatedInput':{'command':'echo rewritten'}}}))"
)
CONTEXT_HOOK = _py(
    _DRAIN
    + "import json; print(json.dumps({'hookSpecificOutput':"
    + "{'additionalContext':'remember to be careful'}}))"
)
SLOW_HOOK = _py("import time; time.sleep(5)")
CRASH_HOOK = _py(_DRAIN + "sys.stderr.write('boom'); sys.exit(1)")


# --- matcher --------------------------------------------------------------- #


def test_matcher_glob() -> None:
    assert HookMatcher("shell_*").matches("shell_exec")
    assert not HookMatcher("shell_*").matches("read_file")


def test_matcher_regex() -> None:
    m = HookMatcher(r"mcp__.*", is_regex=True)
    assert m.matches("mcp__fix__echo")
    assert not m.matches("shell_exec")


# --- exit-2 block ---------------------------------------------------------- #


def test_pre_tool_use_exit2_blocks_with_stderr_reason() -> None:
    reg = HookRegistry()
    reg.register(
        command_hook(HookEvent.PRE_TOOL_USE, BLOCK_HOOK, matcher=HookMatcher("shell_exec"))
    )
    with pytest.raises(Block) as ei:
        reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert "blocked: nope" in ei.value.reason
    assert ei.value.event is HookEvent.PRE_TOOL_USE


def test_non_matching_hook_does_not_fire() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, BLOCK_HOOK, matcher=HookMatcher("read_file")))
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert out.ran == 0  # matcher excluded it — no block


# --- verdict variants ------------------------------------------------------ #


def test_permission_deny_blocks() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, DENY_HOOK))
    with pytest.raises(Block) as ei:
        reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert "policy says no" in ei.value.reason


def test_permission_ask_sets_flag() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, ASK_HOOK))
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert out.permission_decision == "ask"


def test_updated_input_rewrites_args() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, REWRITE_HOOK))
    out = reg.fire(
        HookEvent.PRE_TOOL_USE,
        pre_tool_use_payload("shell_exec", {"command": "echo original"}, run_id="r"),
    )
    assert out.payload["tool_input"] == {"command": "echo rewritten"}


def test_additional_context_merged() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.SESSION_START, CONTEXT_HOOK))
    out = reg.fire(HookEvent.SESSION_START, session_start_payload("agent", run_id="r"))
    assert "be careful" in out.additional_context


def test_non_zero_exit_is_non_blocking_by_default() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, CRASH_HOOK))
    # exit 1 (not 2) is a non-blocking error: the loop proceeds, payload intact.
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert out.ran == 1
    assert out.permission_decision is None


def test_crash_fails_closed_when_opted_in() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, CRASH_HOOK, block_on_error=True))
    with pytest.raises(Block):
        reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))


# --- timeout --------------------------------------------------------------- #


def test_per_hook_timeout_does_not_hang_and_is_non_blocking() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, SLOW_HOOK, timeout_s=0.2))
    # Must return promptly (timeout enforced) and, being a non-blocking error,
    # not block the call.
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert out.ran == 1


def test_timeout_fails_closed_when_opted_in() -> None:
    reg = HookRegistry()
    reg.register(
        command_hook(HookEvent.PRE_TOOL_USE, SLOW_HOOK, timeout_s=0.2, block_on_error=True)
    )
    with pytest.raises(Block):
        reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))


# --- the shipped rm -rf example -------------------------------------------- #


@pytest.mark.parametrize(
    "command",
    ["rm -rf /", "rm -rf ~/data", "rm -fr .", "rm --recursive --force /tmp/x", "sudo rm -rf /var"],
)
def test_rm_rf_detected(command: str) -> None:
    assert is_destructive(command)


@pytest.mark.parametrize(
    "command",
    ["rm file.txt", "rm -i note", "ls -rf", "rmdir empty", "git rm --cached f"],
)
def test_non_destructive_not_detected(command: str) -> None:
    assert not is_destructive(command)


def test_rm_rf_example_hook_blocks() -> None:
    reg = HookRegistry()
    reg.register(rm_rf_hook())
    with pytest.raises(Block) as ei:
        reg.fire(
            HookEvent.PRE_TOOL_USE,
            pre_tool_use_payload("shell_exec", {"command": "rm -rf /tmp/loom"}, run_id="r"),
        )
    assert "rm -rf" in ei.value.reason
    # A safe command sails through the same hook.
    out = reg.fire(
        HookEvent.PRE_TOOL_USE,
        pre_tool_use_payload("shell_exec", {"command": "echo hi"}, run_id="r"),
    )
    assert out.ran == 1


def test_post_tool_use_matcher_filters_by_tool() -> None:
    reg = HookRegistry()
    reg.register(
        command_hook(HookEvent.POST_TOOL_USE, ALLOW_HOOK, matcher=HookMatcher("shell_exec"))
    )
    fired = reg.fire(
        HookEvent.POST_TOOL_USE, post_tool_use_payload("shell_exec", {}, "out", run_id="r")
    )
    assert fired.ran == 1
    skipped = reg.fire(
        HookEvent.POST_TOOL_USE, post_tool_use_payload("read_file", {}, "out", run_id="r")
    )
    assert skipped.ran == 0


# --- registry pluggability (Slice 5) ---------------------------------------- #


def test_unregister_removes_named_hooks_only() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, BLOCK_HOOK, name="blocker"))
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, ALLOW_HOOK))  # unnamed
    assert reg.unregister("blocker") == 1
    assert reg.unregister("") == 0  # unnamed hooks are not purgeable by ""
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert out.ran == 1  # the blocker is gone; the allow hook survived


def test_clear_drops_everything() -> None:
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, BLOCK_HOOK))
    reg.clear()
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    assert out.ran == 0


def test_load_hooks_config_registers_working_hooks(tmp_path: Path) -> None:
    cfg = tmp_path / "hooks.json"
    cfg.write_text(
        _json.dumps(
            {
                "hooks": [
                    {
                        "event": "PreToolUse",
                        "command": list(BLOCK_HOOK),
                        "matcher": "shell_*",
                        "name": "cfg-block",
                    },
                    {"event": "NotAnEvent", "command": ["x"]},  # malformed: skipped
                    {"event": "Stop", "command": []},  # malformed: empty argv
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = load_hooks_config(cfg)
    assert [h.name for h in reg.hooks] == ["cfg-block"]
    with pytest.raises(Block):
        reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("shell_exec", {}, run_id="r"))
    # The matcher survived the round-trip: a non-matching tool is untouched.
    out = reg.fire(HookEvent.PRE_TOOL_USE, pre_tool_use_payload("read_file", {}, run_id="r"))
    assert out.ran == 0


def test_load_hooks_config_missing_file_is_empty_registry() -> None:
    reg = load_hooks_config(Path("/nonexistent/hooks.json"))
    assert reg.hooks == []


def test_load_hooks_config_from_env(tmp_path: Path) -> None:
    cfg = tmp_path / "hooks.json"
    cfg.write_text(
        _json.dumps({"hooks": [{"event": "Stop", "command": list(ALLOW_HOOK), "name": "s"}]}),
        encoding="utf-8",
    )
    reg = load_hooks_config(env={"LOOM_HOOKS_CONFIG": str(cfg)})
    assert [h.name for h in reg.hooks] == ["s"]


def test_hooks_thread_in_registration_order() -> None:
    # First hook rewrites the args; the second reads the (already-rewritten)
    # payload from stdin and blocks iff it sees the rewrite — proving the payload
    # threads through hooks in order.
    check = _py(
        "import sys, json; d = json.load(sys.stdin); "
        "sys.exit(2 if d['tool_input'].get('command') == 'echo rewritten' else 0)"
    )
    reg = HookRegistry()
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, REWRITE_HOOK))
    reg.register(command_hook(HookEvent.PRE_TOOL_USE, check))
    with pytest.raises(Block):
        reg.fire(
            HookEvent.PRE_TOOL_USE,
            pre_tool_use_payload("shell_exec", {"command": "echo original"}, run_id="r"),
        )
