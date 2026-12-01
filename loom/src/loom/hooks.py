"""Loom hooks — synchronous lifecycle interceptors (context-package §7).

A hook is an **external command** wired to a lifecycle event. When the event
fires the runtime spawns the command, writes a JSON event object on its stdin,
and reads a verdict back:

- **exit 2 → block.** The hook's *stderr* is the reason, surfaced to the model.
  This is the deterministic ADR-013-style enforcement seam: a ``PreToolUse``
  matcher on a destructive command → ``exit 2`` is the canonical shape (ship
  ``loom.hook_scripts.block_rm_rf`` as the example).
- **exit 0 → allow.** stdout *may* carry
  ``{"hookSpecificOutput": {"permissionDecision": "allow|deny|ask",
  "updatedInput": {...}}}``. ``deny`` blocks (same as exit 2); ``ask`` flags the
  call for the confirmation gate; ``updatedInput`` rewrites the tool arguments
  before dispatch. ``additionalContext`` (on ``SessionStart`` / ``UserPromptSubmit``)
  is merged into the system prompt / conversation.
- **any other exit → non-blocking error.** "Success silent, failure verbose":
  the stderr is captured but the loop proceeds (unless the hook opts into
  ``block_on_error`` — the fail-closed posture for a security-critical hook).

Five events ship first (context-package §7): ``PreToolUse`` (the load-bearing
block/modify one), ``PostToolUse``, ``UserPromptSubmit``, ``SessionStart``,
``Stop``. A :class:`HookRegistry` is a declarative ``event → matcher → command``
table; :meth:`HookRegistry.fire` runs the matching hooks in order and returns a
:class:`HookOutcome` (the possibly-rewritten payload + merged context), or raises
:class:`Block`.

MCP tools are *just tools* to the loop, so a ``PreToolUse`` matcher ``mcp__.*``
gates an MCP tool exactly as it gates a builtin one.

Pluggability (Slice 5): hooks are registered *at* the registry, never wired in
runtime code — programmatically via :meth:`HookRegistry.register` /
:meth:`HookRegistry.unregister`, or declaratively via :func:`load_hooks_config`
(a JSON file / ``$LOOM_HOOKS_CONFIG``), so adding a lifecycle subscriber never
requires editing the worker.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Events + verdicts
# --------------------------------------------------------------------------- #


class HookEvent(StrEnum):
    """The five lifecycle events the runtime intercepts (context-package §7)."""

    PRE_TOOL_USE = "PreToolUse"
    POST_TOOL_USE = "PostToolUse"
    USER_PROMPT_SUBMIT = "UserPromptSubmit"
    SESSION_START = "SessionStart"
    STOP = "Stop"


#: Events that carry a ``tool_name`` and are therefore matcher-filtered.
_TOOL_EVENTS: frozenset[HookEvent] = frozenset({HookEvent.PRE_TOOL_USE, HookEvent.POST_TOOL_USE})


class Block(Exception):
    """Raised when a hook vetoes a transition (exit 2, or ``permissionDecision``
    ``deny``). The worker turns a ``PreToolUse`` block into a tool *error result*
    fed back to the model — the call is never silently dropped (that hangs the
    model), the model just sees why it was blocked.
    """

    def __init__(self, reason: str, *, event: HookEvent, hook: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.event = event
        self.hook = hook


# --------------------------------------------------------------------------- #
# Declarative registry
# --------------------------------------------------------------------------- #

DEFAULT_HOOK_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class HookMatcher:
    """Match a tool name by glob (default) or regex.

    A ``None`` matcher (see :class:`HookDef`) matches everything — the shape for
    non-tool events (``SessionStart``/``Stop``/``UserPromptSubmit``).
    """

    pattern: str
    is_regex: bool = False

    def matches(self, tool_name: str) -> bool:
        if self.is_regex:
            return re.fullmatch(self.pattern, tool_name) is not None
        return fnmatch.fnmatchcase(tool_name, self.pattern)


@dataclass(frozen=True)
class HookDef:
    """One hook: an event, an argv command, an optional tool-name matcher.

    ``command`` is spawned per fire with the JSON event on stdin. ``matcher``
    filters ``PreToolUse``/``PostToolUse`` by tool name (ignored for non-tool
    events). ``block_on_error`` makes a crash/timeout fail *closed* (raise
    :class:`Block`) rather than the default non-blocking "log and proceed".
    """

    event: HookEvent
    command: tuple[str, ...]
    matcher: HookMatcher | None = None
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S
    name: str = ""
    block_on_error: bool = False

    def applies_to(self, tool_name: str | None) -> bool:
        """Whether this hook fires for ``tool_name`` (``None`` for non-tool events)."""
        if self.event not in _TOOL_EVENTS or self.matcher is None:
            return True
        return self.matcher.matches(tool_name or "")


@dataclass
class HookOutcome:
    """The result of firing all matching hooks for an event.

    ``payload`` is the (possibly ``updatedInput``-rewritten) event object;
    ``additional_context`` is the concatenation of any ``additionalContext`` the
    hooks returned (merged into the prompt by the worker); ``permission_decision``
    is ``"ask"`` if any hook asked the call be confirmation-gated, else ``None``
    (a ``deny`` never reaches here — it raises :class:`Block`).
    """

    payload: dict[str, Any]
    additional_context: str = ""
    permission_decision: str | None = None
    ran: int = 0


@dataclass
class HookRegistry:
    """A declarative ``event → matcher → command`` table (context-package §7).

    Register :class:`HookDef` entries; :meth:`fire` runs every matching hook for
    an event in registration order, threading the payload through each (so an
    ``updatedInput`` from one hook is visible to the next), and returns the
    :class:`HookOutcome`. The first blocking verdict raises :class:`Block`
    immediately (later hooks do not run).
    """

    hooks: list[HookDef] = field(default_factory=list)

    def register(self, hook: HookDef) -> None:
        self.hooks.append(hook)

    def unregister(self, name: str) -> int:
        """Remove every hook registered under ``name``; return how many went.

        A hook is addressable for removal only if it was registered with a
        non-empty ``name`` — ``unregister("")`` is a no-op (0), never a purge.
        """
        if not name:
            return 0
        before = len(self.hooks)
        self.hooks = [h for h in self.hooks if h.name != name]
        return before - len(self.hooks)

    def clear(self) -> None:
        """Drop every registered hook."""
        self.hooks.clear()

    def for_event(self, event: HookEvent, tool_name: str | None) -> list[HookDef]:
        """The registered hooks that match ``event`` (+ ``tool_name``), in order."""
        return [h for h in self.hooks if h.event is event and h.applies_to(tool_name)]

    def fire(self, event: HookEvent, payload: dict[str, Any]) -> HookOutcome:
        """Run every matching hook for ``event``; return the threaded outcome.

        ``payload`` should carry ``hook_event_name`` and (for tool events)
        ``tool_name`` + ``tool_input``. Raises :class:`Block` on the first exit-2
        / ``deny`` verdict. Non-blocking hook failures are swallowed unless the
        hook set ``block_on_error``.
        """
        tool_name = payload.get("tool_name")
        current = dict(payload)
        current.setdefault("hook_event_name", event.value)
        outcome = HookOutcome(payload=current)
        for hook in self.for_event(event, tool_name):
            outcome.ran += 1
            verdict = _run_hook(hook, outcome.payload)
            if verdict.blocked:
                raise Block(verdict.reason, event=event, hook=hook.name or _cmd_label(hook))
            if verdict.updated_input is not None:
                outcome.payload = {**outcome.payload, "tool_input": verdict.updated_input}
            if verdict.additional_context:
                outcome.additional_context = (
                    outcome.additional_context + "\n" + verdict.additional_context
                ).strip()
            if verdict.permission_decision == "ask":
                outcome.permission_decision = "ask"
        return outcome


# --------------------------------------------------------------------------- #
# Subprocess execution + verdict parsing
# --------------------------------------------------------------------------- #


@dataclass
class _Verdict:
    blocked: bool = False
    reason: str = ""
    updated_input: dict[str, Any] | None = None
    additional_context: str = ""
    permission_decision: str | None = None


def _cmd_label(hook: HookDef) -> str:
    return " ".join(hook.command)


def _run_hook(hook: HookDef, payload: dict[str, Any]) -> _Verdict:
    """Spawn one hook command, feed it the JSON payload, parse its verdict."""
    stdin = json.dumps(payload, default=str)
    try:
        proc = subprocess.run(  # noqa: S603 - argv is operator-declared, not model input
            list(hook.command),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=hook.timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _error_verdict(hook, f"hook timed out after {hook.timeout_s}s")
    except OSError as exc:
        return _error_verdict(hook, f"hook failed to launch: {exc}")

    if proc.returncode == 2:  # canonical block
        reason = proc.stderr.strip() or "blocked by hook (exit 2, no reason given)"
        return _Verdict(blocked=True, reason=reason)
    if proc.returncode != 0:  # non-blocking error, unless fail-closed
        return _error_verdict(hook, proc.stderr.strip() or f"hook exit {proc.returncode}")
    return _parse_allow_stdout(proc.stdout)


def _error_verdict(hook: HookDef, reason: str) -> _Verdict:
    if hook.block_on_error:
        return _Verdict(blocked=True, reason=reason)
    return _Verdict()  # non-blocking: proceed unchanged


def _parse_allow_stdout(stdout: str) -> _Verdict:
    """Parse an exit-0 hook's optional JSON verdict on stdout."""
    text = stdout.strip()
    if not text:
        return _Verdict()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return _Verdict()  # arbitrary stdout on success is informational, not a verdict
    if not isinstance(data, dict):
        return _Verdict()
    hso = data.get("hookSpecificOutput")
    hso = hso if isinstance(hso, dict) else {}
    decision = hso.get("permissionDecision") or data.get("permissionDecision")
    if decision == "deny":
        reason = str(hso.get("permissionDecisionReason") or data.get("reason") or "denied by hook")
        return _Verdict(blocked=True, reason=reason)
    updated = hso.get("updatedInput")
    if not isinstance(updated, dict):
        updated = None
    context = hso.get("additionalContext") or data.get("additionalContext") or ""
    return _Verdict(
        updated_input=updated,
        additional_context=str(context),
        permission_decision=decision if decision in {"allow", "ask"} else None,
    )


# --------------------------------------------------------------------------- #
# Payload builders — keep the JSON shapes consistent across the loop
# --------------------------------------------------------------------------- #


def pre_tool_use_payload(
    tool_name: str, tool_input: dict[str, Any], *, run_id: str
) -> dict[str, Any]:
    return {
        "hook_event_name": HookEvent.PRE_TOOL_USE.value,
        "run_id": run_id,
        "tool_name": tool_name,
        "tool_input": dict(tool_input),
    }


def post_tool_use_payload(
    tool_name: str, tool_input: dict[str, Any], tool_output: str, *, run_id: str
) -> dict[str, Any]:
    return {
        "hook_event_name": HookEvent.POST_TOOL_USE.value,
        "run_id": run_id,
        "tool_name": tool_name,
        "tool_input": dict(tool_input),
        "tool_output": tool_output,
    }


def user_prompt_submit_payload(prompt: str, *, run_id: str) -> dict[str, Any]:
    return {
        "hook_event_name": HookEvent.USER_PROMPT_SUBMIT.value,
        "run_id": run_id,
        "prompt": prompt,
    }


def session_start_payload(agent: str, *, run_id: str) -> dict[str, Any]:
    return {
        "hook_event_name": HookEvent.SESSION_START.value,
        "run_id": run_id,
        "agent": agent,
    }


def stop_payload(*, run_id: str, status: str) -> dict[str, Any]:
    return {
        "hook_event_name": HookEvent.STOP.value,
        "run_id": run_id,
        "status": status,
    }


# --------------------------------------------------------------------------- #
# Shipped example hook — the ADR-013 destructive-command block (context-pkg §7)
# --------------------------------------------------------------------------- #


def rm_rf_hook(
    *, matcher: HookMatcher | None = None, timeout_s: float = DEFAULT_HOOK_TIMEOUT_S
) -> HookDef:
    """A ``PreToolUse`` hook that blocks ``rm -rf`` (exit 2) — the canonical shape.

    Runs ``python -m loom.hook_scripts.block_rm_rf`` (a real external command per
    §7). Matches ``shell_exec`` by default; pass ``matcher`` to widen it.
    """
    return HookDef(
        event=HookEvent.PRE_TOOL_USE,
        command=(sys.executable, "-m", "loom.hook_scripts.block_rm_rf"),
        matcher=matcher if matcher is not None else HookMatcher("shell_exec"),
        timeout_s=timeout_s,
        name="block_rm_rf",
    )


def command_hook(
    event: HookEvent,
    command: Sequence[str],
    *,
    matcher: HookMatcher | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    name: str = "",
    block_on_error: bool = False,
) -> HookDef:
    """Convenience constructor for an external-command hook."""
    return HookDef(
        event=event,
        command=tuple(command),
        matcher=matcher,
        timeout_s=timeout_s,
        name=name,
        block_on_error=block_on_error,
    )


# --------------------------------------------------------------------------- #
# Declarative config — register a hook without touching the runtime
# --------------------------------------------------------------------------- #


def load_hooks_config(
    path: str | Path | None = None,
    *,
    env: dict[str, str] | None = None,
    registry: HookRegistry | None = None,
) -> HookRegistry:
    """Load hook defs from a JSON file (or ``$LOOM_HOOKS_CONFIG``) into a registry.

    The Slice-5 pluggability seam for hooks: an operator wires a new lifecycle
    subscriber by adding a config entry — no runtime edit. Shape::

        {"hooks": [{"event": "PreToolUse", "command": ["python", "-m", "x"],
                    "matcher": "shell_*", "regex": false, "timeoutS": 5.0,
                    "name": "block-x", "blockOnError": false}]}

    ``event`` must be one of the five :class:`HookEvent` values; ``command`` a
    non-empty argv list. ``matcher``/``regex`` are optional (omitted = match
    everything). Mirrors :func:`loom.mcp_host.load_mcp_config`: a missing file
    yields an empty registry and a malformed entry is skipped, never fatal.
    Pass ``registry`` to extend an existing one in place.
    """
    reg = registry if registry is not None else HookRegistry()
    environ = env if env is not None else dict(os.environ)
    resolved = Path(path) if path is not None else None
    if resolved is None:
        env_path = environ.get("LOOM_HOOKS_CONFIG")
        if env_path:
            resolved = Path(env_path)
    if resolved is None or not resolved.is_file():
        return reg
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return reg
    entries = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return reg
    for entry in entries:
        hook = _hook_from_config(entry)
        if hook is not None:
            reg.register(hook)
    return reg


def _hook_from_config(entry: Any) -> HookDef | None:
    """One config entry → :class:`HookDef`, or ``None`` when malformed."""
    if not isinstance(entry, dict):
        return None
    try:
        event = HookEvent(str(entry.get("event", "")))
    except ValueError:
        return None
    command = entry.get("command")
    if not isinstance(command, list) or not command:
        return None
    matcher: HookMatcher | None = None
    pattern = entry.get("matcher")
    if isinstance(pattern, str) and pattern:
        matcher = HookMatcher(pattern, is_regex=bool(entry.get("regex", False)))
    try:
        timeout_s = float(entry.get("timeoutS", DEFAULT_HOOK_TIMEOUT_S))
    except (TypeError, ValueError):
        timeout_s = DEFAULT_HOOK_TIMEOUT_S
    return HookDef(
        event=event,
        command=tuple(str(a) for a in command),
        matcher=matcher,
        timeout_s=timeout_s,
        name=str(entry.get("name", "")),
        block_on_error=bool(entry.get("blockOnError", False)),
    )
