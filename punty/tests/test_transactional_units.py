"""Anything offloaded as a transactional unit must actually open a transaction —
and must do its persisting work *inside* it.

This exists because of a defect it would have caught. Converting Skill mutations
to offloaded closures replaced ``with store.unit_of_work():`` with
``def _unit():``, which removed the transaction rather than nesting it inside the
closure. Ten mutations then ran untransacted, every statement auto-committing, so
an approval could commit while the canonical event recording it did not.

Nine of the ten passed their tests. Only a test asserting the rollback property
found it — mypy and the full suite were green on broken atomicity, because
deleting a transaction is type-correct and most tests never crash mid-unit.

The first version of this guard was itself defective in the same family: it
asked whether a ``unit_of_work`` block existed *somewhere* in the offloaded
closure's subtree, which a half-converted unit (mutation lifted above the
``with``, event left inside), an untransacted fast path beside a transactional
slow path, and a decoy ``with self._some_lock:`` all satisfy. It also identified
the unit argument by scanning for an argument not literally spelled ``store``,
so renaming a local made it check the store instead of the unit and report
nothing. Five further shapes — a lambda unit, a keyword unit, a cross-module
unit, an aliased context manager, a new dispatcher wrapper — produced no finding
at all.

So this guard now asserts *enclosure*, not existence, resolves the unit by the
dispatcher's own signature, discovers dispatcher wrappers instead of hard-coding
them, and fails closed on anything it cannot read. Every one of those shapes is
written out in ``VIOLATING_SHAPES`` below and the guard is required to reject it:
per the rule this file was written under, a structural test that has not been
shown to fail is not yet a test.
"""

from __future__ import annotations

import ast
import pathlib
from dataclasses import dataclass, field

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "punty"

#: The one dispatcher that is a primitive rather than a wrapper: it is the thing
#: that moves a unit onto a worker thread. Every other dispatcher in the tree is
#: discovered from it (see :func:`_discover_dispatchers`), so adding a wrapper
#: does not silently create an unguarded seam.
ROOT_DISPATCHER = "offload_in_transaction"

#: Attribute names that read rather than persist. A call on a persistence-facing
#: receiver whose name is not one of these is treated as a mutation.
READ_PREFIXES = (
    "get_",
    "list_",
    "find_",
    "count_",
    "latest_",
    "exists",
    "has_",
    "is_",
    "verify_",
    "read_",
    "fetch_",
    "iter_",
    "search_",
    "describe_",
    "next_",
    "peek_",
    "resolve_",
    "select_",
    "load_",
    "lookup_",
    "snapshot_",
    "render_",
    "format_",
    "build_",
    "make_",
    "to_",
    "as_",
    "model_dump",
    "model_copy",
    "copy",
    "keys",
    "values",
    "items",
    "unit_of_work",
    "in_transaction",
)

#: Receiver expressions that reach durable state. Matched as a substring of any
#: dotted part, so ``sql_store``, ``self._store`` and ``self.repository.store``
#: are all recognised — renaming the local was one of the ways the previous guard
#: was disarmed.
PERSISTENCE_ROOTS = ("store", "repository", "journal", "events", "outbox", "projector")

#: Where the persistence vocabulary is derived from, so that a mutation routed
#: through a receiver this guard does not recognise as a store is still caught by
#: its *name*. Derived rather than listed: a guessed verb list either misses the
#: codebase's real method names or fires on ordinary Python (``parts.append``,
#: ``payload.update``), and a guard that cries wolf gets weakened rather than
#: fixed.
STORE_MODULE = ("store", "base.py")
STORE_CLASS = "SqlStore"

_FUNCTION = ast.FunctionDef | ast.AsyncFunctionDef
_CALLABLE = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


@dataclass(frozen=True)
class Violation:
    module: str
    line: int
    reason: str

    def __str__(self) -> str:  # pragma: no cover - only rendered on failure
        return f"{self.module}:{self.line} {self.reason}"


@dataclass
class _Module:
    name: str
    rel: str
    tree: ast.Module
    #: local name -> (dotted module, name in that module) for ``from x import y``
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)


@dataclass
class _Dispatcher:
    """A callable that runs a caller-supplied unit inside its own transaction."""

    name: str
    #: Index of the unit among a *call site's* positional arguments, i.e. the
    #: parameter's position in the def with ``self``/``cls`` discounted.
    index: int
    parameter: str


# -- reading the tree ---------------------------------------------------------------


def _load(root: pathlib.Path) -> dict[str, _Module]:
    package = root.name
    modules: dict[str, _Module] = {}
    for path in sorted(root.rglob("*.py")):
        dotted = ".".join((package, *path.relative_to(root).with_suffix("").parts))
        dotted = dotted.removesuffix(".__init__")
        module = _Module(
            name=dotted,
            rel=str(path.relative_to(root.parent)),
            tree=ast.parse(path.read_text()),
        )
        for node in ast.walk(module.tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
                for alias in node.names:
                    module.imports[alias.asname or alias.name] = (node.module, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level > 0:
                base = dotted.rsplit(".", node.level)[0] if "." in dotted else package
                target = f"{base}.{node.module}" if node.module else base
                for alias in node.names:
                    module.imports[alias.asname or alias.name] = (target, alias.name)
        modules[dotted] = module
    return modules


def _own_body(node: ast.AST) -> list[ast.AST]:
    """Every node lexically in ``node``, not descending into a nested callable.

    A nested ``def`` does not run where it is written, so its statements are not
    part of this function's execution and must not be judged against this
    function's transaction. The ``def`` node itself is kept, because that is what
    makes a closure resolvable from the scope that dispatches it.
    """

    collected: list[ast.AST] = []

    def walk(current: ast.AST) -> None:
        for child in ast.iter_child_nodes(current):
            collected.append(child)
            if not isinstance(child, _CALLABLE):
                walk(child)

    walk(node)
    return collected


def _functions(module: _Module) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    found: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for node in ast.walk(module.tree):
        if isinstance(node, _FUNCTION):
            found.setdefault(node.name, []).append(node)
    return found


def _enclosing(module: _Module) -> dict[int, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Innermost enclosing function of every node in the module.

    Names are resolved through this chain rather than by bare name across the
    module, because ten of these closures are all called ``_unit``: resolving by
    name lets one that opens a transaction stand in for a sibling that does not,
    which is precisely how the first version of this guard passed against the
    defect it was written for.
    """

    owner: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in ast.walk(module.tree):
        if not isinstance(node, _FUNCTION):
            continue
        for child in _own_body(node):
            owner.setdefault(id(child), node)
    return owner


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Parameter names as a *call site* sees them, so ``self`` is discounted."""

    args = function.args
    names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    return names[1:] if names and names[0] in {"self", "cls"} else names


# -- the transaction itself ---------------------------------------------------------


def _is_unit_of_work(expression: ast.expr) -> bool:
    """``store.unit_of_work()`` — the call, not merely the substring.

    The substring test this replaced accepted ``with self._unit_of_work_lock:``,
    a plain ``threading.Lock``, as proof of a database transaction.
    """

    return (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr == "unit_of_work"
    )


def _transaction_blocks(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    return [
        node
        for node in _own_body(function)
        if isinstance(node, ast.With | ast.AsyncWith)
        and any(_is_unit_of_work(item.context_expr) for item in node.items)
    ]


def _store_mutators(root: pathlib.Path) -> frozenset[str]:
    """Every ``SqlStore`` method that is not a read."""

    path = root.joinpath(*STORE_MODULE)
    if not path.exists():
        return frozenset()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ClassDef) and node.name == STORE_CLASS:
            return frozenset(
                child.name
                for child in node.body
                if isinstance(child, _FUNCTION)
                and not child.name.startswith("_")
                and not child.name.startswith(READ_PREFIXES)
            )
    return frozenset()


def _persists(call: ast.Call, mutators: frozenset[str]) -> bool:
    if not isinstance(call.func, ast.Attribute):
        return False
    attribute = call.func.attr
    if attribute in mutators:
        return True
    receiver = ast.unparse(call.func.value)
    touches_state = any(root in part for part in receiver.split(".") for root in PERSISTENCE_ROOTS)
    return touches_state and not attribute.startswith(READ_PREFIXES)


def _unit_violations(
    module: _Module,
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    site: ast.Call,
    scope: str,
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
    mutators: frozenset[str],
) -> list[Violation]:
    """Every way ``function`` fails to be a transactional unit."""

    blocks = _transaction_blocks(function)
    if not blocks:
        return [
            Violation(
                module.rel,
                site.lineno,
                f"{scope} offloads {function.name}() (defined at line {function.lineno}) "
                "as a transactional unit, but it never opens store.unit_of_work() — its "
                "statements would each auto-commit, so a mutation could land without "
                "its canonical event",
            )
        ]

    enclosed = {
        id(node) for block in blocks for statement in block.body for node in ast.walk(statement)
    }
    violations: list[Violation] = []
    for node in _own_body(function):
        if not isinstance(node, ast.Call) or id(node) in enclosed:
            continue
        if _persists(node, mutators):
            violations.append(
                Violation(
                    module.rel,
                    node.lineno,
                    f"{ast.unparse(node)[:70]!r} runs in {function.name}() outside the "
                    "store.unit_of_work() block, so it commits on its own — the "
                    "mutation and the event recording it are no longer atomic",
                )
            )
        elif isinstance(node.func, ast.Name):
            # A helper called outside the transaction that itself persists is the
            # same defect one call deep.
            for helper in functions.get(node.func.id, []):
                if helper is function:
                    continue
                if any(
                    isinstance(n, ast.Call) and _persists(n, mutators) for n in _own_body(helper)
                ):
                    violations.append(
                        Violation(
                            module.rel,
                            node.lineno,
                            f"{function.name}() calls {node.func.id}(), which persists, "
                            "outside its store.unit_of_work() block",
                        )
                    )
                    break
    return violations


# -- who dispatches, and what ------------------------------------------------------


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _unit_argument(call: ast.Call, dispatcher: _Dispatcher) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == dispatcher.parameter:
            return keyword.value
    if len(call.args) > dispatcher.index:
        return call.args[dispatcher.index]
    return None


def _discover_dispatchers(modules: dict[str, _Module]) -> dict[str, _Dispatcher]:
    """Find every callable that forwards a caller-supplied unit to a dispatcher.

    Hard-coding the names let a new wrapper introduce an unguarded seam. Instead
    the primitive is the seed and wrappers are derived transitively, so
    ``SkillEventEmitter.commit_and_publish`` is found rather than listed.
    """

    dispatchers: dict[str, _Dispatcher] = {}
    for module in modules.values():
        for node in ast.walk(module.tree):
            if isinstance(node, _FUNCTION) and node.name == ROOT_DISPATCHER:
                # (store, fn, *args) — the unit is the second visible parameter.
                parameters = _parameters(node)
                dispatchers[node.name] = _Dispatcher(node.name, 1, parameters[1])
    if not dispatchers:
        return {}

    changed = True
    while changed:
        changed = False
        for module in modules.values():
            for node in ast.walk(module.tree):
                if not isinstance(node, _FUNCTION) or node.name in dispatchers:
                    continue
                parameters = _parameters(node)
                for call in (c for c in _own_body(node) if isinstance(c, ast.Call)):
                    known = dispatchers.get(_called_name(call) or "")
                    if known is None:
                        continue
                    argument = _unit_argument(call, known)
                    if isinstance(argument, ast.Name) and argument.id in parameters:
                        dispatchers[node.name] = _Dispatcher(
                            node.name,
                            parameters.index(argument.id),
                            argument.id,
                        )
                        changed = True
                        break
    return dispatchers


def _visible_definition(
    module: _Module,
    call: ast.Call,
    name: str,
    owner: dict[int, ast.FunctionDef | ast.AsyncFunctionDef],
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The definition a bare name refers to at this call site.

    The innermost enclosing scope wins, exactly as Python resolves it, so a
    sibling closure of the same name cannot stand in for this one.
    """

    del module  # resolution is lexical; the module is only the fallback scope
    scope = owner.get(id(call))
    while scope is not None:
        nested = [n for n in _own_body(scope) if isinstance(n, _FUNCTION) and n.name == name]
        if nested:
            return nested
        scope = owner.get(id(scope))
    return [n for n in functions.get(name, []) if id(n) not in owner]


def _resolve_unit(
    modules: dict[str, _Module],
    module: _Module,
    call: ast.Call,
    argument: ast.expr,
    dispatcher: _Dispatcher,
    owner: dict[int, ast.FunctionDef | ast.AsyncFunctionDef],
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> tuple[list[ast.FunctionDef | ast.AsyncFunctionDef], _Module, Violation | None]:
    def unreadable(reason: str) -> tuple[list, _Module, Violation]:
        return [], module, Violation(module.rel, call.lineno, reason)

    if isinstance(argument, ast.Lambda):
        return unreadable(
            "passes a lambda as the transactional unit; a lambda cannot contain a "
            "with-statement, so it can never open store.unit_of_work()"
        )

    name: str | None = None
    if isinstance(argument, ast.Name):
        enclosing = owner.get(id(call))
        if enclosing is not None and argument.id in _parameters(enclosing):
            # This call site is itself a dispatcher forwarding its unit; the real
            # units are checked at the wrapper's own call sites.
            return [], module, None
        name = argument.id
    elif isinstance(argument, ast.Attribute):
        root = argument.value
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name) and root.id not in {"self", "cls"}:
            imported = module.imports.get(root.id)
            if imported is not None:
                target = modules.get(imported[0])
                if target is not None:
                    return _functions(target).get(argument.attr, []), target, None
        name = argument.attr
    else:
        return unreadable(
            f"passes {ast.unparse(argument)[:60]!r} as the transactional unit, which "
            "this guard cannot resolve to a definition it can read; a unit whose "
            "transaction cannot be verified is refused rather than skipped"
        )

    local = _visible_definition(module, call, name, owner, functions)
    if local:
        return local, module, None

    imported = module.imports.get(name)
    if imported is not None:
        target = modules.get(imported[0])
        if target is not None:
            found = _functions(target).get(imported[1], [])
            if found:
                return found, target, None
        return unreadable(
            f"offloads {name}(), imported from {imported[0]!r}, which this guard "
            "cannot read; a unit whose transaction cannot be verified is refused"
        )

    return unreadable(
        f"offloads {name}() as a transactional unit, but no definition of it is "
        f"readable from {module.rel}; a unit whose transaction cannot be verified "
        "is refused rather than skipped"
    )


@dataclass
class Report:
    violations: list[Violation]
    dispatchers: dict[str, _Dispatcher]
    sites: list[tuple[str, int, str]]
    mutators: frozenset[str]


def analyse(root: pathlib.Path) -> Report:
    modules = _load(root)
    dispatchers = _discover_dispatchers(modules)
    mutators = _store_mutators(root)
    violations: list[Violation] = []
    sites: list[tuple[str, int, str]] = []

    for module in modules.values():
        owner = _enclosing(module)
        functions = _functions(module)
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call):
                continue
            dispatcher = dispatchers.get(_called_name(node) or "")
            if dispatcher is None:
                continue
            argument = _unit_argument(node, dispatcher)
            if argument is None:
                violations.append(
                    Violation(
                        module.rel,
                        node.lineno,
                        f"calls {dispatcher.name}() with no {dispatcher.parameter!r} "
                        "argument this guard can find",
                    )
                )
                continue
            units, home, failure = _resolve_unit(
                modules, module, node, argument, dispatcher, owner, functions
            )
            if failure is not None:
                violations.append(failure)
                continue
            if not units:
                continue
            sites.append((module.rel, node.lineno, ast.unparse(argument)))
            home_functions = functions if home is module else _functions(home)
            caller = owner.get(id(node))
            scope = f"{caller.name}()" if caller is not None else "module scope"
            for unit in units:
                violations.extend(
                    _unit_violations(home, unit, node, scope, home_functions, mutators)
                )
    return Report(violations, dispatchers, sites, mutators)


# -- the guard ----------------------------------------------------------------------


def test_every_offloaded_transactional_unit_encloses_its_writes() -> None:
    report = analyse(SRC)
    assert not report.violations, "\n".join(str(v) for v in report.violations)


def test_the_guard_sees_the_dispatch_sites_it_is_meant_to_check() -> None:
    """A structural test that matches nothing would pass forever and prove nothing."""

    report = analyse(SRC)
    assert len(report.sites) >= 15, (
        f"only {len(report.sites)} transactional units resolved; dispatcher discovery "
        "has probably drifted"
    )


def test_dispatcher_wrappers_are_discovered_rather_than_listed() -> None:
    """The wrapper list was hand-maintained, so a new wrapper was unguarded by default.

    ``commit_and_publish`` is not named anywhere in this file; it must fall out of
    following ``offload_in_transaction`` through the code that wraps it.
    """

    report = analyse(SRC)
    assert "commit_and_publish" in report.dispatchers
    assert report.dispatchers["commit_and_publish"].parameter == "work"
    assert report.dispatchers["commit_and_publish"].index == 1


def test_the_persistence_vocabulary_is_still_being_read() -> None:
    """Rule two of ``_persists`` is only as good as the names it derives.

    If ``SqlStore`` moves, the derived set silently empties and mutations routed
    through an unrecognised receiver stop being recognised at all.
    """

    report = analyse(SRC)
    assert len(report.mutators) >= 50, (
        f"only {len(report.mutators)} store mutators derived; SqlStore has probably "
        f"moved out of {'/'.join(STORE_MODULE)}"
    )
    assert {"update_task", "append_event", "create_approval"} <= report.mutators
    # ...and reads must not be in it, or every read outside a transaction would be
    # reported as a lost mutation and the guard would be turned off for noise.
    assert not {"get_task", "list_tasks", "latest_event_sequence"} & report.mutators


# -- falsification: every shape that used to slip past ------------------------------

_PROLOGUE = """
from punty.store.executor import offload_in_transaction


class Service:
    def __init__(self, store):
        self.store = store
        self._store = store
        self._unit_of_work_lock = None
"""

#: Each entry is a module body that MUST be rejected. Every one of them was
#: verified to pass the previous version of this guard. What each one has to be
#: rejected *for* is pinned in ``EXPECTED_FINDING`` below, because "something was
#: flagged" would be satisfied by an unrelated finding elsewhere in the fixture.
VIOLATING_SHAPES: dict[str, str] = {
    # The C6 defect verbatim: the transaction is gone.
    "no_transaction_at_all": """
    async def rename_task(self, task_id, title):
        def _unit():
            task = self.store.update_task(task_id, title=title)
            event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # Half-converted: the mutation is lifted above the with, the event stays inside.
    "mutation_lifted_above_the_transaction": """
    async def rename_task(self, task_id, title):
        def _unit():
            task = self.store.update_task(task_id, title=title)
            with self.store.unit_of_work():
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # An untransacted fast path beside a transactional slow path.
    "untransacted_fast_path": """
    async def rename_task(self, task_id, changes):
        def _unit():
            if set(changes) == {"title"}:
                current = self.store.get_task(task_id)
                return self.store.update_task(task_id, title=changes["title"]), None
            with self.store.unit_of_work():
                task = self.store.update_task(task_id, **changes)
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # A transaction that exists only to satisfy the guard.
    "decoy_transaction_in_a_dead_branch": """
    async def rename_task(self, task_id, title):
        def _unit():
            if False:
                with self.store.unit_of_work():
                    pass
            task = self.store.update_task(task_id, title=title)
            return task, None

        return await offload_in_transaction(self.store, _unit)
""",
    # A lock is not a transaction, but it does contain the substring.
    "lock_named_like_a_transaction": """
    async def rename_task(self, task_id, title):
        def _unit():
            with self._unit_of_work_lock:
                task = self.store.update_task(task_id, title=title)
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # The context manager is real but bound to a name first, so nothing can be
    # shown about what the block is; refused rather than assumed.
    "aliased_context_manager": """
    async def rename_task(self, task_id, title):
        def _unit():
            transaction = self.store.unit_of_work()
            with transaction:
                task = self.store.update_task(task_id, title=title)
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # The store under any other local name used to make the guard check the store
    # and never look at the unit.
    "store_passed_under_another_name": """
    async def rename_task(self, sql_store, task_id, title):
        def _unit():
            task = sql_store.update_task(task_id, title=title)
            return task, None

        return await offload_in_transaction(sql_store, _unit)
""",
    "store_passed_as_a_private_attribute": """
    async def rename_task(self, task_id, title):
        def _unit():
            task = self._store.update_task(task_id, title=title)
            return task, None

        return await offload_in_transaction(self._store, _unit)
""",
    # A lambda cannot open a transaction at all.
    "lambda_unit": """
    async def rename_task(self, task_id, title):
        return await offload_in_transaction(
            self.store, lambda: self.store.update_task(task_id, title=title)
        )
""",
    # Passed by keyword, which the positional-only scan never saw.
    "unit_passed_by_keyword": """
    async def rename_task(self, task_id, title):
        def _unit():
            task = self.store.update_task(task_id, title=title)
            return task, None

        return await offload_in_transaction(self.store, fn=_unit)
""",
    # A unit whose definition is not readable from here.
    "unit_resolved_at_runtime": """
    async def rename_task(self, task_id, title):
        return await offload_in_transaction(self.store, self._units["rename"])
""",
    # A helper that persists, called outside the transaction.
    "persisting_helper_called_outside": """
    async def rename_task(self, task_id, title):
        def _write(task_id, title):
            return self.store.update_task(task_id, title=title)

        def _unit():
            task = _write(task_id, title)
            with self.store.unit_of_work():
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # The mutation is routed through a receiver with no store-ish name at all, so
    # only the *method* identifies it as persistence.
    "mutation_through_an_unrecognised_receiver": """
    async def rename_task(self, task_id, title):
        def _unit():
            task = self._writer.update_task(task_id, title=title)
            with self.store.unit_of_work():
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)
""",
    # One same-named closure opening a transaction used to launder a sibling that
    # does not; resolution is now lexical, so the sibling is judged on its own.
    "one_of_two_same_named_closures": """
    async def rename_task(self, task_id, title):
        def _unit():
            with self.store.unit_of_work():
                return self.store.update_task(task_id, title=title), None

        return await offload_in_transaction(self.store, _unit)

    async def retitle_run(self, run_id, title):
        def _unit():
            return self.store.update_run(run_id, title=title), None

        return await offload_in_transaction(self.store, _unit)
""",
}

#: What each shape must be rejected *for*, and how many findings it must produce.
#: Pinning the count is what stops a shape from being "caught" by a finding about
#: some unrelated line — and, for the same-named closures, proves the compliant
#: sibling is not swept up with the offending one.
EXPECTED_FINDING: dict[str, str] = {
    "no_transaction_at_all": "never opens store.unit_of_work()",
    "mutation_lifted_above_the_transaction": "self.store.update_task(task_id, title=title)",
    "untransacted_fast_path": "self.store.update_task(task_id, title=changes['title'])",
    "decoy_transaction_in_a_dead_branch": "self.store.update_task(task_id, title=title)",
    "lock_named_like_a_transaction": "never opens store.unit_of_work()",
    "aliased_context_manager": "never opens store.unit_of_work()",
    "store_passed_under_another_name": "never opens store.unit_of_work()",
    "store_passed_as_a_private_attribute": "never opens store.unit_of_work()",
    "lambda_unit": "passes a lambda as the transactional unit",
    "unit_passed_by_keyword": "never opens store.unit_of_work()",
    "unit_resolved_at_runtime": "cannot resolve to a definition it can read",
    "persisting_helper_called_outside": "calls _write(), which persists",
    "mutation_through_an_unrecognised_receiver": "self._writer.update_task(task_id, title=title)",
    "one_of_two_same_named_closures": "retitle_run() offloads _unit()",
}

#: A new wrapper around the primitive must be discovered, not silently unguarded.
_WRAPPER_MODULE = """
from punty.store.executor import offload_in_transaction


async def commit_atomically(store, unit):
    return await offload_in_transaction(store, unit)
"""

_WRAPPER_CALLER = """
from punty.dispatch import commit_atomically


class Service:
    def __init__(self, store):
        self.store = store

    async def rename_task(self, task_id, title):
        def _unit():
            return self.store.update_task(task_id, title=title), None

        return await commit_atomically(self.store, _unit)
"""

#: The unit lives in another module. Resolving it is the correct outcome; the
#: guard must follow the import and then reject the missing transaction.
_SHARED_UNIT_MODULE = """
def shared_unit(store, task_id, title):
    return store.update_task(task_id, title=title)
"""

_SHARED_UNIT_CALLER = """
from punty.shared import shared_unit
from punty.store.executor import offload_in_transaction


class Service:
    def __init__(self, store):
        self.store = store

    async def rename_task(self, task_id, title):
        return await offload_in_transaction(self.store, shared_unit, self.store, task_id, title)
"""

_COMPLIANT = """
    async def rename_task(self, task_id, title):
        def _unit():
            with self.store.unit_of_work():
                task = self.store.update_task(task_id, title=title)
                event = self.store.append_event(task)
            return task, event

        return await offload_in_transaction(self.store, _unit)

    async def read_only(self, task_id):
        def _unit():
            try:
                with self.store.unit_of_work():
                    return self.store.get_task(task_id)
            except RuntimeError:
                return self.store.get_task(task_id)

        return await offload_in_transaction(self.store, _unit)
"""


def _tree(tmp_path: pathlib.Path, **modules: str) -> pathlib.Path:
    """A miniature package containing the primitive plus the modules given."""

    root = tmp_path / "punty"
    (root / "store").mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "store" / "__init__.py").write_text("")
    (root / "store" / "executor.py").write_text(
        "async def offload_in_transaction(store, fn, *args, **kwargs):\n"
        "    return fn(*args, **kwargs)\n"
    )
    # The persistence vocabulary is read from here, exactly as it is from the real
    # tree, so a fixture cannot pass by having no vocabulary to check against.
    (root / "store" / "base.py").write_text(
        "class SqlStore:\n"
        "    def get_task(self, task_id): ...\n"
        "    def update_task(self, task_id, **changes): ...\n"
        "    def update_run(self, run_id, **changes): ...\n"
        "    def append_event(self, request): ...\n"
    )
    for name, source in modules.items():
        path = root / f"{name}.py"
        path.write_text(source)
    return root


@pytest.mark.parametrize("shape", sorted(VIOLATING_SHAPES))
def test_the_guard_rejects_every_shape_that_used_to_evade_it(
    shape: str, tmp_path: pathlib.Path
) -> None:
    root = _tree(tmp_path, service=_PROLOGUE + VIOLATING_SHAPES[shape])
    report = analyse(root)
    assert report.violations, (
        f"{shape!r} offloads a unit whose writes are not inside a transaction, and "
        "the guard did not notice"
    )
    assert len(report.violations) == 1, (
        f"{shape!r} should produce exactly one finding; got:\n"
        + "\n".join(str(v) for v in report.violations)
    )
    assert EXPECTED_FINDING[shape] in report.violations[0].reason, (
        f"{shape!r} was rejected, but for the wrong thing: {report.violations[0]}"
    )


def test_every_violating_shape_declares_what_it_must_be_rejected_for() -> None:
    """A shape added without an expected finding would be checked only shallowly."""

    assert set(VIOLATING_SHAPES) == set(EXPECTED_FINDING)


def test_the_guard_accepts_a_correctly_written_unit(tmp_path: pathlib.Path) -> None:
    """Rejecting everything would be as useless as rejecting nothing."""

    root = _tree(tmp_path, service=_PROLOGUE + _COMPLIANT)
    report = analyse(root)
    assert not report.violations, "\n".join(str(v) for v in report.violations)
    assert len(report.sites) == 2


def test_a_new_dispatcher_wrapper_is_guarded_without_being_listed(
    tmp_path: pathlib.Path,
) -> None:
    root = _tree(tmp_path, dispatch=_WRAPPER_MODULE, service=_WRAPPER_CALLER)
    report = analyse(root)
    assert "commit_atomically" in report.dispatchers
    assert report.violations, "a unit dispatched through a new wrapper went unchecked"


def test_a_unit_imported_from_another_module_is_followed(tmp_path: pathlib.Path) -> None:
    root = _tree(tmp_path, shared=_SHARED_UNIT_MODULE, service=_SHARED_UNIT_CALLER)
    report = analyse(root)
    assert report.violations, "a cross-module unit was skipped instead of read"
    assert any("shared_unit" in violation.reason for violation in report.violations)
