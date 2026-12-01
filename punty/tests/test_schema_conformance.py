"""Schema conformance between ``schema.sql`` and a live, migrated database.

The defect this suite exists for cannot be seen by any test that starts from a
freshly created database: three columns were added to ``CREATE TABLE`` statements
*inside* the already applied revision 0004, so every database created before that
edit is stamped at head while missing the columns. Tool connections, MCP server
registration and every read of ``tool_invocations`` failed on the live deployment.

So the tests here build a database the way the live deployment was built — an
older revision first, then upgrade — and compare the result column for column.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from punty.store import conformance
from punty.store.base import SqlStore
from punty.store.sqlite import LocalStore
from punty.tools.models import McpServerCreate, ToolConnectionCreate

#: The exact drift found live: table, column, and the DDL revision 0004 declares.
LEGACY_MISSING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("tool_connections", "allowed_ports_json"),
    ("mcp_servers", "tool_authorities_json"),
    ("tool_invocations", "continuation_dispatched_at"),
)


def test_canonical_schema_parses_every_table() -> None:
    tables = conformance.canonical_columns()
    assert "tool_connections" in tables
    assert "events" in tables
    # A table constraint is not a column.
    assert "unique" not in {column.lower() for column in tables["tool_packages"]}
    assert "version" in tables["tool_packages"]
    for table, column in LEGACY_MISSING_COLUMNS:
        assert column in tables[table]


def test_sqlite_database_matches_the_canonical_schema(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "authority.db")
    drift = store.schema_drift()
    assert drift.clean, drift.describe()


def test_reopening_an_existing_sqlite_database_stays_conformant(tmp_path: Path) -> None:
    """The added-column repair path must leave the same shape as a fresh file."""
    path = tmp_path / "authority.db"
    LocalStore(path)
    reopened = LocalStore(path)
    assert reopened.schema_drift().clean


def test_missing_column_is_detected_and_described() -> None:
    live = dict.fromkeys(conformance.canonical_columns(), ())
    live["tool_connections"] = tuple(
        column
        for column in conformance.canonical_columns()["tool_connections"]
        if column != "allowed_ports_json"
    )
    drift = conformance.compare(live)
    assert ("tool_connections", "allowed_ports_json") in drift.missing_columns
    assert drift.fatal
    assert "tool_connections.allowed_ports_json" in drift.describe()


def test_extra_columns_are_reported_but_not_fatal() -> None:
    live = {
        table: (*columns, "operator_added")
        for table, columns in conformance.canonical_columns().items()
    }
    drift = conformance.compare(live)
    assert not drift.fatal
    assert not drift.clean
    assert ("events", "operator_added") in drift.unexpected_columns


# PostgreSQL ----------------------------------------------------------------------
def _drop_legacy_columns(dsn: str) -> None:
    """Recreate the pre-edit revision 0004 layout on an already migrated database."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as connection:
        for table, column in LEGACY_MISSING_COLUMNS:
            connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def test_head_postgres_schema_matches_schema_sql(pg_store: SqlStore) -> None:
    drift = pg_store.schema_drift()
    assert drift.clean, drift.describe()


def test_a_database_built_at_an_older_revision_is_repaired_by_migrations(
    pg_database: Callable[[], str],
) -> None:
    from punty.store.postgres import PostgresStore, current_revision, run_migrations

    dsn = pg_database()
    run_migrations(dsn, "0004")
    _drop_legacy_columns(dsn)

    # Exactly the live symptom: stamped at a revision whose text has the columns,
    # without the columns.
    run_migrations(dsn, "0012")
    assert current_revision(dsn) == "0012"
    legacy = conformance.compare(_live_columns(dsn))
    assert set(legacy.missing_columns) == set(LEGACY_MISSING_COLUMNS)

    # The repair revision closes it, and the store now opens without complaint.
    run_migrations(dsn, "head")
    assert conformance.compare(_live_columns(dsn)).clean
    store = PostgresStore(dsn, max_size=2)
    try:
        assert store.schema_drift().clean
    finally:
        store.close()


def test_the_repaired_database_serves_the_surfaces_that_were_500ing(
    pg_database: Callable[[], str],
) -> None:
    """Tool connections, MCP servers and tool-test records all worked again."""
    from punty.store.postgres import PostgresStore, run_migrations

    dsn = pg_database()
    run_migrations(dsn, "0004")
    _drop_legacy_columns(dsn)
    store = PostgresStore(dsn, max_size=2)  # runs migrations, including the repair
    try:
        connection = store.create_tool_connection(
            ToolConnectionCreate(
                name="github",
                provider="github",
                transport="http",
                base_url="https://api.github.com",
                allowed_hosts=["api.github.com"],
            )
        )
        assert 443 in connection.allowed_ports
        server = store.create_mcp_server(
            McpServerCreate(
                name="files",
                transport="stdio",
                command=["mcp-files"],
                version_pin="1.0.0",
            )
        )
        assert server.tool_authorities == {}

        workspace = store.create_workspace("repair", "/tmp/repair")
        run = store.create_run(workspace.id, "repair run", "root-architect", "logical/general", 1.0)
        definition = store.upsert_agent_definition(
            {
                "name": "root-architect",
                "title": "Root Architect",
                "description": "plans",
                "source": "builtin",
                "version": "1.0.0",
            },
            "sha256:abc",
        )
        agent = store.create_agent_instance(
            run.id, definition["id"], "root-architect", "Root Architect", "logical/general", []
        )
        invocation = store.record_tool_test(
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=agent.id,
            tool_name="http.request",
            request={"dry_run": True},
            result={"ok": True},
        )
        assert invocation.continuation_dispatched_at is None
        assert [item.id for item in store.list_tool_invocations()] == [invocation.id]
    finally:
        store.close()


def test_startup_refuses_to_serve_a_drifted_database(
    pg_database: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from punty.store.postgres import PostgresStore, run_migrations

    dsn = pg_database()
    run_migrations(dsn, "head")
    # Drift that no forward migration repairs: an operator dropped a column.
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("ALTER TABLE runs DROP COLUMN spent_usd")

    with pytest.raises(conformance.SchemaDriftError, match="runs.spent_usd"):
        PostgresStore(dsn, max_size=2)

    monkeypatch.setenv("PUNTY_ALLOW_SCHEMA_DRIFT", "true")
    store = PostgresStore(dsn, max_size=2)
    try:
        assert store.schema_drift().fatal
    finally:
        store.close()


def _live_columns(dsn: str) -> dict[str, tuple[str, ...]]:
    import psycopg

    columns: dict[str, list[str]] = {}
    with psycopg.connect(dsn) as connection:
        rows = connection.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() ORDER BY table_name, ordinal_position"
        ).fetchall()
    for table, column in rows:
        columns.setdefault(str(table), []).append(str(column))
    return {table: tuple(names) for table, names in columns.items()}
