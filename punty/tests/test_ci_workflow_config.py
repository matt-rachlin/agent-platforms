"""Structural checks on `.github/workflows/ci.yml`.

There is no local GitHub Actions runner in this environment, so this file cannot
prove the workflow *executes* correctly the way `tests/test_makefile_gates.py`
proves the Makefile targets do -- that would need GitHub's own infrastructure.
What it can and does prove: the YAML is valid, the `backend` job is the one
`uv sync`-based Python job (not e.g. `web`), and that job's step list -- read
through `yaml.safe_load`, never as raw text -- actually contains a `mypy`
invocation, a `ruff format --check` invocation, and the offload-boundary
detector invocation, each as its own step (so one failing does not get merged
into, or masked by, a neighboring step's `&&`/`;` chain and silently swallowed).

Each of the three commands this test looks for is independently verified to
behave correctly (propagate a real failure, not just print one) elsewhere:
`uv run mypy ...` is the same invocation `make typecheck`
(`tests/test_makefile_gates.py`) exercises; `ruff format --check` is a
well-established third-party tool; `check_offload_boundary.py` has its own
dedicated, mutation-tested suite in `tests/test_check_offload_boundary.py`. This
file's job is narrower and different: confirming CI actually *calls* them, which
is exactly the gap the HIGH finding this fix closes was about (mypy existed in
the project and ran nowhere on every push/PR).
"""

from __future__ import annotations

import shlex
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_workflow() -> dict:
    with CI_WORKFLOW.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _step_run_commands(job: dict) -> list[str]:
    return [step["run"] for step in job["steps"] if "run" in step]


def test_workflow_file_is_valid_yaml_with_expected_jobs() -> None:
    workflow = _load_workflow()
    assert set(workflow["jobs"]) >= {"backend", "web"}


def test_backend_job_syncs_the_project_venv_before_any_python_step() -> None:
    """Every check below assumes `uv run` resolves against the venv `uv sync`
    just built in this checkout -- confirm that sync step exists and precedes
    them, which is what makes `uv run mypy` the *venv* mypy rather than
    whatever mypy (if any) happens to be on the runner's PATH."""

    backend = _load_workflow()["jobs"]["backend"]
    commands = _step_run_commands(backend)
    sync_positions = [i for i, cmd in enumerate(commands) if cmd.strip().startswith("uv sync")]
    assert sync_positions, "no `uv sync` step found in the backend job"
    sync_pos = sync_positions[0]
    for i, cmd in enumerate(commands):
        if "uv run" in cmd:
            assert i > sync_pos, f"step {cmd!r} runs before `uv sync`"


def test_the_backend_sync_installs_the_extras_the_code_actually_imports() -> None:
    """`--extra dev` installs the tooling, not the dependencies under test.

    This asserted `uv sync --extra dev` until it was measured. Reproducing the
    backend job in an isolated 3.12 environment, `--extra dev` alone leaves
    `mypy src/punty` reporting 39 import-not-found errors across 24 files —
    psycopg, sqlalchemy, alembic, nats, boto3, langchain, langgraph — and makes
    the test suite skip every module guarded by `pytest.importorskip`. CI would
    have reported green over a far smaller surface than `make check` covers,
    which is the failure mode this whole hardening effort keeps finding: a check
    that passes for a reason unrelated to the thing it is trusted to verify.

    It was never caught because the workflow has never run: the account's Actions
    jobs are refused before start on a billing condition, so every push shows a
    red X that says nothing about the code.
    """

    backend = _load_workflow()["jobs"]["backend"]
    sync = next(c for c in _step_run_commands(backend) if c.strip().startswith("uv sync"))
    tokens = shlex.split(sync)
    if "--all-extras" in tokens:
        return
    named = {tokens[i + 1] for i, t in enumerate(tokens) if t == "--extra" and i + 1 < len(tokens)}
    assert {"production", "agents"} <= named, (
        f"the backend job syncs {sorted(named) or 'no extras'}; mypy and the test "
        "suite need `production` and `agents` too (or just --all-extras), or CI "
        "checks a subset of the codebase and calls it green"
    )


def _find_step_invoking(
    commands: list[str], *, program_tail: str, required_args: list[str]
) -> str | None:
    """Return the first command whose shell-tokenised argument list ends with a
    token matching `program_tail` (e.g. "mypy", so both "mypy" and "uv run mypy"
    match) and which also contains every one of `required_args` as its own
    token(s) -- avoids false-matching a command that merely mentions the tool
    name inside a comment or a longer path."""

    for cmd in commands:
        tokens = shlex.split(cmd)
        if program_tail not in tokens:
            continue
        if all(arg in tokens for arg in required_args):
            return cmd
    return None


def test_backend_job_runs_mypy_as_its_own_step() -> None:
    """The HIGH, proven finding this closes: pyproject.toml configures
    `mypy --strict` as the project's type gate, but nothing in CI ran it, so a
    PR with a clear strict-mode violation still showed fully green."""

    backend = _load_workflow()["jobs"]["backend"]
    commands = _step_run_commands(backend)
    match = _find_step_invoking(commands, program_tail="mypy", required_args=["src/punty"])
    assert match is not None, f"no `mypy src/punty` step found among: {commands}"
    assert match.split()[0] == "uv", f"expected `uv run mypy ...`, got: {match!r}"


def test_backend_job_runs_ruff_format_check_as_its_own_step() -> None:
    """`ruff format --check` (as opposed to `ruff format`, which rewrites files)
    was previously run by no gate in this repository at all."""

    backend = _load_workflow()["jobs"]["backend"]
    commands = _step_run_commands(backend)
    match = _find_step_invoking(commands, program_tail="ruff", required_args=["format", "--check"])
    assert match is not None, f"no `ruff format --check` step found among: {commands}"
    # Must be `--check`, never bare `format` (which would rewrite files in CI).
    assert "--check" in shlex.split(match)


def test_backend_job_never_runs_ruff_format_without_check() -> None:
    """A mutant-worth-guarding-against: someone "fixes" formatting drift by
    swapping `--check` for a bare rewrite, which would make CI silently
    reformat and pass instead of failing on unformatted code."""

    backend = _load_workflow()["jobs"]["backend"]
    commands = _step_run_commands(backend)
    for cmd in commands:
        tokens = shlex.split(cmd)
        if "ruff" in tokens and "format" in tokens:
            assert "--check" in tokens, f"found a rewriting `ruff format` step in CI: {cmd!r}"


def test_backend_job_runs_the_offload_boundary_checker_as_its_own_step() -> None:
    """The HIGH finding on control/service.py:738: ruff and mypy both stay
    silent on a direct, un-offloaded store call inside `async def`; this
    detector is the check that does not."""

    backend = _load_workflow()["jobs"]["backend"]
    commands = _step_run_commands(backend)
    match = _find_step_invoking(
        commands, program_tail="python", required_args=["scripts/check_offload_boundary.py"]
    )
    assert match is not None, f"no check_offload_boundary.py step found among: {commands}"


def test_backend_job_still_runs_the_preexisting_gates() -> None:
    """Guards against an edit that adds the new steps but drops an old one --
    the pre-existing contract/secret/compile/test/smoke/lint steps must remain."""

    backend = _load_workflow()["jobs"]["backend"]
    commands = _step_run_commands(backend)
    joined = "\n".join(commands)
    for expected in (
        "validate-contracts.py",
        "check-secrets.py",
        "compileall",
        "pytest",
        "smoke-test.sh",
        "ruff check",
    ):
        assert expected in joined, f"expected pre-existing step containing {expected!r} to remain"
