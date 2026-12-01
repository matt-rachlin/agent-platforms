"""Regression tests for `scripts/check_offload_boundary.py`.

The gap this closes: an auditor proved by mutation that removing an `offload()`
wrapper from a real `ControlService` hot path (`create_run`) is undetected by
ruff, mypy, and 66 targeted tests, including this suite's own dedicated
event-loop-responsiveness regression barrier
(`tests/test_event_loop_responsiveness.py`) -- because that test only ever
calls the generic `offload()` helper directly, never a real `ControlService`
method. These tests exercise the *actual* detector script the same way
`make check` / CI will run it: as a subprocess (for the CLI/exit-code layer)
and, for the case tied to the real historical finding, against the real
`src/punty/control/service.py` source with the auditor's own mutation applied.

Nothing here edits a tracked source file. Every fixture tree lives under
`tmp_path`; the one test that uses real production source text reads it into
memory, mutates the in-memory copy, and writes only the copy to `tmp_path`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
CHECKER = SCRIPTS_DIR / "check_offload_boundary.py"

sys.path.insert(0, str(SCRIPTS_DIR))
import check_offload_boundary as cob  # noqa: E402  (path must be set up first)


def _run_cli(*args: str, cwd: Path, script: Path = CHECKER) -> subprocess.CompletedProcess[str]:
    """Invoke the checker as a subprocess, the same way Makefile/CI/release-gate.sh
    do. `script` defaults to the real, committed script; isolated-fixture tests
    must pass the *copy* under `cwd`, since the script locates its own repo root
    from `__file__`, which `cwd` alone does not change."""

    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


# ---------------------------------------------------------------------------
# Unit level: the AST shape the whole gate depends on.
# ---------------------------------------------------------------------------


def _scan_source(tmp_path: Path, source: str, *, relpath: str = "src/punty/fake.py") -> dict:
    target = tmp_path / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    return cob.scan_detailed([tmp_path / "src"], repo_root=tmp_path)


def test_bare_reference_passed_to_offload_is_not_a_violation(tmp_path: Path) -> None:
    """`await offload(self.store.get_x, y)` -- the sanctioned pattern -- must not
    be flagged: `self.store.get_x` there is an attribute reference, not a call."""

    source = (
        "class Svc:\n"
        "    async def create_run(self, y):\n"
        "        return await offload(self.store.get_x, y)\n"
    )
    found = _scan_source(tmp_path, source)
    assert found == {}


def test_direct_call_inside_async_def_is_a_violation(tmp_path: Path) -> None:
    """The exact shape the auditor mutated `create_run` into: calling the store
    method directly, with no offload wrapper, inside `async def`."""

    source = "class Svc:\n    async def create_run(self, y):\n        return self.store.get_x(y)\n"
    found = _scan_source(tmp_path, source)
    assert list(found.keys()) == [("src/punty/fake.py", "Svc.create_run", "self.store.get_x")]
    assert found[("src/punty/fake.py", "Svc.create_run", "self.store.get_x")] == [3]


def test_direct_call_inside_plain_def_is_not_flagged(tmp_path: Path) -> None:
    """The codebase's own sanctioned transaction-boundary pattern: pull the
    `with store.unit_of_work():` body into a plain (non-async) function and
    offload that whole function once. Calls inside the plain `def` must not be
    flagged even though a sibling `async def` in the same class calls them by
    reference -- mirrors `ControlService._update_task_atomically` exactly."""

    source = (
        "class Svc:\n"
        "    async def update_task(self, task_id):\n"
        "        return await offload_in_transaction(self.store, self._update_atomically, task_id)\n"
        "\n"
        "    def _update_atomically(self, task_id):\n"
        "        with self.store.unit_of_work():\n"
        "            current = self.store.get_task(task_id)\n"
        "            return self.store.update_task(task_id, current)\n"
    )
    found = _scan_source(tmp_path, source)
    assert found == {}


def test_nested_async_closure_is_still_flagged(tmp_path: Path) -> None:
    """A store call inside a nested `async def` (a closure defined and awaited
    inline) is just as blocking as one at the top level of the outer method."""

    source = (
        "class Svc:\n"
        "    async def outer(self, y):\n"
        "        async def inner():\n"
        "            return self.store.get_x(y)\n"
        "        return await inner()\n"
    )
    found = _scan_source(tmp_path, source)
    assert list(found.keys()) == [("src/punty/fake.py", "Svc.outer.inner", "self.store.get_x")]


def test_call_inside_lambda_is_not_flagged_at_definition_site(tmp_path: Path) -> None:
    """A lambda is deferred execution: defining `lambda: self.store.get_x(y)`
    inside an async def does not, by itself, run it on the loop. (No call site
    in this codebase does this today -- `grep` was run before relying on it --
    this test just pins the documented limitation.)"""

    source = (
        "class Svc:\n    async def outer(self, y):\n        return lambda: self.store.get_x(y)\n"
    )
    found = _scan_source(tmp_path, source)
    assert found == {}


def test_multiple_calls_in_one_function_are_all_recorded(tmp_path: Path) -> None:
    source = (
        "class Svc:\n"
        "    async def outer(self, y):\n"
        "        a = self.store.get_x(y)\n"
        "        b = self.store.get_x(y)\n"
        "        return a, b\n"
    )
    found = _scan_source(tmp_path, source)
    assert found[("src/punty/fake.py", "Svc.outer", "self.store.get_x")] == [3, 4]


# ---------------------------------------------------------------------------
# Tied to the actual historical finding: mutate the real service.py source
# (in memory only) exactly the way the auditor did, and confirm the detector
# would have caught it.
# ---------------------------------------------------------------------------


def test_reverting_offload_on_the_real_create_run_hot_path_is_caught(tmp_path: Path) -> None:
    """Reproduces the auditor's own mutation on `ControlService.create_run`:
    `workspace = await offload(self.store.get_workspace, workspace_id)` becomes
    `workspace = self.store.get_workspace(workspace_id)`. The auditor's report
    says this was undetected by ruff, mypy, and 66 targeted tests. It must not
    be undetected by this one.
    """

    real_source = (REPO_ROOT / "src/punty/control/service.py").read_text(encoding="utf-8")
    original_line = "workspace = await offload(self.store.get_workspace, workspace_id)"
    mutated_line = "workspace = self.store.get_workspace(workspace_id)"
    assert original_line in real_source, (
        "the exact line this test mutates is no longer present in "
        "src/punty/control/service.py -- update this test's expected source text "
        "to match, don't just delete the assertion"
    )
    mutated_source = real_source.replace(original_line, mutated_line, 1)
    assert mutated_source != real_source

    unmutated_found = _scan_source(tmp_path, real_source, relpath="src/punty/control/service.py")
    key = ("src/punty/control/service.py", "ControlService.create_run", "self.store.get_workspace")
    assert key not in unmutated_found, "today's real code must not already trip this"

    mutated_found = _scan_source(tmp_path, mutated_source, relpath="src/punty/control/service.py")
    assert key in mutated_found, (
        "removing the offload() wrapper from create_run's get_workspace call must "
        "produce a new, detected violation -- this is the exact C-track mutation "
        "the gate exists to catch"
    )


def test_reverting_offload_on_cancel_run_state_write_is_caught(tmp_path: Path) -> None:
    """The second mutation-tested call site from the same finding: `cancel_run`'s
    lifecycle write.

    When this test was written that call was direct and baselined, and it asked the
    question the other way round -- "if someone later wraps it in offload, and then
    reverts that, does the call reappear as a fresh violation rather than vanishing
    into 'already baselined'?". It has since been wrapped, and by a compare-and-set
    (`try_update_run_state`) rather than the unconditional write, so the direct call
    is gone from the baseline entirely. The question is now the useful direction:
    today's call is offloaded, and reverting it to the pre-fix direct write must trip
    the detector as a *new* violation -- there is no baseline row left to absorb it.
    """

    real_source = (REPO_ROOT / "src/punty/control/service.py").read_text(encoding="utf-8")
    offloaded = (
        "        claimed = await offload(\n"
        "            self.store.try_update_run_state,\n"
        "            run_id,\n"
        "            RunState.CANCEL_REQUESTED,\n"
        "            expected=CANCELLABLE_RUN_STATES,\n"
        "        )\n"
    )
    assert offloaded in real_source, (
        "the exact block this test reverts is no longer present in "
        "src/punty/control/service.py -- update this test's expected source text "
        "to match, don't just delete the assertion"
    )

    found_today = _scan_source(tmp_path, real_source, relpath="src/punty/control/service.py")
    for method in ("self.store.update_run_state", "self.store.try_update_run_state"):
        key = ("src/punty/control/service.py", "ControlService.cancel_run", method)
        assert key not in found_today, (
            "cancel_run's lifecycle write is offloaded by reference today; a direct "
            "call here would block the event loop for the round trip"
        )

    reverted_source = real_source.replace(
        offloaded,
        "        claimed = self.store.update_run_state(run_id, RunState.CANCEL_REQUESTED)\n",
        1,
    )
    assert reverted_source != real_source
    reverted_found = _scan_source(tmp_path, reverted_source, relpath="src/punty/control/service.py")
    assert (
        "src/punty/control/service.py",
        "ControlService.cancel_run",
        "self.store.update_run_state",
    ) in reverted_found


# ---------------------------------------------------------------------------
# CLI / production-call-path level: run the actual script as a subprocess,
# exactly the way the Makefile, CI, and release-gate.sh invoke it.
# ---------------------------------------------------------------------------


def test_cli_passes_against_the_real_repository_today() -> None:
    """This is the literal command `make check` / CI / release-gate.sh run.
    If this fails, wiring the gate in would break the build right now."""

    result = _run_cli(cwd=REPO_ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def _write_fixture_tree(root: Path, *, source: str) -> Path:
    """Build an isolated `<root>/scripts/check_offload_boundary.py` +
    `<root>/src/punty/fake.py` tree and return the *copied* script's path --
    always invoke that copy, not the module-level `CHECKER`, or the subprocess
    resolves its repo root from the real script's real location and silently
    checks the real repository instead of the fixture."""

    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "src" / "punty").mkdir(parents=True, exist_ok=True)
    copied_script = root / "scripts" / "check_offload_boundary.py"
    copied_script.write_text(CHECKER.read_text(encoding="utf-8"), encoding="utf-8")
    (root / "src" / "punty" / "fake.py").write_text(source, encoding="utf-8")
    return copied_script


def test_cli_fails_when_a_new_violation_is_introduced(tmp_path: Path) -> None:
    """End-to-end, isolated: an empty baseline plus a source file with one direct
    store call inside `async def` must make the real CLI exit non-zero and name
    the offending call on stderr."""

    script = _write_fixture_tree(
        tmp_path,
        source="class Svc:\n    async def m(self, y):\n        return self.store.get_x(y)\n",
    )
    (tmp_path / "scripts" / "offload_boundary_baseline.py").write_text(
        "BASELINE: dict[tuple[str, str, str], int] = {}\n", encoding="utf-8"
    )

    result = _run_cli("src/punty", cwd=tmp_path, script=script)
    assert result.returncode == 1
    assert "self.store.get_x" in result.stderr
    assert "Svc.m" in result.stderr
    assert "not in the accepted baseline" in result.stderr


def test_cli_passes_when_the_violation_is_baselined(tmp_path: Path) -> None:
    """Same fixture as above, but the baseline now lists exactly that call:
    the gate must accept known, recorded debt without complaint."""

    script = _write_fixture_tree(
        tmp_path,
        source="class Svc:\n    async def m(self, y):\n        return self.store.get_x(y)\n",
    )
    (tmp_path / "scripts" / "offload_boundary_baseline.py").write_text(
        "BASELINE: dict[tuple[str, str, str], int] = "
        "{('src/punty/fake.py', 'Svc.m', 'self.store.get_x'): 1}\n",
        encoding="utf-8",
    )

    result = _run_cli("src/punty", cwd=tmp_path, script=script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_fails_on_a_stale_baseline_entry(tmp_path: Path) -> None:
    """A baseline entry that no longer matches any real call (the call was fixed,
    renamed, or the function no longer exists) must fail the gate too -- this is
    the "closed list" half of the requirement, not just "new violations fail"."""

    script = _write_fixture_tree(
        tmp_path, source="class Svc:\n    async def m(self, y):\n        return 1\n"
    )
    (tmp_path / "scripts" / "offload_boundary_baseline.py").write_text(
        "BASELINE: dict[tuple[str, str, str], int] = "
        "{('src/punty/fake.py', 'Svc.m', 'self.store.get_x'): 1}\n",
        encoding="utf-8",
    )

    result = _run_cli("src/punty", cwd=tmp_path, script=script)
    assert result.returncode == 1
    assert "no longer match anything" in result.stderr
    assert "self.store.get_x" in result.stderr


def test_update_baseline_round_trips(tmp_path: Path) -> None:
    """`--update-baseline` writes a baseline that, on the very next check run,
    reports clean -- the generator and the loader must agree with each other,
    not just look plausible independently."""

    script = _write_fixture_tree(
        tmp_path,
        source=(
            "class Svc:\n"
            "    async def m(self, y):\n"
            "        return self.store.get_x(y)\n"
            "    async def n(self, y):\n"
            "        return self.store.list_all(y)\n"
        ),
    )
    (tmp_path / "scripts" / "offload_boundary_baseline.py").write_text(
        "BASELINE: dict[tuple[str, str, str], int] = {}\n", encoding="utf-8"
    )

    first = _run_cli("src/punty", cwd=tmp_path, script=script)
    assert first.returncode == 1

    updated = _run_cli("src/punty", "--update-baseline", cwd=tmp_path, script=script)
    assert updated.returncode == 0, updated.stdout + updated.stderr

    second = _run_cli("src/punty", cwd=tmp_path, script=script)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "OK (2 known sites, no drift)" in second.stdout


def test_committed_baseline_matches_the_real_tree_exactly(tmp_path: Path) -> None:
    """Belt-and-braces on top of `test_cli_passes_against_the_real_repository_today`:
    call `scan()` directly and diff it against the *loaded* baseline module,
    so a bug that made the CLI's own exit-code plumbing lie (e.g. always
    returning 0) would still be caught here, since this test never asks the CLI
    what its own answer was."""

    found = cob.scan([REPO_ROOT / "src" / "punty"])
    baseline = cob._load_baseline()  # private helper of the module under test, used deliberately
    assert found == baseline, f"new: {found - baseline}\nstale: {baseline - found}"


def test_a_bare_store_receiver_is_a_violation(tmp_path: Path) -> None:
    """`store.method(...)` — a module-level helper taking the store as a parameter.

    The first version of this detector matched only an attribute chain ending in
    ``.store``, so this spelling was invisible: eleven live blocking calls inside
    ``async def``, across run_termination.py and hooks/commands.py, passed the
    check. One of them was ``terminate_run``, itself a proven critical. A detector
    with a hole reads as coverage, which is worse than no detector.
    """

    source = (
        "async def resolve_run_participants(store, run_id):\n"
        "    return store.update_task_state(run_id, 'cancelled')\n"
    )
    found = _scan_source(tmp_path, source)
    key = ("src/punty/fake.py", "resolve_run_participants", "store.update_task_state")
    assert list(found.keys()) == [key]
    assert found[key] == [2]


def test_a_bare_store_reference_passed_to_offload_is_still_fine(tmp_path: Path) -> None:
    """Widening the receiver must not start flagging the sanctioned pattern."""

    source = (
        "async def resolve_run_participants(store, run_id):\n"
        "    return await offload(store.update_task_state, run_id, 'cancelled')\n"
    )
    assert _scan_source(tmp_path, source) == {}


def test_an_unrelated_local_named_store_is_the_accepted_cost(tmp_path: Path) -> None:
    """Honest about the trade: the match is by name, so any local called ``store``
    counts. That is deliberate — this codebase spells the store ``store`` — and a
    false positive is cheap, because it lands in the reviewed baseline rather than
    breaking anything. A false *negative* is what cost us eleven sites."""

    source = "async def f(store):\n    return store.anything(1)\n"
    assert list(_scan_source(tmp_path, source).keys()) == [
        ("src/punty/fake.py", "f", "store.anything")
    ]
