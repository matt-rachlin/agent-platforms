"""Two hygiene ratchets around the lifecycle state machine.

Keep the existing "one path writes a terminal run state" scan closed.

``tests/test_run_terminal_participants.py::test_only_run_termination_may_write_a_terminal_run_state``
matches the attribute name ``update_run_state`` exactly. Adding
``try_update_run_state`` to the store therefore opened a hole in a guard that was
already accepted: a module could write ``RunState.FAILED`` through the new name
and the existing scan would not see it. This closes that hole for the new name.

This is a repo-hygiene scan over the source, not behavioural evidence for
anything. It proves no function works; it prevents one class of call site from
being added. The behavioural evidence for the transition machine itself is in
``tests/test_lifecycle_state_machine.py``.

The two scans should be merged into one that matches both names -- see the
cross-track note -- but merging means editing a file this change does not own,
and leaving the hole open until then is worse.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from punty.domain import TERMINAL_RUN_STATES

SRC = Path(__file__).resolve().parents[1] / "src" / "punty"

_TERMINAL_NAMES = {state.name for state in TERMINAL_RUN_STATES}
_ALLOWED = {"control/run_termination.py"}
_GUARDED_NAMES = {"update_run_state", "try_update_run_state"}

#: ``SqlStore`` validates every lifecycle transition it is asked for, but only
#: for writes that go *through* it. A module that spells its own
#: ``UPDATE tasks SET state=...`` bypasses the machine entirely, which is how a
#: thirty-first unguarded write would arrive.
_RAW_STATE_WRITE = re.compile(
    r"UPDATE\s+(runs|tasks|agent_instances)\s+SET\s+[^\"']*\bstate=", re.IGNORECASE
)

#: The store is where the guarded write is implemented, so it is allowed. The
#: native tool backend is a *known* bypass, recorded here so it is visible rather
#: than forgotten; the assertion is a subset check, so removing it keeps this
#: green.
_RAW_STATE_WRITE_ALLOWANCE = {
    "store/base.py",
    "execution/backends/native.py",
}


def test_no_module_writes_a_terminal_run_state_through_the_try_variant() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        if relative in _ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr not in _GUARDED_NAMES:
                continue
            for argument in node.args + [keyword.value for keyword in node.keywords]:
                if (
                    isinstance(argument, ast.Attribute)
                    and isinstance(argument.value, ast.Name)
                    and argument.value.id == "RunState"
                    and argument.attr in _TERMINAL_NAMES
                ):
                    offenders.append(
                        f"{relative}:{node.lineno} -> {func.attr}(RunState.{argument.attr})"
                    )

    assert offenders == [], (
        "terminal run states must be written through "
        "punty.control.run_termination.terminate_run, by either store method: "
        + "; ".join(offenders)
    )


def test_no_new_module_writes_a_lifecycle_state_in_raw_sql() -> None:
    """A hand-rolled UPDATE bypasses the transition machine completely."""
    offenders: dict[str, list[int]] = {}
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _RAW_STATE_WRITE.search(line):
                offenders.setdefault(relative, []).append(number)

    unexpected = {name: lines for name, lines in offenders.items()}
    for allowed in _RAW_STATE_WRITE_ALLOWANCE:
        unexpected.pop(allowed, None)
    assert unexpected == {}, (
        "these modules write a lifecycle state without the store's transition "
        f"guard: {unexpected}. Use store.update_*_state / try_update_*_state, "
        "which applies the transition table and the compare-and-set."
    )
