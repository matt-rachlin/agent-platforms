"""The transaction-boundary guard must not be able to answer ``False`` by accident.

``offload_in_transaction(store, work)`` refuses to move work onto a pool thread
while the calling thread holds a transaction, because ``SqlStore`` keeps its
connection in a ``threading.local`` and the worker would silently open a second,
independent one. The subject of that check used to be typed ``object`` and read
with ``getattr(store, "in_transaction", False)``, which made the guard degrade
silently for any argument that is not a store::

    await offload_in_transaction(repository, _unit)      # not repository.store

The unit still runs -- the closure resolves the store itself -- so nothing goes
red, while the boundary stops being checked. That is the M3 shape: a correct
guard that quietly stops guarding.

Both halves of the fix are bound here:

* **runtime** -- the attribute is read directly, so a subject without
  ``in_transaction`` raises ``AttributeError`` instead of being waved through;
* **static** -- the parameter is a Protocol, so the same slip is a type error at
  the call site. That half has no runtime behaviour to observe, so it is checked
  by running the project's own type checker over a snippet, the same way
  ``tests/test_check_offload_boundary.py`` runs the project's own AST checker.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

import punty
from punty.store.executor import offload_in_transaction, shutdown_store_executor

SRC_ROOT = Path(punty.__file__).resolve().parent.parent


class _NotAStore:
    """A container that *owns* a store rather than being one -- the real slip."""

    def __init__(self) -> None:
        self.store = object()


class _IdleStore:
    """The minimum a store must expose for the boundary check."""

    in_transaction = False


class _BusyStore:
    in_transaction = True


def test_a_subject_without_in_transaction_is_refused_loudly() -> None:
    """``getattr(..., False)`` accepted this and ran the unit with no guard."""

    ran: list[str] = []

    async def scenario() -> None:
        with pytest.raises(AttributeError, match="in_transaction"):
            await offload_in_transaction(
                _NotAStore(),  # type: ignore[arg-type]  # the slip under test
                lambda: ran.append("unit"),
            )

    try:
        asyncio.run(scenario())
    finally:
        shutdown_store_executor()

    assert ran == [], "the unit ran behind an unchecked boundary"


def test_the_guard_still_passes_and_refuses_on_a_real_subject() -> None:
    """The control: reading the attribute directly did not break either verdict."""

    from punty.store.executor import TransactionBoundaryViolation

    ran: list[str] = []

    async def scenario() -> None:
        await offload_in_transaction(_IdleStore(), lambda: ran.append("unit"))
        with pytest.raises(TransactionBoundaryViolation):
            await offload_in_transaction(_BusyStore(), lambda: ran.append("nope"))

    try:
        asyncio.run(scenario())
    finally:
        shutdown_store_executor()

    assert ran == ["unit"]


def _mypy(snippet: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    source = tmp_path / "boundary_subject.py"
    source.write_text(snippet, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-incremental",
            f"--cache-dir={tmp_path / 'cache'}",
            str(source),
        ],
        capture_output=True,
        text=True,
        # The tree under test, not whatever copy is installed in the environment.
        env={**os.environ, "MYPYPATH": str(SRC_ROOT)},
        check=False,
    )


_SLIP = """
from punty.store.executor import offload_in_transaction


class Repository:
    def __init__(self) -> None:
        self.store: object = object()


async def go(repository: Repository) -> None:
    await offload_in_transaction(repository, lambda: None)
"""

_CORRECT = """
from punty.store.executor import TransactionalStore, offload_in_transaction


class Repository:
    def __init__(self, store: TransactionalStore) -> None:
        self.store = store


async def go(repository: Repository) -> None:
    await offload_in_transaction(repository.store, lambda: None)
"""


def test_mypy_rejects_a_boundary_subject_that_is_not_a_store(tmp_path: Path) -> None:
    """With ``store: object`` this snippet type-checked cleanly. It must not."""

    result = _mypy(_SLIP, tmp_path)

    assert result.returncode != 0, f"mypy accepted the slip:\n{result.stdout}{result.stderr}"
    assert "offload_in_transaction" in result.stdout
    assert "TransactionalStore" in result.stdout


def test_mypy_accepts_the_correct_boundary_subject(tmp_path: Path) -> None:
    """The control, so the assertion above discriminates rather than always failing."""

    result = _mypy(_CORRECT, tmp_path)

    assert result.returncode == 0, f"{result.stdout}{result.stderr}"


def test_mypy_rejects_the_same_slip_through_commit_and_publish(tmp_path: Path) -> None:
    """``SkillEventEmitter.commit_and_publish`` wraps the same guard and had the same hole.

    Its five call sites all read ``self.repository.store``, which is exactly the
    expression the slip drops.
    """

    snippet = """
from punty.events.models import EventEnvelope
from punty.skills.eventing import SkillEventEmitter


class Repository:
    def __init__(self) -> None:
        self.store: object = object()


async def go(emitter: SkillEventEmitter, repository: Repository) -> None:
    def unit() -> tuple[int, list[EventEnvelope]]:
        return 1, []

    await emitter.commit_and_publish(repository, unit)
"""
    result = _mypy(snippet, tmp_path)

    assert result.returncode != 0, f"mypy accepted the slip:\n{result.stdout}{result.stderr}"
    assert "commit_and_publish" in result.stdout
