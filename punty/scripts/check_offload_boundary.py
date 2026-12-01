#!/usr/bin/env python3
"""Fail when a synchronous store call runs directly on the event loop thread.

Why this exists
----------------
``SqlStore`` is entirely synchronous (see ``src/punty/store/executor.py``), so any
``<x>.store.<method>(...)`` call made directly from inside ``async def`` blocks the
whole event loop for the round trip -- every other request, every SSE stream, every
in-flight run pays for it. The fix is ``await offload(self.store.method, ...)`` (or,
for a whole transaction, ``await offload_in_transaction(...)`` around a plain ``def``
that opens ``unit_of_work`` -- see the executor module's docstring for why the two
cases differ).

An auditor proved by mutation that removing an ``offload()`` wrapper from exactly
this shape of call (``ControlService.create_run``) is undetected by ruff, mypy, and
66 targeted tests, including the suite's own dedicated event-loop-responsiveness
regression test -- because that test only ever calls the generic ``offload()`` helper
directly, never a real ``ControlService`` method. This script is the structural
detector that gap called for: it does not run application code, so it does not care
whether a *test* happens to exercise the affected method.

What it checks
---------------
For every ``.py`` file under the given targets (default: ``src/punty``), find every
call whose callee is shaped ``<expr>.store.<name>(...)`` -- covering every container
this codebase threads a ``SqlStore`` through (``self.store``, ``app.store``,
``context.store``, ``state.store``, ``repository.store``, ``broker.store``,
``platform.store``; verified by grep before writing this, so the pattern is not a
guess). A call counts as a violation when the *nearest enclosing function scope*
(walking outward through nested ``def``/``async def``/lambdas, past class bodies) is
``async def``. Passing the store method *by reference* -- ``offload(self.store.foo,
x)``, with no trailing ``()`` -- is not a call at all in the AST and is invisible to
this check, which is exactly the point: that is the correct pattern.

The ``with store.unit_of_work():`` pattern is handled for free by the same rule: the
codebase's own convention for a transaction is to extract the transactional body into
a plain (non-async) helper and offload that whole function once (see
``ControlService._update_task_atomically`` for the worked example) -- so those store
calls sit inside a ``def``, not an ``async def``, and never match.

The baseline
------------
This codebase has 236 documented, currently-accepted blocking store calls left after
the C1 hardening pass (see ``docs/implementation/PRODUCTION_HARDENING_AUDIT.md``,
"C1 -- where the conversion stops, and why"); this script's own count differs
slightly (it only matches the literal ``<expr>.store.<name>(...)`` shape, not every
call the audit's broader methodology counted) but is the same order of magnitude and
the same known boundary, not a new discovery. Most of those calls do not carry an
individual comment -- the acceptance is documented at the doc level, tracked as a
deliberate stopping point, not file-by-file. A few call sites *do* carry their own
reasoning (for example ``AgentMessageBus.send`` in ``src/punty/messaging/service.py``,
documented inline and in the audit's C7 section). This script does not try to
tell those two categories apart -- both are "known today, not to regress silently" --
so ``offload_boundary_baseline.py`` lists all of them, as an exact, closed inventory:
(file, qualified function name, call expression) -> how many times that exact shape
appears. Re-running the count deterministically is how ``--update-baseline`` (below)
produces it; it is committed as data, not regenerated at check time, so CI stays
deterministic and a diff to it is always a reviewed, visible change.

The check fails on two kinds of drift, not just one:

* a call not in the baseline exists today (a *new* blocking call -- the regression
  this script exists to catch); and
* a baseline entry no longer matches anything (a *stale* entry -- the call was fixed,
  renamed, or moved, and the baseline must be updated to say so explicitly).

That second rule is deliberate: an allowlist that only ever grows, and is never
checked against what it actually still matches, stops meaning anything. Making
staleness a failure is what keeps this a *closed* list rather than a drawer nothing
ever gets removed from.

Usage
-----
    scripts/check_offload_boundary.py                 # check mode (what CI runs)
    scripts/check_offload_boundary.py --update-baseline   # regenerate the baseline

``--update-baseline`` is a human action with a reviewable diff, exactly like
``ruff --fix``. CI and ``make check`` only ever run check mode.

Known limitations (so this isn't oversold): dynamic dispatch (``getattr(self.store,
name)(...)``) and aliasing (``s = self.store; s.get_run(x)``) are invisible to a
syntactic check. Grep across the tree before trusting this script's silence on either
pattern; as of this writing neither appears anywhere ``.store.`` does.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGETS = ("src/punty",)
BASELINE_MODULE_NAME = "offload_boundary_baseline"


class _ScopeVisitor(ast.NodeVisitor):
    """Walks one module, recording every direct call to `<expr>.store.<name>(...)`
    whose nearest enclosing function scope is `async def`."""

    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self.hits: list[tuple[int, str, str]] = []  # (line, qualname, call_label)
        self._qualname_stack: list[str] = []
        # Nearest-enclosing-function kind stack; None until we're inside some def.
        self._function_is_async_stack: list[bool] = []

    # -- scope bookkeeping -------------------------------------------------
    def _enter(self, name: str, *, is_function: bool, is_async: bool = False) -> None:
        self._qualname_stack.append(name)
        if is_function:
            self._function_is_async_stack.append(is_async)

    def _leave(self, *, is_function: bool) -> None:
        self._qualname_stack.pop()
        if is_function:
            self._function_is_async_stack.pop()

    def _qualname(self) -> str:
        return ".".join(self._qualname_stack) if self._qualname_stack else "<module>"

    def _in_async_function(self) -> bool:
        return bool(self._function_is_async_stack) and self._function_is_async_stack[-1]

    # -- scope-introducing nodes --------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node.name, is_function=False)
        self.generic_visit(node)
        self._leave(is_function=False)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node.name, is_function=True, is_async=False)
        self.generic_visit(node)
        self._leave(is_function=True)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._enter(node.name, is_function=True, is_async=True)
        self.generic_visit(node)
        self._leave(is_function=True)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._enter("<lambda>", is_function=True, is_async=False)
        self.generic_visit(node)
        self._leave(is_function=True)

    # -- the actual check -----------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        label = _store_call_label(node)
        if label is not None and self._in_async_function():
            self.hits.append((node.lineno, self._qualname(), label))
        self.generic_visit(node)


def _render(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_render(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return f"{_render(node.func)}(...)"
    if isinstance(node, ast.Subscript):
        return f"{_render(node.value)}[...]"
    return "<expr>"


def _store_call_label(node: ast.Call) -> str | None:
    """Return "<base>.store.<method>" if `node` calls a store method, else None.

    Two receiver shapes count, and the second was missed on the first pass:

    - an attribute chain ending in ``.store`` -- ``self.store.get_run(...)``;
    - a bare name ``store`` -- ``store.get_run(...)``, which is how every
      module-level helper that takes the store as a parameter spells it.

    Only the first was matched originally, so a whole spelling of the exact defect
    this script was commissioned to catch passed straight through it: eleven live
    blocking calls inside ``async def`` across two modules were invisible. A
    detector with a hole in it is worse than none, because the green result is
    read as coverage.

    A bare *reference* (``self.store.method`` with no call) still never reaches
    here -- that is an Attribute node, not a Call, and that remains the point.
    """

    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    owner = func.value
    if isinstance(owner, ast.Attribute) and owner.attr == "store":
        return f"{_render(owner.value)}.store.{func.attr}"
    if isinstance(owner, ast.Name) and owner.id == "store":
        return f"store.{func.attr}"
    return None


Key = tuple[str, str, str]  # (relpath, qualname, call_label)


def scan_detailed(targets: list[Path], *, repo_root: Path = REPO_ROOT) -> dict[Key, list[int]]:
    """Return every violation found under `targets`, keyed the same way the baseline
    is, each mapped to the line number(s) it occurs at (a call site can recur -- a
    retry loop, say -- so this is a list, not a single int).

    `repo_root` controls what violations are reported *relative to*; tests point it
    at an isolated fixture tree so the reported paths read the same way a real
    `src/punty/...` violation would, without touching this repository's own tree.
    """

    found: dict[Key, list[int]] = {}
    for target in targets:
        paths = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in paths:
            source = path.read_text(encoding="utf-8")
            try:
                tree = ast.parse(source, filename=str(path))
            except SyntaxError as exc:
                raise SystemExit(
                    f"check_offload_boundary: cannot parse {path} ({exc}); fix the "
                    "syntax error, this check does not skip unparseable files silently"
                ) from exc
            relpath = path.resolve().relative_to(repo_root).as_posix()
            visitor = _ScopeVisitor(relpath)
            visitor.visit(tree)
            for line, qualname, label in visitor.hits:
                found.setdefault((relpath, qualname, label), []).append(line)
    return found


def scan(targets: list[Path], *, repo_root: Path = REPO_ROOT) -> Counter[Key]:
    """Same as `scan_detailed`, collapsed to a multiset (what baseline comparison
    actually needs -- counts, not line numbers, since line numbers shift with
    unrelated edits and would make the baseline needlessly brittle)."""

    detailed = scan_detailed(targets, repo_root=repo_root)
    return Counter({key: len(lines) for key, lines in detailed.items()})


def _load_baseline() -> Counter[Key]:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        module = __import__(BASELINE_MODULE_NAME)
    except ModuleNotFoundError:
        return Counter()
    finally:
        sys.path.pop(0)
    return Counter({tuple(k): v for k, v in module.BASELINE.items()})


def _format_baseline_module(found: Counter[Key]) -> str:
    lines = [
        '"""Closed inventory of accepted `<expr>.store.<method>(...)` calls that run',
        "directly inside `async def` -- the C1 boundary described in",
        "`docs/implementation/PRODUCTION_HARDENING_AUDIT.md` and enforced by",
        "`scripts/check_offload_boundary.py` (read that script's docstring first).",
        "",
        "Generated by `scripts/check_offload_boundary.py --update-baseline` against",
        f"the tree at commit time -- {sum(found.values())} call sites across "
        f"{len({k[0] for k in found})} files, as of the last regeneration. Do not",
        "hand-edit entries in place: regenerate, then read the diff. A shrinking diff",
        "means a call site got offloaded (delete its entry); a growing diff means a",
        "new blocking call was added on purpose (keep it, and say why in the commit",
        "message, since nothing here otherwise records a *reason*, only a *fact*).",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "# (relative file path, qualified function name, call expression) -> count.",
        "BASELINE: dict[tuple[str, str, str], int] = {",
    ]
    for (relpath, qualname, label), count in sorted(found.items()):
        lines.append(f"    ({relpath!r}, {qualname!r}, {label!r}): {count},")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "paths",
        nargs="*",
        default=list(DEFAULT_TARGETS),
        help="files or directories to scan (default: src/punty)",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="regenerate offload_boundary_baseline.py from the current tree instead of checking",
    )
    args = parser.parse_args(argv)

    targets = [REPO_ROOT / p for p in args.paths]
    missing = [p for p in targets if not p.exists()]
    if missing:
        print(f"check_offload_boundary: no such path(s): {missing}", file=sys.stderr)
        return 2

    detailed = scan_detailed(targets)
    found = Counter({key: len(lines) for key, lines in detailed.items()})

    if args.update_baseline:
        baseline_path = Path(__file__).resolve().parent / f"{BASELINE_MODULE_NAME}.py"
        baseline_path.write_text(_format_baseline_module(found), encoding="utf-8")
        # Best-effort tidy-up so the emitted file already matches `ruff format`;
        # if this fails for any reason, `ruff format --check` in CI still catches
        # the drift, it just means a human has to run it once more locally.
        with contextlib.suppress(OSError, subprocess.CalledProcessError):
            subprocess.run(
                [sys.executable, "-m", "ruff", "format", str(baseline_path)],
                check=True,
                capture_output=True,
            )
        print(
            f"wrote {sum(found.values())} entries across {len({k[0] for k in found})} "
            f"files to {baseline_path.relative_to(REPO_ROOT)}; review the diff before "
            "committing it."
        )
        return 0

    baseline = _load_baseline()
    new_violations = found - baseline
    stale_entries = baseline - found

    if not new_violations and not stale_entries:
        print(f"check_offload_boundary: OK ({sum(found.values())} known sites, no drift)")
        return 0

    if new_violations:
        print(
            "check_offload_boundary: FAIL -- synchronous store call(s) run directly "
            "inside async def, not in the accepted baseline:",
            file=sys.stderr,
        )
        for (relpath, qualname, label), count in sorted(new_violations.items()):
            at_lines = ",".join(str(n) for n in detailed[(relpath, qualname, label)])
            print(
                f"  {relpath}:{at_lines}: {qualname}() calls {label}(...) directly ({count}x)",
                file=sys.stderr,
            )
        print(
            "  Fix: wrap it -- `await offload(<callable-ref>, ...)` for a single "
            "call, or move a transactional block into a plain `def` and "
            "`await offload_in_transaction(store, that_def, ...)` for a whole "
            "`with store.unit_of_work():` body. If this call must stay directly on "
            "the loop for a real reason (see AgentMessageBus.send for the pattern), "
            "record that reason in a comment at the call site, then run "
            "`scripts/check_offload_boundary.py --update-baseline` and commit the "
            "diff separately, with the reason in the commit message.",
            file=sys.stderr,
        )
    if stale_entries:
        print(
            "check_offload_boundary: FAIL -- baseline entries no longer match anything "
            "(the call was fixed, renamed, or moved -- update the baseline, don't leave "
            "stale rows behind):",
            file=sys.stderr,
        )
        for (relpath, qualname, label), count in sorted(stale_entries.items()):
            print(
                f"  {relpath}: {qualname}() no longer calls {label}(...) ({count}x expected)",
                file=sys.stderr,
            )
        print(
            "  Fix: run `scripts/check_offload_boundary.py --update-baseline` and "
            "commit the (shrinking) diff -- ideally in the same commit as the fix, so "
            "the baseline change is legible as a consequence of it.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
