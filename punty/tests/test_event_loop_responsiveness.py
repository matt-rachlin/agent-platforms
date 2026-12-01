"""The event loop must stay responsive while the store is doing work.

The store is synchronous and the API is async. Calling it directly from an
``async def`` handler runs every query on the loop thread, so one caller's query
latency is paid by every other request, every SSE stream and every in-flight run.

This is a regression barrier for that class of defect: it measures the loop's own
scheduling delay under concurrent store load and fails if it degrades toward the
blocking profile. The audit measured 20x worse median and 15x worse tail for the
blocking arrangement on an in-memory SQLite store; with PostgreSQL over a socket
the gap scales with query time.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from punty.store.executor import offload, shutdown_store_executor

HEARTBEAT_S = 0.005
SAMPLE_WINDOW_S = 1.5
CONCURRENT_READERS = 8

#: The loop may fall this far behind its own schedule while the store is busy.
#: Generous enough not to be flaky on a loaded machine, tight enough that a
#: reintroduced blocking call — which pins the loop for the whole query — trips it.
MAX_MEDIAN_LAG_MS = 4.0


async def _heartbeat(stop: asyncio.Event, lags: list[float]) -> None:
    while not stop.is_set():
        start = time.perf_counter()
        await asyncio.sleep(HEARTBEAT_S)
        lags.append((time.perf_counter() - start - HEARTBEAT_S) * 1000.0)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


@pytest.mark.asyncio
async def test_offloaded_store_reads_keep_the_loop_responsive(harness_env) -> None:
    from punty.api.app import build_state

    state = build_state()
    stop = asyncio.Event()
    lags: list[float] = []
    queries = 0

    async def reader() -> None:
        nonlocal queries
        while not stop.is_set():
            await offload(state.store.list_workspaces)
            queries += 1

    tasks = [
        asyncio.create_task(_heartbeat(stop, lags)),
        *[asyncio.create_task(reader()) for _ in range(CONCURRENT_READERS)],
    ]
    await asyncio.sleep(SAMPLE_WINDOW_S)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    shutdown_store_executor()

    assert queries > 0, "no store work ran, so the measurement proves nothing"
    assert lags, "no heartbeat samples collected"
    median = _percentile(lags, 0.5)
    assert median <= MAX_MEDIAN_LAG_MS, (
        f"event loop fell {median:.2f}ms behind its {HEARTBEAT_S * 1000:.0f}ms schedule "
        f"under {CONCURRENT_READERS} concurrent store readers across {queries} queries; "
        "a synchronous store call has most likely been reintroduced on the loop"
    )


@pytest.mark.asyncio
async def test_offload_preserves_return_values_and_exceptions() -> None:
    """The boundary must be transparent, or call sites change meaning when converted."""

    def add(left: int, right: int, *, scale: int = 1) -> int:
        return (left + right) * scale

    assert await offload(add, 2, 3) == 5
    assert await offload(add, 2, 3, scale=10) == 50

    def explode() -> None:
        raise ValueError("store failure")

    with pytest.raises(ValueError, match="store failure"):
        await offload(explode)

    shutdown_store_executor()


# --- transaction boundary ----------------------------------------------------------


def test_a_transaction_is_invisible_to_an_offloaded_call(harness_env) -> None:
    """The fact that makes mechanical conversion of the store unsafe.

    ``SqlStore`` keeps its connection and unit of work in a ``threading.local``.
    Offloading the individual calls inside a ``unit_of_work`` would place each on a
    different worker thread, each seeing no open transaction and opening its own —
    one atomic commit silently becoming several. This pins the fact so the rule in
    ``punty.store.executor`` cannot quietly stop being true.
    """

    from punty.api.app import build_state

    async def scenario() -> tuple[bool, bool]:
        store = build_state().store
        with store.unit_of_work():
            return store.in_transaction, await offload(lambda: store.in_transaction)

    on_owning_thread, on_worker = asyncio.run(scenario())
    shutdown_store_executor()

    assert on_owning_thread is True
    assert on_worker is False, (
        "a transaction became visible across threads; if SqlStore stopped using "
        "threading.local, the offload rules need revisiting"
    )


def test_offloading_inside_an_open_transaction_is_refused(harness_env) -> None:
    """The violation is silent in production, so it is made loud here."""

    from punty.api.app import build_state
    from punty.store.executor import TransactionBoundaryViolation, offload_in_transaction

    async def scenario() -> None:
        store = build_state().store
        with (
            store.unit_of_work(),
            pytest.raises(TransactionBoundaryViolation, match="second, independent"),
        ):
            await offload_in_transaction(store, lambda: None)

    asyncio.run(scenario())
    shutdown_store_executor()


def test_tool_authorization_reads_one_consistent_snapshot(harness_env) -> None:
    """Authority must not be decided from a state that never existed.

    ``authorize`` resolves the run, workspace trust, the calling agent and the live
    grant ceiling. Read individually those can disagree — trust revoked between the
    run read and the grant recomputation — so the decision would rest on a mixture
    of two states. They are taken inside one transaction, and the whole block is
    offloaded because the transaction is thread-local.
    """

    import inspect

    from punty.tools.broker import ToolBroker

    source = inspect.getsource(ToolBroker._read_authority_snapshot)
    assert "unit_of_work" in source, "the authority read lost its snapshot"

    authorize = inspect.getsource(ToolBroker.authorize)
    assert "offload_in_transaction" in authorize
    # The individual reads must not have crept back onto the event loop.
    for leaked in ("self.store.get_run(", "self.store.get_agent_instance("):
        assert leaked not in authorize, f"{leaked} is back on the loop in authorize"


def test_an_append_inside_a_transaction_rolls_back_with_the_mutation(harness_env) -> None:
    """The atomicity the journal actually promises, asserted by making it fail.

    This replaces ``test_journal_append_yields_the_loop_but_keeps_transactional_
    atomicity``, which was named for a property that is not true: ``EventJournal
    .append`` does not offload and never has — it is a synchronous write, still
    deliberately blocking, as the warning in ``punty/events/journal.py`` says. Its
    two assertions held either way. That the returned envelope has an ``event_id``
    is true of any successful append; that ``store.in_transaction`` is still true
    inside the caller's own ``with`` block is a property of the block, not of the
    append, and would read exactly the same if the append had committed on a
    worker thread of its own.

    The property that is real, and is what "joins the caller's transaction" means,
    is only visible when the transaction rolls back: if the append had taken a
    transaction of its own, the event would survive the caller's failure and the
    catalogue would carry an event for a mutation that never landed.
    """

    from punty.api.app import build_state
    from punty.events.models import Actor, AggregateRef, EventAppend

    async def scenario() -> tuple[str, int, int]:
        state = build_state()
        workspace = state.store.create_workspace(name="journal-tx", root_path="/tmp/j")
        before = state.journal.latest_workspace_scoped_sequence(workspace.id)

        with (
            pytest.raises(RuntimeError, match="unit failed after its append"),
            state.store.unit_of_work(),
        ):
            state.store.update_workspace(workspace.id, name="renamed")
            appended = await state.journal.append(
                EventAppend(
                    event_kind="workspace.updated",
                    workspace_id=workspace.id,
                    aggregate=AggregateRef(type="workspace", id=workspace.id),
                    actor=Actor(type="operator", id="user_local"),
                    payload={"name": "renamed"},
                )
            )
            assert appended.event_id
            raise RuntimeError("unit failed after its append")

        return (
            state.store.get_workspace(workspace.id).name,
            before,
            state.journal.latest_workspace_scoped_sequence(workspace.id),
        )

    name, before, after = asyncio.run(scenario())
    shutdown_store_executor()

    assert after == before, (
        "the appended event outlived the transaction that failed around it, so the "
        "append took a transaction of its own — a canonical event now records a "
        "mutation that never committed"
    )
    assert name == "journal-tx", (
        "the workspace rename survived a failed unit of work, so the transaction is "
        "not rolling back at all and the event check above proves nothing"
    )


def test_journal_append_runs_the_write_on_the_calling_thread(harness_env) -> None:
    """The blocking append is a deliberate position, so it is pinned rather than assumed.

    ``append`` is an ``async`` wrapper around a fully synchronous write: 73 call
    sites await it believing they yield. Offloading it is implemented and correct
    in isolation but was withheld, because with appends actually yielding, a
    fan-out branch can lose its graph write after completing its side effects and
    the resume replays it (C5 in docs/implementation/PRODUCTION_HARDENING_AUDIT.md;
    the behaviour is exercised in tests/test_branch_reentry_guard.py).

    This test records which of those two states the tree is in, so that the
    difference cannot be claimed in a commit message without being true in the
    code. If append is offloaded on purpose, this test and that C5 note are what
    have to change together.
    """

    from punty.api.app import build_state
    from punty.events.models import Actor, AggregateRef, EventAppend

    async def scenario() -> tuple[int, int]:
        state = build_state()
        workspace = state.store.create_workspace(name="journal-thread", root_path="/tmp/j")
        writer: list[int] = []
        original = state.store.append_event

        def recording(request: EventAppend):
            writer.append(threading.get_ident())
            return original(request)

        state.store.append_event = recording  # type: ignore[method-assign]
        await state.journal.append(
            EventAppend(
                event_kind="workspace.created",
                workspace_id=workspace.id,
                aggregate=AggregateRef(type="workspace", id=workspace.id),
                actor=Actor(type="operator", id="user_local"),
                payload={},
            )
        )
        assert len(writer) == 1
        return writer[0], threading.get_ident()

    on_write, on_loop = asyncio.run(scenario())
    shutdown_store_executor()

    assert on_write == on_loop, (
        "the journal append now runs off the event loop. That is a real improvement "
        "and may well be intended — but it opens the fan-out re-entry window "
        "described in C5, so update this test together with the warning in "
        "punty/events/journal.py rather than around it"
    )


# The fan-out branch re-entry guard (C5) used to be "tested" from here by two
# assertions over inspect.getsource(). Those could not fail for the behaviour they
# named: with the guard's effect removed — the helper still called, its result
# discarded — the whole non-live suite stayed green, because nothing executed the
# path. It now has a behavioural test that drives the window and dies under exactly
# that mutation: tests/test_branch_reentry_guard.py.
