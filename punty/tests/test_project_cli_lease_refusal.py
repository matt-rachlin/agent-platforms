"""``punty project --rebuild`` must report a held lease, not crash on it.

A rebuild deletes every projection row before it writes any, so it refuses to run
while a live API projector holds the ``read_models`` consumer -- otherwise it would
delete that projector's freshly applied batch while its delivery rows stayed
published. That refusal is the command working correctly.

The CLI let ``ProjectorLeaseUnavailable`` reach the top of ``main()`` as an
unhandled ``RuntimeError``. An operator repairing their read models at 3am got a
traceback ending in an exception name, which reads as a bug in the tool rather than
as "another process is doing this right now, and here is which one". The refusal is
also the case where the exit status matters most: a repair script that only checks
for a crash cannot tell "rebuilt" from "did not run".
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from punty.cli import main
from punty.config import get_settings
from punty.store.base import OUTBOX_CONSUMER_READ_MODELS
from punty.store.factory import create_store
from punty.store.projector import ReadModelProjector
from tests.store_helpers import append, journal_for, seed_run


def _seed(store: Any) -> str:
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    append(journal, kind="run.created", workspace_id=workspace_id, run_id=run_id)
    append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)
    return run_id


def test_a_rebuild_refused_by_a_live_projector_reports_the_holder(
    harness_env: Any, capsys: Any
) -> None:
    store = create_store(get_settings())
    _seed(store)
    live = ReadModelProjector(store, owner="api:the-other-process")
    assert live.drain() == 2

    assert main(["project", "--rebuild"]) == 1, "a refused rebuild must not report success"

    captured = capsys.readouterr()
    assert captured.out == "", "a refusal must not print a success record on stdout"
    assert "api:the-other-process" in captured.err, (
        "the operator was not told which process holds the lease"
    )
    assert "\n" not in captured.err.strip(), "the refusal should be one line, not a traceback"
    assert OUTBOX_CONSUMER_READ_MODELS in captured.err

    # And the refusal left the holder's lease exactly where it was.
    status = store.outbox_consumer_status(OUTBOX_CONSUMER_READ_MODELS)[0]
    assert status.lease_owner == "api:the-other-process"


def test_an_unopposed_rebuild_still_succeeds(harness_env: Any, capsys: Any) -> None:
    """The control: the handler catches the refusal, not every rebuild."""

    store = create_store(get_settings())
    _seed(store)

    assert main(["project", "--rebuild"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == {"mode": "rebuild", "events_projected": 2}


def test_an_unopposed_drain_still_succeeds(harness_env: Any, capsys: Any) -> None:
    store = create_store(get_settings())
    _seed(store)

    assert main(["project"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == {"mode": "drain", "events_projected": 2}


def test_the_store_is_closed_even_when_the_rebuild_is_refused(
    harness_env: Any, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal path must not leak the connection it opened.

    ``close()`` used to sit after the ``print``, which the early return skips.
    """

    closed: list[str] = []
    real_create = create_store

    def instrumented(settings: Any) -> Any:
        store = real_create(settings)
        # The SQLite adapter carries no ``close``; the CLI reads it with getattr
        # precisely because of that. Give this instance one so the call is
        # observable, which is what the PostgreSQL adapter would supply in
        # production.
        original = getattr(store, "close", None)

        def close() -> None:
            closed.append("closed")
            if original is not None:
                original()

        store.close = close
        return store

    monkeypatch.setattr("punty.store.factory.create_store", instrumented)

    store = real_create(get_settings())
    _seed(store)
    live = ReadModelProjector(store, owner="api:the-other-process")
    assert live.drain() == 2

    assert main(["project", "--rebuild"]) == 1
    capsys.readouterr()
    assert closed == ["closed"], "the refused rebuild leaked its store connection"
