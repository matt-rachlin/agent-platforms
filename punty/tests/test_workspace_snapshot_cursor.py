"""The workspace snapshot must not hand out a cursor the stream cannot resume from.

``events.global_sequence`` is an IDENTITY column: PostgreSQL allocates the number
at INSERT and publishes it at COMMIT, and those two orders differ. Two overlapping
appends can take 5 and 6 with 6 committing first, so a reader that treats "the
highest sequence I can see" as a high-water mark drops 5 permanently, silently,
with the journal's own hash chain still verifying.

Wave 1 taught the SSE stream that (``punty.store.visibility.SettledEventReader``).
``GET /workspaces/{id}/events/snapshot`` still published the raw high-water mark
as ``X-Snapshot-Next-Cursor``. That is the worse half of the same defect: a UI
pages the snapshot for backlog, takes the cursor it was handed, and opens the
stream from it. The stream is now *correct* and therefore never looks below that
cursor again — so the gap the snapshot created is unreachable, and an
``approval.requested`` the operator needed simply never arrives.

**What is simulated, and what is not.** ``LocalStore`` is SQLite, which holds a
process-wide lock for the whole of ``transaction()`` and opens each one ``BEGIN
IMMEDIATE``: writers cannot overlap, so its horizon is
``SerializedWriterHorizon`` and everything visible is settled. There is no way to
produce an out-of-order commit on it. These tests therefore substitute the
horizon ``PostgresStore`` really uses -- a bound below the visible maximum -- and
assert what the route does with it. That is the same technique
``tests/test_branch_reentry_guard.py`` documents: honest coverage of the
behaviour under the condition the guard exists for, and *not* a claim that SQLite
can reach that condition.

The route function itself, the journal, the store and the header contract are all
the shipped code.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import Response

from punty.api.routers import core
from punty.domain import (
    EVENT_SNAPSHOT_HAS_MORE_HEADER,
    EVENT_SNAPSHOT_NEXT_CURSOR_HEADER,
)
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.store import visibility


class _HorizonAt(visibility.CommitHorizon):
    """A horizon that settles at a fixed sequence, the way PostgreSQL's would.

    ``refresh`` returns the same bound every time, so a page above it stays
    withheld however many times the route re-asks -- which is what a writer
    holding a transaction open looks like.
    """

    def __init__(self, settled: int) -> None:
        self.settled = settled
        self.observed: list[int] = []

    def refresh(self) -> int:
        return self.settled

    def observe(self, high_water: int) -> None:
        self.observed.append(high_water)


def _pin_horizon(monkeypatch: pytest.MonkeyPatch, horizon: visibility.CommitHorizon) -> None:
    monkeypatch.setattr(visibility, "commit_horizon", lambda store: horizon)


def _workspace(state: Any, name: str = "snapshot"):
    root = state.settings.workspace_root / name
    root.mkdir(parents=True, exist_ok=True)
    return state.store.create_workspace(name=name, root_path=str(root))


async def _append(state: Any, workspace_id: str, index: int) -> int:
    event = await state.journal.append(
        EventAppend(
            event_kind="workspace.trust_requested",
            workspace_id=workspace_id,
            aggregate=AggregateRef(type="workspace", id=workspace_id),
            actor=Actor(type="operator", id="user_local"),
            payload={"index": index},
            correlation_id=f"corr_snapshot_{index}",
        )
    )
    return int(event.global_sequence)


@pytest.mark.asyncio
async def test_the_cursor_never_passes_an_unsettled_sequence(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(state, "snapshot-gap")
    sequences = [await _append(state, workspace.id, index) for index in range(5)]
    # Everything up to the third event is settled; the last two are still in the
    # window where a lower sequence could yet commit.
    _pin_horizon(monkeypatch, _HorizonAt(sequences[2]))

    response = Response()
    page = core.workspace_event_snapshot(
        workspace.id, response, after_global_sequence=0, limit=100, app=state
    )

    assert [event.global_sequence for event in page] == sequences[:3]
    # The cursor handed to the client is the settled bound, not the visible
    # maximum. Before the fix it was sequences[-1], and every event between the two
    # was unreachable from the stream that resumed there.
    assert response.headers[EVENT_SNAPSHOT_NEXT_CURSOR_HEADER] == str(sequences[2])
    assert response.headers[EVENT_SNAPSHOT_HAS_MORE_HEADER] == "true"


@pytest.mark.asyncio
async def test_resuming_from_the_published_cursor_loses_nothing(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The property that matters: page, then resume, and see every event once."""

    workspace = _workspace(state, "snapshot-resume")
    sequences = [await _append(state, workspace.id, index) for index in range(5)]

    _pin_horizon(monkeypatch, _HorizonAt(sequences[2]))
    first_response = Response()
    first = core.workspace_event_snapshot(
        workspace.id, first_response, after_global_sequence=0, limit=100, app=state
    )
    cursor = int(first_response.headers[EVENT_SNAPSHOT_NEXT_CURSOR_HEADER])

    # The writer that was holding a transaction open has committed; everything is
    # settled now, and the client resumes from the cursor it was given.
    _pin_horizon(monkeypatch, _HorizonAt(sequences[-1]))
    second_response = Response()
    second = core.workspace_event_snapshot(
        workspace.id, second_response, after_global_sequence=cursor, limit=100, app=state
    )

    seen = [event.global_sequence for event in [*first, *second]]
    assert seen == sequences, "paging then resuming must see every event exactly once"
    assert second_response.headers[EVENT_SNAPSHOT_HAS_MORE_HEADER] == "false"


@pytest.mark.asyncio
async def test_a_wholly_unsettled_page_is_withheld_rather_than_skipped(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing settled means an empty page that says "come back", not a jump past it."""

    workspace = _workspace(state, "snapshot-withheld")
    sequences = [await _append(state, workspace.id, index) for index in range(3)]
    horizon = _HorizonAt(0)
    _pin_horizon(monkeypatch, horizon)

    response = Response()
    page = core.workspace_event_snapshot(
        workspace.id, response, after_global_sequence=0, limit=100, app=state
    )

    assert page == []
    assert response.headers[EVENT_SNAPSHOT_HAS_MORE_HEADER] == "true"
    # No cursor is published, so the client keeps the one it already had and asks
    # again from there. A cursor here would be the bug in its purest form.
    assert EVENT_SNAPSHOT_NEXT_CURSOR_HEADER not in response.headers
    assert horizon.observed == [sequences[-1]] * core.SNAPSHOT_SETTLE_ATTEMPTS


@pytest.mark.asyncio
async def test_an_adapter_with_no_late_commits_pages_exactly_as_before(state: Any) -> None:
    """SQLite serialises its writers, so the settled path must be a no-op there.

    No horizon is substituted here: this is the real ``commit_horizon`` probe
    against the real ``LocalStore``, which cannot answer ``pg_current_snapshot()``
    and is therefore classified as a serialised-writer adapter.
    """

    workspace = _workspace(state, "snapshot-sqlite")
    sequences = [await _append(state, workspace.id, index) for index in range(4)]

    response = Response()
    page = core.workspace_event_snapshot(
        workspace.id, response, after_global_sequence=0, limit=2, app=state
    )

    assert [event.global_sequence for event in page] == sequences[:2]
    assert response.headers[EVENT_SNAPSHOT_HAS_MORE_HEADER] == "true"
    assert response.headers[EVENT_SNAPSHOT_NEXT_CURSOR_HEADER] == str(sequences[1])

    rest_response = Response()
    rest = core.workspace_event_snapshot(
        workspace.id, rest_response, after_global_sequence=sequences[1], limit=2, app=state
    )
    assert [event.global_sequence for event in rest] == sequences[2:]
    assert rest_response.headers[EVENT_SNAPSHOT_HAS_MORE_HEADER] == "false"
