"""Behavioural tests for `scripts/release-gate.sh`'s static-analysis block.

`release-gate.sh` cannot be run end-to-end in a test: `--full` aside, even the
portable mode requires `cargo`, a real `npm` workspace install, and a full
`cargo build --release` (see the script), none of which belong in this suite's
runtime budget. What *is* tested here, and what actually matters for this fix:
does the exact `ruff format --check` / `check_offload_boundary.py` line, taken
verbatim from the real file (never retyped by hand -- retyping would test a
reimplementation, not the artifact), actually abort the script on failure the
way `set -euo pipefail` is supposed to guarantee? A `|| true`, a captured-but-
unchecked output, or a typo dropping a line from the sequence would all pass
`bash -n` and would all be invisible to a test that only checks the file parses.

The extracted block runs under a fake `python_bin` so no real ruff/mypy/network
call is needed; the fake's behaviour per sub-command is switched by environment
variable, one variable per line, so each test isolates exactly one failure.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_GATE = REPO_ROOT / "scripts" / "release-gate.sh"

FAKE_PYTHON_BIN = """#!/usr/bin/env bash
# Stand-in for $python_bin inside the extracted release-gate.sh block. Which
# line "failed" is selected per test via these env vars, one per sub-command,
# defaulting to success so only the line under test can fail.
echo "FAKE_PYTHON_CALLED: $*" >&2
case "$*" in
  *"-m ruff format --check"*) exit "${FAKE_FORMAT_CHECK_EXIT:-0}" ;;
  *"-m ruff check"*)          exit "${FAKE_RUFF_CHECK_EXIT:-0}" ;;
  *"-m mypy"*)                exit "${FAKE_MYPY_EXIT:-0}" ;;
  *"check_offload_boundary.py"*) exit "${FAKE_OFFLOAD_CHECK_EXIT:-0}" ;;
  *) exit 0 ;;
esac
"""


def test_release_gate_script_is_syntactically_valid_bash() -> None:
    result = subprocess.run(
        ["bash", "-n", str(RELEASE_GATE)], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def _extract_static_analysis_block() -> str:
    """Pull the exact four `"$python_bin" ...` lines (ruff check, ruff format
    --check, mypy, offload-boundary-check) verbatim out of the real script, by
    locating them via their own distinctive content -- not by a hardcoded line
    number, which would silently stop matching real content after an unrelated
    edit shifted the lines and start testing nothing."""

    lines = RELEASE_GATE.read_text(encoding="utf-8").splitlines()
    start_marker = '"$python_bin" -m ruff check .'
    end_marker = '"$python_bin" scripts/check_offload_boundary.py'
    start = next(i for i, line in enumerate(lines) if line.strip() == start_marker)
    end = next(i for i, line in enumerate(lines) if line.strip() == end_marker)
    assert start < end, "expected ruff-check before the offload-boundary-check line"
    block = "\n".join(lines[start : end + 1])
    for expected in (
        "ruff check .",
        "ruff format --check .",
        "mypy src/punty",
        "check_offload_boundary.py",
    ):
        assert expected in block, (
            f"expected {expected!r} in the extracted release-gate.sh block; the "
            "script changed shape and this extraction needs updating, not deleting"
        )
    return block


def _run_extracted_block(
    tmp_path: Path, env_overrides: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    fake_python = tmp_path / "fake_python_bin.sh"
    fake_python.write_text(FAKE_PYTHON_BIN, encoding="utf-8")
    fake_python.chmod(0o755)

    block = _extract_static_analysis_block()
    script = tmp_path / "extracted.sh"
    script.write_text(
        f'set -euo pipefail\npython_bin="{fake_python}"\n{block}\necho REACHED_END_OF_BLOCK\n',
        encoding="utf-8",
    )
    script.chmod(0o755)

    env = dict(os.environ)
    env.update(env_overrides)
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, timeout=10, env=env
    )


def test_extracted_block_reaches_the_end_when_every_tool_succeeds(tmp_path: Path) -> None:
    result = _run_extracted_block(tmp_path, {})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REACHED_END_OF_BLOCK" in result.stdout


def test_ruff_format_check_failure_aborts_the_gate(tmp_path: Path) -> None:
    """The specific gate this fix adds: previously nothing in the release gate
    ran `ruff format --check` at all, so this failure mode did not exist to
    test. Confirm it now stops the script -- not just runs and gets ignored."""

    result = _run_extracted_block(tmp_path, {"FAKE_FORMAT_CHECK_EXIT": "1"})
    assert result.returncode != 0
    assert "REACHED_END_OF_BLOCK" not in result.stdout, (
        "the script kept going past a failing `ruff format --check` -- the gate "
        "does not actually gate on formatting"
    )


def test_offload_boundary_check_failure_aborts_the_gate(tmp_path: Path) -> None:
    result = _run_extracted_block(tmp_path, {"FAKE_OFFLOAD_CHECK_EXIT": "1"})
    assert result.returncode != 0
    assert "REACHED_END_OF_BLOCK" not in result.stdout


def test_mypy_failure_still_aborts_the_gate(tmp_path: Path) -> None:
    """mypy was already wired into release-gate.sh before this fix (unlike CI);
    confirm inserting the two new lines around it did not accidentally break
    its own failure propagation."""

    result = _run_extracted_block(tmp_path, {"FAKE_MYPY_EXIT": "1"})
    assert result.returncode != 0
    assert "REACHED_END_OF_BLOCK" not in result.stdout


def test_preexisting_ruff_check_failure_still_aborts_the_gate(tmp_path: Path) -> None:
    result = _run_extracted_block(tmp_path, {"FAKE_RUFF_CHECK_EXIT": "1"})
    assert result.returncode != 0
    assert "REACHED_END_OF_BLOCK" not in result.stdout
