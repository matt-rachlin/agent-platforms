"""PreToolUse hook: block destructive ``rm -rf`` shell commands (exit 2).

The canonical ADR-013 deterministic-enforcement shape (context-package §7): read
the JSON hook event on stdin, inspect the proposed ``tool_input.command``, and if
it is a recursive-force ``rm``, write the reason to stderr and ``exit 2`` (block).
Anything else exits 0 (allow). "Success silent, failure verbose."

Run standalone::

    echo '{"tool_input":{"command":"rm -rf /"}}' | python -m loom.hook_scripts.block_rm_rf
"""

from __future__ import annotations

import json
import re
import sys

#: ``rm`` invoked with recursive + force flags, in either order, combined or
#: split (``-rf`` / ``-fr`` / ``-r -f`` / ``--recursive --force``).
_RM = re.compile(r"\brm\b")
_RECURSIVE = re.compile(
    r"(-[a-eg-z]*r[a-z]*f|-[a-eg-z]*f[a-z]*r|--recursive|--force)", re.IGNORECASE
)


def is_destructive(command: str) -> bool:
    """True if ``command`` is a recursive-force ``rm`` (the blocked shape)."""
    if not _RM.search(command):
        return False
    flags = " ".join(tok for tok in command.split() if tok.startswith("-"))
    has_r = bool(re.search(r"-[a-z]*r", flags, re.IGNORECASE)) or "--recursive" in command
    has_f = bool(re.search(r"-[a-z]*f", flags, re.IGNORECASE)) or "--force" in command
    return has_r and has_f


def main() -> int:
    raw = sys.stdin.read()
    try:
        event = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return 0  # can't parse → don't block; a malformed event is not a veto
    command = str((event.get("tool_input") or {}).get("command", ""))
    if is_destructive(command):
        sys.stderr.write(
            "Blocked by loom policy: recursive-force `rm -rf` is destructive and "
            "not permitted. Use a scoped delete or ask a human to confirm."
        )
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main())
