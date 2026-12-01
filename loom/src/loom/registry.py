"""Agent-spec registry — versioned ``name → AgentSpec`` resolution (Slice 5).

The ADR-063 registry graduated from a flat ``name → spec`` table to a
**versioned** one: every registration carries a version string, each name has a
*default* version, and resolution is ``get(name)`` (the default) or
``get(name, version=...)`` (pinned). Swapping which version a name serves is
:func:`set_default` — a registry operation, so a spec version can be swapped
without touching the runtime or any existing subscriber (the worker keeps
calling the same ``registry.get(name)`` facade it always has).

The Slice-0 surface is preserved: :func:`get`, :func:`names`, and
``register(spec)`` keep their original call shapes (an unversioned
``register(spec)`` lands the spec at :data:`DEFAULT_VERSION` and makes it the
default — exactly the old replace semantics).

Two built-in demo specs ship (both at version ``"1"``):

- ``echo``  — offline (``model_id="stub"``); the deterministic demo agent.
- ``shell`` — a live agent (litellm ``qwen3-4b``) with the ``shell_exec`` tool.

CLI: :func:`register` also accepts a ``typer.Typer`` app and mounts the
``loom registry ...`` inspection sub-commands on it — the runtime's ``cli.py``
never needs editing to expose them (the registry stays subordinate; the runtime
opts in with one ``registry.register(app)`` call).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import overload

import typer

from loom.worker import DEFAULT_MODEL, STUB_MODEL, AgentSpec

#: Version assigned by an unversioned ``register(spec)`` (the Slice-0 shape).
DEFAULT_VERSION = "1"


@dataclass(frozen=True)
class RegisteredSpec:
    """One registered ``(spec, version)`` row + whether it is the name's default."""

    spec: AgentSpec
    version: str
    is_default: bool


#: name → version → spec. The registry truth.
_SPECS: dict[str, dict[str, AgentSpec]] = {}
#: name → the version :func:`get` serves when no version is pinned.
_DEFAULTS: dict[str, str] = {}


def _version_key(version: str) -> tuple[tuple[int, int] | tuple[int, str], ...]:
    """Sort key: numeric dotted segments sort numerically, others lexically."""
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in version.split("."))


# --------------------------------------------------------------------------- #
# Registration + resolution
# --------------------------------------------------------------------------- #


@overload
def register(spec: AgentSpec, /, *, version: str = ..., default: bool = ...) -> None: ...


@overload
def register(app: typer.Typer, /) -> None: ...


def register(
    obj: AgentSpec | typer.Typer,
    /,
    *,
    version: str = DEFAULT_VERSION,
    default: bool = True,
) -> None:
    """Register an :class:`AgentSpec` version, or mount the registry CLI.

    With an :class:`AgentSpec`: add (or replace) the spec at ``version``;
    ``default=True`` (the default) also makes that version the one an
    unpinned :func:`get` serves. ``register(spec)`` with no keywords is the
    original Slice-0 call shape and keeps its semantics.

    With a ``typer.Typer`` app: mount the ``registry`` sub-commands
    (``loom registry list`` / ``show``) — the seam by which the runtime CLI
    exposes registry inspection without this module editing ``cli.py``.
    """
    if isinstance(obj, typer.Typer):
        obj.add_typer(cli, name="registry")
        return
    by_version = _SPECS.setdefault(obj.name, {})
    by_version[version] = obj
    if default or obj.name not in _DEFAULTS:
        _DEFAULTS[obj.name] = version


def resolve(name: str, version: str | None = None) -> RegisteredSpec:
    """Resolve ``name`` (+ optional pinned ``version``) to its registry row.

    ``version=None`` serves the name's default version. Raises ``KeyError``
    with the known names/versions for an unknown name or version.
    """
    try:
        by_version = _SPECS[name]
    except KeyError:
        known = ", ".join(names()) or "(none)"
        raise KeyError(f"unknown agent spec {name!r}; known: {known}") from None
    picked = version if version is not None else _DEFAULTS[name]
    try:
        spec = by_version[picked]
    except KeyError:
        known = ", ".join(versions(name))
        raise KeyError(
            f"unknown version {picked!r} for agent spec {name!r}; known: {known}"
        ) from None
    return RegisteredSpec(spec=spec, version=picked, is_default=picked == _DEFAULTS[name])


def get(name: str, version: str | None = None) -> AgentSpec:
    """Return the registered spec — the default version, or a pinned one."""
    return resolve(name, version).spec


def names() -> list[str]:
    """Sorted list of registered spec names."""
    return sorted(_SPECS)


def versions(name: str) -> list[str]:
    """The registered versions of ``name``, sorted (numeric-aware)."""
    if name not in _SPECS:
        known = ", ".join(names()) or "(none)"
        raise KeyError(f"unknown agent spec {name!r}; known: {known}")
    return sorted(_SPECS[name], key=_version_key)


def set_default(name: str, version: str) -> None:
    """Swap which version an unpinned :func:`get` serves for ``name``.

    This is the version-swap operation: the runtime and every existing
    subscriber keep calling ``get(name)`` unchanged and receive the newly
    designated version. Raises ``KeyError`` if the version isn't registered.
    """
    if version not in _SPECS.get(name, {}):
        raise KeyError(
            f"cannot default {name!r} to unregistered version {version!r}; "
            f"known: {', '.join(versions(name)) if name in _SPECS else '(none)'}"
        )
    _DEFAULTS[name] = version


def unregister(name: str, version: str | None = None) -> None:
    """Remove one version of ``name`` (or, with ``version=None``, all of them).

    Removing the default version re-points the default at the highest
    remaining version; removing the last version drops the name entirely.
    Raises ``KeyError`` for an unknown name/version.
    """
    if name not in _SPECS:
        known = ", ".join(names()) or "(none)"
        raise KeyError(f"unknown agent spec {name!r}; known: {known}")
    if version is None:
        del _SPECS[name]
        del _DEFAULTS[name]
        return
    if version not in _SPECS[name]:
        raise KeyError(
            f"unknown version {version!r} for agent spec {name!r}; "
            f"known: {', '.join(versions(name))}"
        )
    del _SPECS[name][version]
    if not _SPECS[name]:
        del _SPECS[name]
        del _DEFAULTS[name]
        return
    if _DEFAULTS[name] == version:
        _DEFAULTS[name] = versions(name)[-1]


def list_specs() -> list[RegisteredSpec]:
    """Every registered ``(spec, version)`` row, sorted by name then version."""
    rows: list[RegisteredSpec] = []
    for name in names():
        for version in versions(name):
            rows.append(resolve(name, version))
    return rows


# --------------------------------------------------------------------------- #
# CLI — mounted onto the runtime app via ``register(app)``; cli.py untouched
# --------------------------------------------------------------------------- #

cli = typer.Typer(no_args_is_help=True, help="Inspect the versioned agent-spec registry.")


@cli.command("list")
def cli_list() -> None:
    """List every registered spec version (* marks each name's default)."""
    rows = list_specs()
    if not rows:
        typer.echo("(no agent specs registered)")
        return
    for row in rows:
        marker = "*" if row.is_default else " "
        tools = ", ".join(row.spec.tools) or "-"
        typer.echo(
            f"{marker} {row.spec.name}@{row.version}  model={row.spec.model_id}  tools=[{tools}]"
        )


@cli.command("show")
def cli_show(
    name: str = typer.Argument(..., help="Registered spec name."),
    version: str | None = typer.Option(None, "--version", "-v", help="Pin a version."),
) -> None:
    """Show one spec (its default version, or a pinned one)."""
    try:
        row = resolve(name, version)
    except KeyError as exc:
        typer.echo(str(exc.args[0]), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"name: {row.spec.name}")
    typer.echo(f"version: {row.version}{' (default)' if row.is_default else ''}")
    typer.echo(f"versions: {', '.join(versions(name))}")
    typer.echo(f"model: {row.spec.model_id}")
    typer.echo(f"tools: {', '.join(row.spec.tools) or '-'}")
    typer.echo(f"confirm_tools: {', '.join(row.spec.confirm_tools) or '-'}")
    typer.echo(f"system_prompt: {row.spec.system_prompt}")


# --------------------------------------------------------------------------- #
# Built-in demo specs (version "1")
# --------------------------------------------------------------------------- #

register(
    AgentSpec(
        name="echo",
        system_prompt=(
            "You are a minimal demo agent. Use the shell_exec tool once to echo a "
            "short greeting, then report what you observed and stop."
        ),
        tools=("shell_exec",),
        model_id=STUB_MODEL,
    )
)
register(
    AgentSpec(
        name="shell",
        system_prompt=(
            "You are a careful shell agent. When the user asks something answerable "
            "by a shell command, call shell_exec exactly once with a single safe, "
            "non-destructive command, then summarize the output and stop. Never run "
            "destructive commands."
        ),
        tools=("shell_exec",),
        model_id=DEFAULT_MODEL,
    )
)
