"""The boundary between the async application and the synchronous store.

The store is entirely synchronous — 210 methods behind a *sync* psycopg pool —
and the API is FastAPI with ``async def`` handlers that called it directly. Every
query therefore ran on the event loop thread, so one query's latency was paid by
every other request, every SSE stream and every in-flight run. Measured against
an in-memory SQLite store under eight concurrent readers, the event loop's
scheduling delay was 20x worse at the median and 15x worse at the tail than the
same work offloaded; with PostgreSQL over a socket the gap scales with query
time.

The codebase already knew the pattern — ``asyncio.to_thread`` appears throughout
``workspace_git``, ``podman``, ``pty``, ``nats`` and ``projector`` — it simply was
not applied to the store.

Why an owned pool rather than ``asyncio.to_thread``: ``to_thread`` uses the
default loop executor, whose size is unrelated to the number of database
connections. Sizing the pool *to the connection pool* means a thread can always
make progress once scheduled, instead of occupying a worker while blocking on
``getconn``; and it keeps store work off the same executor that other blocking
calls (git, podman) share, so a slow subprocess cannot starve database access.

Usage keeps the call site explicit and typed::

    workspace = await offload(app.store.get_workspace, workspace_id)

rather than a dynamic proxy, which would erase the types that make the store's
contract checkable.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Protocol

_logger = logging.getLogger(__name__)


class TransactionalStore(Protocol):
    """The one thing :func:`offload_in_transaction` needs to know about a store.

    A structural type rather than ``SqlStore`` itself: this module is imported by
    the store package, so naming the class here would close an import cycle, and
    the guard genuinely depends on one attribute rather than on the 200-odd
    methods around it.

    It exists because the parameter used to be typed ``object`` and the check read
    ``getattr(store, "in_transaction", False)``. Passing something that merely
    *owns* a store -- ``offload_in_transaction(repository, _unit)`` instead of
    ``offload_in_transaction(repository.store, _unit)``, an easy slip when call
    sites are split between ``self.store``, ``self.repository.store`` and
    ``context.store`` -- type-checked cleanly and degraded the guard to a
    permanent ``False``: the unit still ran (the closure resolves the store
    itself), so nothing went red while the boundary stopped being checked. With
    this Protocol that slip is a mypy error at the call site.
    """

    @property
    def in_transaction(self) -> bool: ...


#: Matches the default PostgresStore pool. A thread beyond this count can only
#: queue on a connection, so more workers buy latency, not throughput.
DEFAULT_MAX_WORKERS = 10

_executor: ThreadPoolExecutor | None = None
_max_workers = DEFAULT_MAX_WORKERS


def configure_store_executor(max_workers: int) -> None:
    """Size the store executor. Call before the first ``offload``."""

    global _executor, _max_workers
    if _executor is not None:
        shutdown_store_executor()
    _max_workers = max(1, max_workers)


def _ensure_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(
            max_workers=_max_workers,
            thread_name_prefix="punty-store",
        )
    return _executor


class TransactionBoundaryViolation(RuntimeError):
    """Raised when an offload would split an open transaction across threads."""


async def offload[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run a synchronous store call off the event loop.

    The return type is preserved, so a converted call site keeps the same static
    contract it had when it blocked.

    **Offload at the transaction boundary, never inside it.** ``SqlStore`` keeps
    its connection and unit of work in a ``threading.local``, so a transaction
    opened on one thread is *invisible* on another — verified, not assumed. A
    ``unit_of_work`` block whose individual calls were each offloaded would
    therefore run each one on a different pool thread, each seeing no open
    transaction and silently opening its own: one atomic commit becomes N
    independent ones, with no error and quite possibly no failing test.

    Convert such a block by extracting the whole body into a synchronous function
    and offloading that once.
    """

    loop = asyncio.get_running_loop()
    executor = _ensure_executor()
    if kwargs:
        return await loop.run_in_executor(executor, lambda: fn(*args, **kwargs))
    return await loop.run_in_executor(executor, fn, *args)


async def offload_in_transaction[**P, T](
    store: TransactionalStore, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Offload work that opens its own transaction, refusing to nest inside one.

    The failure this prevents is silent, so it is worth an explicit check: if the
    caller already holds a transaction on *this* thread, moving the work to a
    worker abandons it rather than joining it.

    ``store`` is typed, and the attribute read directly, so that an argument
    without ``in_transaction`` is a type error rather than a guard that silently
    answers ``False`` forever.
    """

    if store.in_transaction:
        raise TransactionBoundaryViolation(
            "refusing to offload while a transaction is open on the calling thread; "
            "the worker thread cannot see it, so the work would open a second, "
            "independent transaction. Offload the whole transactional block instead."
        )
    return await offload(fn, *args, **kwargs)


def shutdown_store_executor(*, wait: bool = True) -> None:
    """Release the worker threads.

    Called from the application lifespan. ``wait`` is true by default because a
    store call in flight holds a database connection and, usually, an open
    transaction; dropping the thread would leak both.
    """

    global _executor
    executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=wait)


def store_executor_health() -> dict[str, object]:
    executor = _executor
    return {
        "configured_max_workers": _max_workers,
        "started": executor is not None,
        "threads": len(executor._threads) if executor is not None else 0,
    }


__all__ = [
    "DEFAULT_MAX_WORKERS",
    "TransactionBoundaryViolation",
    "TransactionalStore",
    "configure_store_executor",
    "offload",
    "offload_in_transaction",
    "shutdown_store_executor",
    "store_executor_health",
]
