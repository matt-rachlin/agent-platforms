"""PostgreSQL authority adapter.

Substitutes for :class:`punty.store.sqlite.LocalStore` behind the same
store interface. The domain SQL is inherited from
:class:`punty.store.base.SqlStore`; this module supplies pooled
connections, the ``%s`` parameter style, ``jsonb`` parameter binding, identity
allocation for ``events.global_sequence``, per-chain advisory locking, and
Alembic-managed schema migration.

Timestamps are stored as ``text`` on purpose. ``occurred_at`` is part of the
hashed event body, so any server-side reformatting of a timestamp would break
the chain on read-back. The harness produces RFC 3339 UTC strings and stores
exactly those bytes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit, urlunsplit

from punty.store.base import Connection, SqlStore

MIGRATIONS_DIR = Path(__file__).with_name("migrations")

#: Every table the harness owns. ``reset`` drops exactly these, never a bare
#: ``DROP SCHEMA``, so the adapter can share a database with other tenants.
PUNTY_TABLES: tuple[str, ...] = (
    "git_operations",
    "git_integrations",
    "git_worktrees",
    "git_repositories",
    "hook_invocations",
    "hook_versions",
    "hook_definitions",
    "skill_evaluations",
    "skill_invocations",
    "skill_versions",
    "skill_definitions",
    "tool_enable_overrides",
    "tool_invocations",
    "mcp_servers",
    "tool_secrets",
    "tool_connections",
    "tool_manifests",
    "tool_packages",
    "schedule_occurrences",
    "schedules",
    "graph_checkpoint_writes",
    "graph_checkpoints",
    "rm_cost_ledger",
    "rm_approval_queue",
    "rm_task_board",
    "rm_transcript",
    "rm_run_summary",
    "projector_offsets",
    "outbox_deliveries",
    "outbox_consumers",
    "event_outbox",
    "events",
    "context_manifests",
    "execution_jobs",
    "agent_messages",
    "team_instances",
    "idempotency",
    "memory_items",
    "knowledge_bases",
    "artifacts",
    "approvals",
    "agent_instances",
    "agent_definitions",
    "tasks",
    "runs",
    "workspaces",
    "alembic_version",
)


class PostgresUnavailable(RuntimeError):
    """Raised when the configured PostgreSQL endpoint cannot be reached."""


def normalize_dsn(url: str) -> str:
    """Return a libpq DSN for psycopg from any SQLAlchemy-style harness URL."""
    if url.startswith("postgresql+"):
        scheme, _, rest = url.partition("://")
        return "postgresql://" + rest
    return url


def sqlalchemy_url(url: str) -> str:
    """Return the SQLAlchemy URL Alembic should use (psycopg 3 driver)."""
    parts = urlsplit(normalize_dsn(url))
    return urlunsplit(("postgresql+psycopg", parts.netloc, parts.path, parts.query, parts.fragment))


class PostgresStore(SqlStore):
    """Durable authority store backed by PostgreSQL."""

    paramstyle: ClassVar[str] = "pyformat"

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        migrate: bool = True,
        application_name: str = "punty",
    ) -> None:
        super().__init__()
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ModuleNotFoundError as error:  # pragma: no cover - dependency guard
            raise PostgresUnavailable(
                "psycopg is required for the PostgreSQL adapter; install the 'production' extra"
            ) from error
        self.dsn = normalize_dsn(dsn)
        # Server-side ceilings, set per connection at check-out time. Without them a
        # single pathological query or a lock held by another session pins a pooled
        # connection indefinitely; with a small pool that is an outage, not a slow
        # request. idle_in_transaction_session_timeout covers the case the other two
        # miss: a transaction opened and then abandoned by a crashed caller, which
        # holds its locks until the backend is killed by hand.
        statement_timeout_ms = int(os.getenv("PUNTY_PG_STATEMENT_TIMEOUT_MS", str(30_000)))
        lock_timeout_ms = int(os.getenv("PUNTY_PG_LOCK_TIMEOUT_MS", str(10_000)))
        idle_tx_timeout_ms = int(os.getenv("PUNTY_PG_IDLE_TX_TIMEOUT_MS", str(60_000)))
        options = " ".join(
            (
                f"-c statement_timeout={statement_timeout_ms}",
                f"-c lock_timeout={lock_timeout_ms}",
                f"-c idle_in_transaction_session_timeout={idle_tx_timeout_ms}",
            )
        )
        self._pool = ConnectionPool(
            self.dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            # A pooled connection outlives the database restart or network blip that
            # killed it. Without a liveness check the borrower is handed a dead socket
            # and discovers it as a failed request instead of the pool replacing it.
            check=ConnectionPool.check_connection,
            kwargs={
                "row_factory": dict_row,
                "autocommit": False,
                "application_name": application_name,
                "options": options,
            },
        )
        try:
            self._pool.open(wait=True, timeout=10.0)
        except Exception as error:  # pragma: no cover - exercised only when PG is down
            raise PostgresUnavailable(
                f"cannot reach PostgreSQL at {_redact(self.dsn)}: {error}"
            ) from error
        if migrate:
            self.initialize()

    # Backend hooks ----------------------------------------------------------------
    def _open_write_connection(self) -> Connection:
        return self._pool.getconn()

    def _open_read_connection(self) -> Connection:
        return self._pool.getconn()

    def _release(self, connection: Connection, *, write: bool) -> None:
        if not write:
            # A read-only borrow may still have opened an implicit transaction.
            connection.rollback()
        self._pool.putconn(connection)

    def _begin(self, connection: Connection) -> None:
        # psycopg opens a transaction lazily on the first statement; nothing to do.
        return None

    def _write_guard(self) -> Any:
        return _NULL_GUARD

    def _read_guard(self) -> Any:
        return _NULL_GUARD

    def json_param(self, value: Any) -> Any:
        from psycopg.types.json import Jsonb

        return Jsonb(value)

    def _insert_event_row(
        self, connection: Connection, statement: str, params: tuple[Any, ...]
    ) -> int:
        cursor = connection.execute(statement + " RETURNING global_sequence", params)
        row = cursor.fetchone()
        if row is None:  # pragma: no cover - INSERT ... RETURNING always yields a row
            raise RuntimeError("event insert returned no global_sequence")
        return int(row["global_sequence"])

    def _lock_event_chain(
        self, connection: Connection, workspace_id: str, run_id: str | None
    ) -> None:
        """Serialise appends per chain.

        Sequence numbers are derived from ``MAX(sequence)``. Under READ
        COMMITTED two concurrent appenders would otherwise read the same
        maximum; the unique index would reject one of them, but an advisory
        transaction lock keeps writers ordered instead of failing them.
        """
        key = run_id or f"ws:{workspace_id}"
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    def _lock_consumer_registry(self, connection: Connection) -> None:
        """Exclude concurrent event fan-out for the duration of a registration.

        An append reads ``outbox_consumers`` to fan its event out, taking ACCESS
        SHARE until it commits. Taking ACCESS EXCLUSIVE here means every append
        that already read the consumer list has committed — so the backfill below
        can see its outbox row — and every later append sees the new consumer.
        """
        connection.execute("LOCK TABLE outbox_consumers IN ACCESS EXCLUSIVE MODE")

    def _skip_locked_clause(self) -> str:
        return " FOR UPDATE SKIP LOCKED"

    def _for_update_clause(self) -> str:
        return " FOR UPDATE"

    # Schema -----------------------------------------------------------------------
    def initialize(self) -> None:
        """Bring the database to the head Alembic revision and verify its shape.

        Being stamped at head is not the same as having the head schema: a
        ``CREATE TABLE`` edited inside an already applied revision never reaches
        a database created before the edit. The conformance check compares the
        live columns against the canonical ``schema.sql`` and refuses to serve on
        a mismatch instead of letting every dependent endpoint fail separately.
        """
        run_migrations(self.dsn, "head")
        self.assert_schema_conformance(f"PostgreSQL database {_redact(self.dsn)}")
        self.bootstrap_outbox_consumers()

    def live_columns(self) -> dict[str, tuple[str, ...]]:
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() ORDER BY table_name, ordinal_position"
            ).fetchall()
        columns: dict[str, list[str]] = {}
        for row in rows:
            columns.setdefault(str(row["table_name"]), []).append(str(row["column_name"]))
        return {table: tuple(names) for table, names in columns.items()}

    def reset(self) -> None:
        with self.transaction() as conn:
            for table in PUNTY_TABLES:
                conn.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
        self.initialize()

    def close(self) -> None:
        self._pool.close()

    def __enter__(self) -> PostgresStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _NullGuard:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


_NULL_GUARD = _NullGuard()


def _redact(dsn: str) -> str:
    parts = urlsplit(dsn)
    if parts.password:
        netloc = parts.netloc.replace(f":{parts.password}", ":***")
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return dsn


def alembic_config(dsn: str) -> Any:
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", sqlalchemy_url(dsn).replace("%", "%%"))
    return config


def run_migrations(dsn: str, revision: str = "head") -> None:
    from alembic import command

    command.upgrade(alembic_config(dsn), revision)


def downgrade_migrations(dsn: str, revision: str) -> None:
    from alembic import command

    command.downgrade(alembic_config(dsn), revision)


def current_revision(dsn: str) -> str | None:
    import psycopg

    with psycopg.connect(normalize_dsn(dsn)) as connection:
        cursor = connection.execute(
            "SELECT to_regclass('public.alembic_version') IS NOT NULL AS present"
        )
        row = cursor.fetchone()
        if row is None or not row[0]:
            return None
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        return None if version is None else str(version[0])


__all__ = [
    "PUNTY_TABLES",
    "MIGRATIONS_DIR",
    "PostgresStore",
    "PostgresUnavailable",
    "alembic_config",
    "current_revision",
    "downgrade_migrations",
    "normalize_dsn",
    "run_migrations",
    "sqlalchemy_url",
]
