"""The PostgreSQL adapter's server-side ceilings and pool liveness check (M6).

Without ``statement_timeout``/``lock_timeout``/``idle_in_transaction_session_
timeout`` a single pathological query, or a lock held by another session, pins a
pooled connection indefinitely; with a ten-connection pool that is an outage
rather than a slow request. Without ``check=ConnectionPool.check_connection`` a
pooled connection that died with a database restart or a network blip is handed
to the next borrower, who discovers it as a failed request instead of the pool
replacing it.

None of that had any test. Deleting the whole block left the suite green, so the
fix was one edit away from being undone silently. The tests below are in two
layers: what the adapter *configures*, which runs everywhere, and what the server
*applies*, which needs a reachable PostgreSQL and skips cleanly without one. The
second layer is the one that would notice a change that keeps the configuration
and loses the effect.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

pytest.importorskip("psycopg", reason="requires the 'production' extra")
pytest.importorskip("psycopg_pool", reason="requires the 'production' extra")

DEFAULT_OPTIONS = (
    "-c statement_timeout=30000 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=60000"
)


@pytest.fixture()
def recorded_pool(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Construct the store for real, but keep the pool from reaching a server."""

    from psycopg_pool import ConnectionPool

    recorded: dict[str, object] = {}

    def capture(self, conninfo: str = "", **kwargs: object) -> None:
        recorded["conninfo"] = conninfo
        recorded.update(kwargs)

    monkeypatch.setattr(ConnectionPool, "__init__", capture)
    monkeypatch.setattr(ConnectionPool, "open", lambda self, **kwargs: None)
    return recorded


def _build(dsn: str = "postgresql://harness:harness@127.0.0.1:5434/harness") -> None:
    from punty.store.postgres import PostgresStore

    PostgresStore(dsn, migrate=False)


def test_every_pooled_connection_carries_the_server_side_ceilings(
    recorded_pool: dict[str, object],
) -> None:
    _build()
    kwargs = recorded_pool["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["options"] == DEFAULT_OPTIONS, (
        "a pooled connection with no server-side ceilings can be pinned indefinitely "
        "by one query or one lock holder"
    )


@pytest.mark.parametrize(
    ("variable", "setting"),
    [
        ("PUNTY_PG_STATEMENT_TIMEOUT_MS", "statement_timeout"),
        ("PUNTY_PG_LOCK_TIMEOUT_MS", "lock_timeout"),
        ("PUNTY_PG_IDLE_TX_TIMEOUT_MS", "idle_in_transaction_session_timeout"),
    ],
)
def test_each_ceiling_is_operator_tunable(
    variable: str,
    setting: str,
    recorded_pool: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ceiling that cannot be raised is one an operator has to patch out entirely."""

    monkeypatch.setenv(variable, "4321")
    _build()
    kwargs = recorded_pool["kwargs"]
    assert isinstance(kwargs, dict)
    assert f"-c {setting}=4321" in str(kwargs["options"])


def test_the_pool_checks_a_connection_before_handing_it_over(
    recorded_pool: dict[str, object],
) -> None:
    from psycopg_pool import ConnectionPool

    _build()
    assert recorded_pool["check"] is ConnectionPool.check_connection


# -- what the server actually applies ------------------------------------------------


@pytest.fixture()
def limited_store(pg_database: Callable[[], str]):
    """A store whose pool holds exactly one connection, so it can be identified."""

    from punty.store.postgres import PostgresStore

    store = PostgresStore(pg_database(), min_size=1, max_size=1)
    try:
        yield store
    finally:
        store.close()


def test_the_server_applies_the_ceilings_to_a_borrowed_connection(limited_store) -> None:
    """Configuration is not effect: this reads the settings back from the backend."""

    with limited_store.read_connection() as connection:
        applied = {
            name: limited_store.fetchone(connection, f"SHOW {name}")[name]
            for name in (
                "statement_timeout",
                "lock_timeout",
                "idle_in_transaction_session_timeout",
            )
        }

    assert applied == {
        "statement_timeout": "30s",
        "lock_timeout": "10s",
        "idle_in_transaction_session_timeout": "1min",
    }


def test_a_connection_killed_underneath_the_pool_is_replaced_not_handed_over(
    limited_store, pg_admin_dsn: str
) -> None:
    """The blip case, end to end: the borrower must not inherit a dead socket."""

    import psycopg

    with limited_store.read_connection() as connection:
        row = limited_store.fetchone(connection, "SELECT pg_backend_pid() AS pid")
        pid = int(row["pid"])

    with psycopg.connect(pg_admin_dsn, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))

    # The pool still holds exactly that connection, and it is now dead.
    workspaces = limited_store.list_workspaces()
    assert workspaces == []

    with limited_store.read_connection() as connection:
        row = limited_store.fetchone(connection, "SELECT pg_backend_pid() AS pid")
        assert int(row["pid"]) != pid, "the pool handed back the connection that was killed"
