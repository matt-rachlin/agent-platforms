"""A rebuild must hand its consumer lease back, especially when it fails.

``rebuild()`` takes the ``read_models`` lease for **900 seconds**, because it holds
one transaction for a whole reprojection of the journal and must not be displaced
mid-flight. It then never released it. That is fine right up until the rebuild
stops early -- a malformed payload, a closed connection, an operator's Ctrl-C --
because ``claim_consumer_batch`` returns an empty batch to any owner other than the
lease holder while the lease stands. The API's always-on projector therefore keeps
looping, keeps reporting healthy, and projects *nothing* for the next quarter of an
hour, while the read models the specification calls authoritative for the UI
transcript silently stop advancing.

``ReadModelProjectorService`` releases on ``close()`` and ``punty project``
releases in its own ``finally``, but neither covers a rebuild that raises: the
release belongs to the thing that took the lease.
"""

from __future__ import annotations

from typing import Any

import pytest

from punty.store.base import OUTBOX_CONSUMER_READ_MODELS, SqlStore
from punty.store.projector import ProjectorLeaseUnavailable, ReadModelProjector
from tests.store_helpers import append, journal_for, seed_run


class ProjectionBoom(RuntimeError):
    """Stands in for whatever kills a rebuild halfway through."""


def _seed(store: SqlStore) -> tuple[str, str]:
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)
    return workspace_id, run_id


def _lease_owner(store: SqlStore) -> str | None:
    status = store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)
    assert status, "the consumer is not registered"
    return status[0].lease_owner


def test_a_rebuild_that_dies_does_not_strand_the_lease(
    any_store: SqlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported failure: a 900-second lease left behind by a broken rebuild."""

    store = any_store
    _seed(store)
    operator = ReadModelProjector(store, owner="operator-rebuild")
    operator.ensure_registered()

    def explode(*args: Any, **kwargs: Any) -> None:
        raise ProjectionBoom("the projection handler could not apply this event")

    monkeypatch.setattr(operator, "_apply_envelope", explode)
    with pytest.raises(ProjectionBoom):
        operator.rebuild()

    assert _lease_owner(store) is None, "the dead rebuild is still holding the read_models lease"

    # The concrete consequence, checked rather than inferred: the live projector
    # can take the consumer and make progress again immediately.
    monkeypatch.undo()
    live = ReadModelProjector(store, owner="live-projector")
    assert live.drain() == 2


def test_a_successful_rebuild_also_hands_the_consumer_back(any_store: SqlStore) -> None:
    """Nothing needs the lease once the rebuild has committed."""

    store = any_store
    _seed(store)
    operator = ReadModelProjector(store, owner="operator-rebuild")

    assert operator.rebuild() == 2
    assert _lease_owner(store) is None

    # And a second rebuild from a *different* owner is not refused as a leftover.
    other = ReadModelProjector(store, owner="another-operator")
    assert other.rebuild() == 2


def test_the_refusal_does_not_release_the_lease_it_failed_to_take(
    any_store: SqlStore,
) -> None:
    """The release is owner-scoped, so a refused rebuild cannot evict the holder.

    Without that, the guard would be self-defeating: refuse to run beside the live
    projector, then free the live projector's lease on the way out.
    """

    store = any_store
    _seed(store)
    live = ReadModelProjector(store, owner="live-projector")
    assert live.drain() == 2
    assert _lease_owner(store) == "live-projector"

    operator = ReadModelProjector(store, owner="operator-rebuild")
    with pytest.raises(ProjectorLeaseUnavailable):
        operator.rebuild()

    assert _lease_owner(store) == "live-projector"


def test_satisfying_deliveries_for_an_empty_page_is_a_no_op(any_store: SqlStore) -> None:
    """An empty page must not build ``... global_sequence IN ()``.

    SQLite tolerates that; PostgreSQL rejects it as a syntax error, so the
    ``[postgres]`` leg is the one that discriminates (confirmed by mutation).

    Called directly, and stated plainly: ``rebuild`` breaks its loop *before* an
    empty page can reach this method, so there is no production caller to drive it
    through. The defect is latent, and this is the only way to bind it short of
    inventing a caller that does not exist.
    """

    store = any_store
    _seed(store)
    projector = ReadModelProjector(store)
    projector.ensure_registered()

    with store.transaction() as conn:
        projector._satisfy_deliveries(conn, [])

    assert store.count_consumer_pending(OUTBOX_CONSUMER_READ_MODELS) == 2, (
        "an empty page must satisfy nothing"
    )
