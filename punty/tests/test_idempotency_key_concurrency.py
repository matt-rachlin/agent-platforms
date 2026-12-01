"""One Idempotency-Key must produce one side effect, even under a concurrent retry.

The header exists for exactly one scenario: a client POSTs, the response does not
arrive, and it retries with the same key while the first request is still in
flight. Both handlers ran ``get_idempotent_response`` (moved onto a worker thread
by the C1 conversion, so the handler yields the loop there), both saw no cached
response, and both performed the side effect --

* ``POST /workspaces/{id}/runs``: two runs. ``put_idempotent_response`` is
  ``ON CONFLICT DO NOTHING``, so the loser's row is dropped in silence and a later
  replay of the same key returns the *first* run id, which that caller never saw.
  The second run is orphaned.
* ``POST /runs/{id}/messages``: two dispatched turns. The run is charged twice and
  any tool calls in the turn execute twice.

Determinism. The two requests are pinned against each other by a real suspension
point, never a sleep. The route's idempotency lookup is an offloaded store call,
so it is wrapped with one that runs the real call and *then* parks the caller on
a ``threading.Event``, holding request A with an answer it has already obtained
while request B takes its own. Releasing A lets both finish. Holding the answer,
rather than the call, is what reproduces "A looked and saw nothing, B looked and
saw nothing, then both acted".

The gate covers both the lookup the broken implementation used
(``get_idempotent_response``) and the one the fix uses
(``claim_idempotent_command``), so a revert fails these tests on the behaviour --
"one Idempotency-Key created 2 runs" -- rather than on a missing method name.

Everything else is the shipped path: the real route functions, the real
``ControlService``, the real store.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import Any

import pytest

from punty.api.routers import core
from punty.domain import MessageCreate, RunCreate
from punty.errors import Conflict

GATE_TIMEOUT_S = 30.0


def _workspace(state: Any, name: str = "idem"):
    root = state.settings.workspace_root / name
    root.mkdir(parents=True, exist_ok=True)
    return state.store.create_workspace(name=name, root_path=str(root))


#: The store methods a keyed route could use to ask "has this key been seen?".
#: Both are gated so the test does not encode *which* one the route calls: the
#: broken implementation asked ``get_idempotent_response``, the fixed one asks
#: ``claim_idempotent_command``, and the property under test -- one key, one side
#: effect -- must hold either way. A test that gated only the new name would fail
#: on a revert for the wrong reason: "the method is gone", not "two runs exist".
IDEMPOTENCY_LOOKUPS = ("claim_idempotent_command", "get_idempotent_response")


class _StaleLookup:
    """Hold the first keyed lookup's *answer* while a second request takes its own.

    Parking after the underlying call, not before, is the whole point. The race
    is "A looked and saw nothing, B looked and saw nothing, then both acted" --
    so A must be suspended holding a result it has already obtained.

    The scope filter is not incidental either. ``claim_idempotent_command`` is
    also used by the post-commit Hook observer (``hook.event_after_append:``),
    which claims on the event-loop thread while the very run being created is
    journalled; gating that one deadlocks the loop, or makes the test pass
    without the code under test ever running.
    """

    def __init__(self, scope_prefix: str) -> None:
        self._scope_prefix = scope_prefix
        self.entered = threading.Event()
        self.release = threading.Event()
        self.gated: list[str] = []
        self._first = True
        self._lock = threading.Lock()

    def wrap(self, original: Any) -> Any:
        def wrapper(scope: str, *args: Any, **kwargs: Any) -> Any:
            result = original(scope, *args, **kwargs)
            park = False
            if scope.startswith(self._scope_prefix):
                with self._lock:
                    park = self._first
                    self._first = False
            if park:
                self.gated.append(scope)
                self.entered.set()
                if not self.release.wait(GATE_TIMEOUT_S):  # pragma: no cover - deadlock
                    raise AssertionError("the parked lookup was never released")
            return result

        return wrapper


@contextlib.contextmanager
def _stale_first_lookup(state: Any, scope_prefix: str):
    gate = _StaleLookup(scope_prefix)
    for name in IDEMPOTENCY_LOOKUPS:
        setattr(state.store, name, gate.wrap(getattr(state.store, name)))
    try:
        yield gate
    finally:
        gate.release.set()
        for name in IDEMPOTENCY_LOOKUPS:
            with contextlib.suppress(AttributeError):
                delattr(state.store, name)


async def _park_until_entered(gate: _StaleLookup) -> None:
    entered = await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
    # A route that never consults the idempotency table at all is a defect, not a
    # slow test: say so, instead of proceeding to assertions that would then hold
    # for the wrong reason.
    assert entered, "the first request never consulted the idempotency table"
    assert gate.gated, "nothing was gated"


@pytest.mark.asyncio
async def test_one_key_creates_one_run_under_a_concurrent_retry(state: Any) -> None:
    workspace = _workspace(state, "idem-run")
    request = RunCreate(title="charge me once")
    with _stale_first_lookup(state, "create-run:") as gate:
        first = asyncio.create_task(
            core.create_run(workspace.id, request, state, idempotency_key="k-run")
        )
        await _park_until_entered(gate)
        second = asyncio.create_task(
            core.create_run(workspace.id, request, state, idempotency_key="k-run")
        )
        for _ in range(50):
            await asyncio.sleep(0)
        gate.release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)

    runs = state.store.list_runs(workspace.id)
    assert len(runs) == 1, f"one Idempotency-Key created {len(runs)} runs"
    # The caller that lost the claim is handed the winner's run, not a second one
    # and not a bare refusal.
    assert [item for item in results if isinstance(item, BaseException)] == []
    assert results[0]["id"] == results[1]["id"] == runs[0].id


@pytest.mark.asyncio
async def test_one_key_dispatches_one_turn_under_a_concurrent_retry(state: Any) -> None:
    workspace = _workspace(state, "idem-message")
    run = await core.create_run(workspace.id, RunCreate(title="turns"), state, idempotency_key=None)
    dispatched: list[str] = []
    original_send = state.control.send_message

    async def counting_send(run_id: str, request: MessageCreate) -> Any:
        dispatched.append(request.content)
        return await original_send(run_id, request)

    state.control.send_message = counting_send
    try:
        with _stale_first_lookup(state, "send-message:") as gate:
            body = MessageCreate(content="charge the model once", mode="execute")
            first = asyncio.create_task(
                core.send_message(run["id"], body, state, idempotency_key="k-msg")
            )
            await _park_until_entered(gate)
            second = asyncio.create_task(
                core.send_message(run["id"], body, state, idempotency_key="k-msg")
            )
            for _ in range(50):
                await asyncio.sleep(0)
            gate.release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
    finally:
        del state.control.send_message

    assert dispatched == ["charge the model once"], (
        f"one Idempotency-Key dispatched {len(dispatched)} turns: {dispatched}"
    )
    assert [item for item in results if isinstance(item, BaseException)] == []
    assert results[0].model_dump() == results[1].model_dump()


@pytest.mark.asyncio
async def test_a_sequential_replay_still_returns_the_first_result(state: Any) -> None:
    """The plain retry -- long after the first request finished -- is unchanged."""

    workspace = _workspace(state, "idem-replay")
    request = RunCreate(title="replay me")
    first = await core.create_run(workspace.id, request, state, idempotency_key="k-replay")
    second = await core.create_run(workspace.id, request, state, idempotency_key="k-replay")
    assert first == second
    assert len(state.store.list_runs(workspace.id)) == 1
    # The stored bookkeeping never leaks into the response body.
    assert "_request_sha256" not in second
    assert "_command_state" not in second


@pytest.mark.asyncio
async def test_a_different_body_under_the_same_key_is_refused(state: Any) -> None:
    workspace = _workspace(state, "idem-mismatch")
    await core.create_run(workspace.id, RunCreate(title="first"), state, idempotency_key="k-diff")
    with pytest.raises(Conflict) as error:
        await core.create_run(
            workspace.id, RunCreate(title="second"), state, idempotency_key="k-diff"
        )
    assert "different run" in error.value.detail
    assert len(state.store.list_runs(workspace.id)) == 1


@pytest.mark.asyncio
async def test_a_deterministic_refusal_replays_instead_of_wedging_the_key(state: Any) -> None:
    """A claim whose work failed for a decided reason must not strand the key.

    Claiming before the side effect means a failure has to be recorded, or every
    later retry with that key waits out the budget and then 409s. A refusal the
    request would deterministically earn again is replayed verbatim.
    """

    workspace = _workspace(state, "idem-refused")
    request = RunCreate(title="unservable", model_profile="logical/general")
    with pytest.raises(ValueError) as first:
        await core.create_run(
            workspace.id,
            request.model_copy(update={"model_profile": "no/such-profile"}),
            state,
            idempotency_key="k-bad",
        )
    with pytest.raises(ValueError) as second:
        await core.create_run(
            workspace.id,
            request.model_copy(update={"model_profile": "no/such-profile"}),
            state,
            idempotency_key="k-bad",
        )
    assert str(first.value) == str(second.value)
    assert state.store.list_runs(workspace.id) == []


@pytest.mark.asyncio
async def test_an_indeterminate_failure_refuses_the_retry_rather_than_repeating_it(
    state: Any,
) -> None:
    """An unexpected failure leaves the claim pending, so a retry is told, not re-run.

    We cannot know whether the side effect landed, so duplicating it is the one
    answer that is certainly wrong. The retry waits briefly for a winner that will
    never arrive and is then refused.
    """

    workspace = _workspace(state, "idem-indeterminate")

    async def exploding(workspace_id: str, request: RunCreate) -> Any:
        raise RuntimeError("the authority database went away mid-write")

    original = state.control.create_run
    state.control.create_run = exploding
    try:
        with pytest.raises(RuntimeError):
            await core.create_run(
                workspace.id, RunCreate(title="boom"), state, idempotency_key="k-boom"
            )
    finally:
        state.control.create_run = original

    monkeyed = core.IDEMPOTENT_WAIT_SECONDS
    core.IDEMPOTENT_WAIT_SECONDS = 0.05
    try:
        with pytest.raises(Conflict) as error:
            await core.create_run(
                workspace.id, RunCreate(title="boom"), state, idempotency_key="k-boom"
            )
    finally:
        core.IDEMPOTENT_WAIT_SECONDS = monkeyed
    assert "already in progress" in error.value.detail
    assert state.store.list_runs(workspace.id) == []


@pytest.mark.asyncio
async def test_a_row_written_before_the_claim_existed_is_still_served(state: Any) -> None:
    """Upgrading must not turn every cached response into a 409.

    Rows written by the previous ``put_idempotent_response`` implementation carry
    no ``_command_state``, so the claim reads them as ``pending``. They are a
    completed response, and are served as one.
    """

    workspace = _workspace(state, "idem-legacy")
    request = RunCreate(title="written by the old code")
    run = await core.create_run(workspace.id, request, state, idempotency_key=None)
    fingerprint = core.hashlib.sha256(
        request.model_dump_json(exclude_none=False).encode("utf-8")
    ).hexdigest()
    state.store.put_idempotent_response(
        f"create-run:{workspace.id}",
        "k-legacy",
        {"_request_sha256": fingerprint, **run},
    )

    replayed = await core.create_run(workspace.id, request, state, idempotency_key="k-legacy")

    assert replayed["id"] == run["id"]
    assert len(state.store.list_runs(workspace.id)) == 1
