"""The PostgreSQL adapter's server-side ceilings and pool liveness check.

These were added because a single pathological query, or a lock held by another
session, pins a pooled connection indefinitely -- with a small pool that is an
outage rather than a slow request -- and because a pooled connection outlives the
database restart or network blip that killed it, so the borrower discovers the
dead socket as a failed request instead of the pool replacing it.

Nothing exercised any of it. Reverting the whole block in
``punty/store/postgres.py`` failed no test, so the protection could be deleted by
accident and the suite would stay green. Every assertion here is on observed
behaviour of a real connection: the settings the server reports for the session
the pool handed out, and what happens to the next request after the backend
behind a pooled connection is killed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")


def _store(dsn: str, **kwargs: Any) -> Any:
    from punty.store.postgres import PostgresStore

    return PostgresStore(dsn, **kwargs)


def _settings(store: Any) -> dict[str, str]:
    with store.read_connection() as conn:
        row = conn.execute(
            "SELECT current_setting('statement_timeout') AS statement_timeout, "
            "current_setting('lock_timeout') AS lock_timeout, "
            "current_setting('idle_in_transaction_session_timeout') AS idle_tx_timeout"
        ).fetchone()
    return {key: str(value) for key, value in row.items()}


def test_pooled_sessions_carry_the_default_server_side_ceilings(
    pg_database: Callable[[], str],
) -> None:
    store = _store(pg_database())
    try:
        settings = _settings(store)
    finally:
        store.close()

    # PostgreSQL normalises the milliseconds it was given; "0" would mean "no
    # ceiling at all", which is the state this block exists to prevent.
    assert settings == {
        "statement_timeout": "30s",
        "lock_timeout": "10s",
        "idle_tx_timeout": "1min",
    }


def test_the_ceilings_are_operator_tunable(
    pg_database: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUNTY_PG_STATEMENT_TIMEOUT_MS", "1500")
    monkeypatch.setenv("PUNTY_PG_LOCK_TIMEOUT_MS", "700")
    monkeypatch.setenv("PUNTY_PG_IDLE_TX_TIMEOUT_MS", "2000")

    store = _store(pg_database())
    try:
        settings = _settings(store)
    finally:
        store.close()

    assert settings == {
        "statement_timeout": "1500ms",
        "lock_timeout": "700ms",
        "idle_tx_timeout": "2s",
    }


def test_a_statement_that_exceeds_the_ceiling_is_cancelled(
    pg_database: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ceiling is enforced by the server, not merely reported by it."""
    import psycopg

    monkeypatch.setenv("PUNTY_PG_STATEMENT_TIMEOUT_MS", "250")
    store = _store(pg_database())
    try:
        with (
            pytest.raises(psycopg.errors.QueryCanceled),
            store.read_connection() as conn,
        ):
            conn.execute("SELECT pg_sleep(5)")
    finally:
        store.close()


def test_a_pooled_connection_whose_backend_died_is_replaced_not_handed_out(
    pg_database: Callable[[], str],
) -> None:
    """A database restart between two requests must not fail the second one."""
    import psycopg

    dsn = pg_database()
    store = _store(dsn, min_size=1, max_size=1)
    try:
        store.create_workspace("liveness", "/tmp/liveness")
        with store.read_connection() as conn:
            pid = int(conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"])

        # Stands in for the restart or network blip that leaves the pool holding a
        # socket the server has already forgotten about.
        with psycopg.connect(dsn, autocommit=True) as killer:
            killer.execute("SELECT pg_terminate_backend(%s)", (pid,))

        assert [workspace.name for workspace in store.list_workspaces()] == ["liveness"]
        with store.read_connection() as conn:
            replacement = int(conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"])
        assert replacement != pid
    finally:
        store.close()
