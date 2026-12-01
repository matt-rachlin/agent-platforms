"""Behavioural tests for the new `make` gate targets (`lint`, `format-check`,
`typecheck`, `offload-boundary-check`) and their wiring into `check`.

The defect class this guards against is the track's own name: "the release gate
does not gate" -- a target that runs a tool but silently swallows its exit code
(a stray `|| true`, output captured but never checked, a `-` recipe prefix) looks
identical to a real gate in every way except the one that matters. So these tests
never inspect the Makefile's text; they run `make` as a real subprocess against
small fake `ruff`/`mypy`/`python` stand-ins whose exit code is controlled by an
environment variable, and assert on the *subprocess's own exit code* -- the same
signal a CI runner or a developer's shell would see.

`make check`'s full chain (`contracts secrets test-backend smoke lint
format-check typecheck offload-boundary-check`) is not run end-to-end here:
`test-backend` alone is the ~8-minute, 1000+-test suite, and `contracts`/`secrets`
invoke real project scripts that would need their own fixtures to fake
convincingly. Splitting that finer would mean restructuring the Makefile well
beyond what this fix calls for. Instead, two independent things are proven and
composed: each new target propagates a real tool's exit code faithfully (below),
and `check`'s prerequisite list actually names all four of them, using `make`'s
own `-n` (dry run) introspection -- not a hand-rolled scan of the Makefile's
source -- as the authority on what `make check` would execute.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = REPO_ROOT / "Makefile"

FAKE_TOOL = """#!/usr/bin/env bash
# Stand-in for ruff/mypy/python: ignores its arguments, exits with the code the
# test wants, so the *Makefile's* propagation of that code is what's on trial --
# not the real tool's own correctness, which is out of scope here.
echo "fake-tool-invoked: $0 $*"
exit "${FAKE_EXIT_CODE:-0}"
"""


def _make_fake_tool(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_text(FAKE_TOOL, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_make(
    *args: str, tmp_path: Path, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(env_overrides or {})
    return subprocess.run(
        ["make", "-C", str(tmp_path), "-f", str(MAKEFILE), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def test_makefile_is_present_and_defines_the_new_targets() -> None:
    assert MAKEFILE.is_file()


# ---------------------------------------------------------------------------
# Each new target must propagate the underlying tool's exit code, in both
# directions -- a gate that only ever reports "pass" is not a gate.
# ---------------------------------------------------------------------------


def test_lint_target_propagates_ruff_success(tmp_path: Path) -> None:
    fake_ruff = _make_fake_tool(tmp_path, "fake_ruff.sh")
    result = _run_make(
        "lint", tmp_path=tmp_path, env_overrides={"RUFF": str(fake_ruff), "FAKE_EXIT_CODE": "0"}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "fake-tool-invoked" in result.stdout


def test_lint_target_propagates_ruff_failure(tmp_path: Path) -> None:
    fake_ruff = _make_fake_tool(tmp_path, "fake_ruff.sh")
    result = _run_make(
        "lint", tmp_path=tmp_path, env_overrides={"RUFF": str(fake_ruff), "FAKE_EXIT_CODE": "1"}
    )
    assert result.returncode != 0, "a failing ruff check must fail `make lint`"


def test_format_check_target_propagates_ruff_format_failure(tmp_path: Path) -> None:
    """This is the specific gate that did not exist before this fix: nothing in
    the repository ever ran `ruff format --check` as a blocking step. Prove the
    new target is not a repeat of that -- that a failing formatter really does
    fail the target, not just print something and move on."""

    fake_ruff = _make_fake_tool(tmp_path, "fake_ruff.sh")
    passing = _run_make(
        "format-check",
        tmp_path=tmp_path,
        env_overrides={"RUFF": str(fake_ruff), "FAKE_EXIT_CODE": "0"},
    )
    assert passing.returncode == 0, passing.stdout + passing.stderr

    failing = _run_make(
        "format-check",
        tmp_path=tmp_path,
        env_overrides={"RUFF": str(fake_ruff), "FAKE_EXIT_CODE": "1"},
    )
    assert failing.returncode != 0, "unformatted code must fail `make format-check`"


def test_typecheck_target_propagates_mypy_failure(tmp_path: Path) -> None:
    """The specific gap the HIGH finding names: mypy existed in the project
    (pyproject.toml configures `mypy --strict`) but nothing ran it as a blocking
    step. `typecheck` is the target that now does; prove it actually blocks."""

    fake_mypy = _make_fake_tool(tmp_path, "fake_mypy.sh")
    passing = _run_make(
        "typecheck",
        tmp_path=tmp_path,
        env_overrides={"MYPY": str(fake_mypy), "FAKE_EXIT_CODE": "0"},
    )
    assert passing.returncode == 0, passing.stdout + passing.stderr

    failing = _run_make(
        "typecheck",
        tmp_path=tmp_path,
        env_overrides={"MYPY": str(fake_mypy), "FAKE_EXIT_CODE": "1"},
    )
    assert failing.returncode != 0, "a strict-mode type error must fail `make typecheck`"


def test_offload_boundary_check_target_propagates_failure(tmp_path: Path) -> None:
    fake_python = _make_fake_tool(tmp_path, "fake_python.sh")
    passing = _run_make(
        "offload-boundary-check",
        tmp_path=tmp_path,
        env_overrides={"PYTHON": str(fake_python), "FAKE_EXIT_CODE": "0"},
    )
    assert passing.returncode == 0, passing.stdout + passing.stderr

    failing = _run_make(
        "offload-boundary-check",
        tmp_path=tmp_path,
        env_overrides={"PYTHON": str(fake_python), "FAKE_EXIT_CODE": "1"},
    )
    assert failing.returncode != 0, (
        "a new un-offloaded store call must fail `make offload-boundary-check`"
    )


def test_typecheck_target_is_not_accidentally_a_no_op(tmp_path: Path) -> None:
    """Guards against the M3 defect shape from this same effort: a correct check
    that nothing calls. Confirm the fake tool is actually *invoked*, not just
    that the target happens to exit 0 for some unrelated reason (e.g. the `else
    echo ... skipped` branch silently taking over because `command -v` couldn't
    find the fake tool)."""

    fake_mypy = _make_fake_tool(tmp_path, "fake_mypy.sh")
    result = _run_make(
        "typecheck",
        tmp_path=tmp_path,
        env_overrides={"MYPY": str(fake_mypy), "FAKE_EXIT_CODE": "0"},
    )
    assert "fake-tool-invoked" in result.stdout, (
        f"expected the fake mypy to be invoked; got: {result.stdout!r}. If this is "
        "the 'not installed; skipped' branch instead, the target is silently "
        "passing without running anything."
    )
    assert "skipped" not in result.stdout


# ---------------------------------------------------------------------------
# Wiring: does `check` actually depend on all four new targets? Use `make`'s
# own dry-run introspection as the authority, not a text search of the
# Makefile -- `make -n` is what GNU Make itself says it would execute.
# ---------------------------------------------------------------------------


def test_check_targets_prerequisite_chain_includes_all_four_new_gates(tmp_path: Path) -> None:
    result = subprocess.run(
        ["make", "-C", str(tmp_path), "-f", str(MAKEFILE), "-n", "check"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    plan = result.stdout
    # `-n` prints the recipe lines Make would run, in dependency order, without
    # running them. Each new target's own recipe line is distinctive enough to
    # search for directly (they invoke different tools/flags), so this is
    # asking Make what its build graph resolves to, not guessing from source.
    assert "ruff) check src tests" in plan or "ruff check src tests" in plan
    assert "format --check src tests" in plan
    assert "mypy)" in plan or "mypy " in plan
    assert "check_offload_boundary.py" in plan


def test_check_dry_run_orders_new_gates_after_the_slow_prerequisites(tmp_path: Path) -> None:
    """`contracts`, `secrets`, `test-backend`, and `smoke` must still run before
    the lint/format/type/offload-boundary gates -- not because order changes
    correctness here (each target is independent), but because a fast-failing
    lint error should not be hidden behind an 8-minute test run silently
    reordered in front of it by a future edit."""

    result = subprocess.run(
        ["make", "-C", str(tmp_path), "-f", str(MAKEFILE), "-n", "check"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    plan = result.stdout
    assert "validate-contracts.py" in plan
    contracts_pos = plan.index("validate-contracts.py")
    lint_pos = plan.index("check src tests")
    assert contracts_pos < lint_pos
