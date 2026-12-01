"""SQLite authority adapter — the default, offline, demo-safe backend.

The SQL itself lives in :class:`punty.store.base.SqlStore`; this module
supplies only the SQLite-specific connection handling and schema bootstrap so
the offline path and the PostgreSQL path cannot drift apart.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, ClassVar

from punty.store.base import Connection, SqlStore

DEFAULT_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class LocalStore(SqlStore):
    """Synchronous SQLite authority adapter for demo/local development.

    Calls are short and protected by a process-local re-entrant lock. API code may call
    these methods from the event loop for the small demo workload. Production replaces
    this class with :class:`punty.store.postgres.PostgresStore`, which implements
    the same interface with real transactions, row locks, and Alembic-managed migrations.
    """

    paramstyle: ClassVar[str] = "qmark"

    def __init__(self, database_path: Path, schema_path: Path | None = None) -> None:
        super().__init__()
        self.database_path = database_path
        self.schema_path = schema_path or DEFAULT_SCHEMA_PATH
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    # Backend hooks ----------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _open_write_connection(self) -> Connection:
        return self._connect()

    def _open_read_connection(self) -> Connection:
        return self._connect()

    def _release(self, connection: Connection, *, write: bool) -> None:
        connection.close()

    def _begin(self, connection: Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")

    def _insert_event_row(
        self, connection: Connection, statement: str, params: tuple[Any, ...]
    ) -> int:
        cursor = connection.execute(statement, params)
        return int(cursor.lastrowid or 0)

    # Schema -----------------------------------------------------------------------
    #: Columns added after the first release. ``CREATE TABLE IF NOT EXISTS`` cannot
    #: add them to a database that already exists, so they are applied explicitly.
    _ADDED_COLUMNS: ClassVar[tuple[tuple[str, str, str], ...]] = (
        ("workspaces", "trust_state", "TEXT NOT NULL DEFAULT 'trusted'"),
        ("workspaces", "trust_evidence_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("workspaces", "trusted_at", "TEXT"),
        ("tasks", "version", "INTEGER NOT NULL DEFAULT 1"),
        ("agent_instances", "version", "INTEGER NOT NULL DEFAULT 1"),
        ("approvals", "version", "INTEGER NOT NULL DEFAULT 1"),
        ("approvals", "continuation_kind", "TEXT NOT NULL DEFAULT 'runtime'"),
        ("approvals", "continuation_id", "TEXT"),
        ("approvals", "continuation_dispatch_state", "TEXT NOT NULL DEFAULT 'none'"),
        ("approvals", "continuation_lease_owner", "TEXT"),
        ("approvals", "continuation_lease_expires_at", "TEXT"),
        ("approvals", "continuation_attempt_count", "INTEGER NOT NULL DEFAULT 0"),
        ("approvals", "continuation_dispatched_at", "TEXT"),
        ("approvals", "continuation_last_error", "TEXT"),
        ("tool_connections", "allowed_ports_json", "TEXT NOT NULL DEFAULT '[443]'"),
        ("mcp_servers", "tool_authorities_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("tool_invocations", "lease_expires_at", "TEXT"),
        ("tool_invocations", "attempt_count", "INTEGER NOT NULL DEFAULT 0"),
        ("tool_invocations", "continuation_state", "TEXT NOT NULL DEFAULT 'none'"),
        ("tool_invocations", "continuation_lease_owner", "TEXT"),
        ("tool_invocations", "continuation_lease_expires_at", "TEXT"),
        ("tool_invocations", "continuation_dispatched_at", "TEXT"),
    )

    def initialize(self) -> None:
        script = self.schema_path.read_text(encoding="utf-8")
        with self._lock:
            connection = self._connect()
            try:
                connection.executescript(script)
                self._add_missing_columns(connection)
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_approvals_continuation_dispatch "
                    "ON approvals(continuation_dispatch_state, "
                    "continuation_lease_expires_at, created_at)"
                )
                self._repair_evolution_contract_values(connection)
                connection.commit()
                self._migrate_skill_definition_identity(connection)
                connection.commit()
                self._make_approval_run_optional(connection)
                connection.commit()
            finally:
                connection.close()
        # ``CREATE TABLE IF NOT EXISTS`` cannot add a column to a database that
        # already exists, so an older local file can be missing structure that
        # ``_ADDED_COLUMNS`` does not cover. Fail loudly here rather than in every
        # ``SELECT *`` read of the affected table.
        self.assert_schema_conformance(f"SQLite database {self.database_path}")
        self.bootstrap_outbox_consumers()

    def _add_missing_columns(self, connection: sqlite3.Connection) -> None:
        for table, column, definition in self._ADDED_COLUMNS:
            existing = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if existing and column not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @staticmethod
    def _repair_evolution_contract_values(connection: sqlite3.Connection) -> None:
        """Repair values written by the early evolution schema.

        SQLite cannot alter an existing column default in place. Authority writes
        always provide these fields explicitly, so repairing legacy rows plus the
        corrected bootstrap schema gives old and new local databases one projection.
        """

        tables = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "git_repositories" in tables:
            connection.execute(
                "UPDATE git_repositories SET remote_visibility='local' "
                "WHERE remote_visibility IS NULL"
            )
        if "git_integrations" in tables:
            connection.execute(
                "UPDATE git_integrations SET conflict_refs_json='{}' "
                "WHERE conflict_refs_json IS NULL OR conflict_refs_json='[]'"
            )
            connection.execute(
                "UPDATE git_integrations SET gate_result_json='{}' WHERE gate_result_json IS NULL"
            )
        if "git_operations" in tables:
            connection.execute(
                "UPDATE git_operations SET result_json='{}' WHERE result_json IS NULL"
            )
        if "skill_invocations" in tables:
            connection.execute(
                "UPDATE skill_invocations SET effective_capabilities_json='{}' "
                "WHERE effective_capabilities_json IS NULL "
                "OR effective_capabilities_json='[]'"
            )

    @classmethod
    def _migrate_skill_definition_identity(cls, connection: sqlite3.Connection) -> None:
        """Remove the legacy owner-blind Skill identity without losing history.

        Early local databases declared ``UNIQUE(scope, workspace_id, name)`` on
        ``skill_definitions`` in addition to the owner-aware expression index. That
        table constraint makes two run-local Skills with the same name conflict even
        when their owners are different runs. SQLite cannot drop an auto-index-backed
        table constraint, so only that exact legacy shape triggers an atomic rebuild.

        Explicit legacy indexes can be dropped directly. A rebuild snapshots and
        restores every other user-created index and trigger, while the stable table
        name keeps all child foreign keys pointed at the replacement table.
        """

        present = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_definitions'"
        ).fetchone()
        if present is None:
            return

        legacy_indexes: set[str] = set()
        requires_rebuild = False
        rows = connection.execute(
            "SELECT name, \"unique\", origin, partial FROM pragma_index_list('skill_definitions')"
        ).fetchall()
        for row in rows:
            if not bool(row["unique"]) or bool(row["partial"]):
                continue
            index_name = str(row["name"])
            columns = tuple(
                item["name"]
                for item in connection.execute(
                    "SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                    (index_name,),
                ).fetchall()
            )
            if columns != ("scope", "workspace_id", "name"):
                continue
            legacy_indexes.add(index_name)
            if str(row["origin"]) == "u":
                requires_rebuild = True

        if requires_rebuild:
            cls._rebuild_skill_definitions(connection, legacy_indexes)
        else:
            for index_name in sorted(legacy_indexes):
                connection.execute(f"DROP INDEX {cls._quote_identifier(index_name)}")

        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_skill_definitions_catalog "
            "ON skill_definitions(scope, workspace_id, status, name)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_definitions_scope_name "
            "ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name)"
        )
        if not cls._has_owner_aware_skill_identity_index(connection):
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_definitions_owner_identity_v2 "
                "ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name)"
            )

    @classmethod
    def _rebuild_skill_definitions(
        cls,
        connection: sqlite3.Connection,
        legacy_indexes: set[str],
    ) -> None:
        schema_objects = [
            (str(row["type"]), str(row["name"]), str(row["sql"]))
            for row in connection.execute(
                "SELECT type,name,sql FROM sqlite_master "
                "WHERE tbl_name='skill_definitions' "
                "AND type IN ('index','trigger') AND sql IS NOT NULL "
                "ORDER BY type,name"
            ).fetchall()
            if str(row["name"]) not in legacy_indexes
        ]

        connection.commit()
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TABLE skill_definitions_owner_identity_v2 (
                  id TEXT PRIMARY KEY,
                  name TEXT NOT NULL,
                  title TEXT NOT NULL,
                  description TEXT NOT NULL,
                  scope TEXT NOT NULL,
                  workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
                  owner TEXT NOT NULL,
                  status TEXT NOT NULL,
                  version INTEGER NOT NULL DEFAULT 1,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO skill_definitions_owner_identity_v2(
                  id,name,title,description,scope,workspace_id,owner,status,
                  version,created_at,updated_at
                )
                SELECT id,name,title,description,scope,workspace_id,owner,status,
                       version,created_at,updated_at
                FROM skill_definitions
                """
            )
            connection.execute("DROP TABLE skill_definitions")
            connection.execute(
                "ALTER TABLE skill_definitions_owner_identity_v2 RENAME TO skill_definitions"
            )
            for _object_type, _object_name, statement in schema_objects:
                connection.execute(statement)
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise sqlite3.IntegrityError(
                    "Skill identity migration would violate foreign-key history"
                )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _has_owner_aware_skill_identity_index(connection: sqlite3.Connection) -> bool:
        for row in connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='index' AND tbl_name='skill_definitions' AND sql IS NOT NULL"
        ).fetchall():
            compact = "".join(str(row["sql"]).casefold().split())
            compact = compact.translate(str.maketrans("", "", '"`[]'))
            if (
                "uniqueindex" in compact
                and "onskill_definitions(scope,coalesce(workspace_id,''),owner,name)" in compact
            ):
                return True
        return False

    @staticmethod
    def _quote_identifier(value: str) -> str:
        return f'"{value.replace(chr(34), chr(34) * 2)}"'

    @staticmethod
    def _make_approval_run_optional(connection: sqlite3.Connection) -> None:
        columns = {
            row["name"]: row
            for row in connection.execute("PRAGMA table_info(approvals)").fetchall()
        }
        run_column = columns.get("run_id")
        if run_column is None or not bool(run_column["notnull"]):
            return
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.executescript(
            """
            CREATE TABLE approvals_contract_v2 (
              id TEXT PRIMARY KEY,
              workspace_id TEXT NOT NULL REFERENCES workspaces(id),
              run_id TEXT REFERENCES runs(id) ON DELETE CASCADE,
              state TEXT NOT NULL,
              kind TEXT NOT NULL,
              title TEXT NOT NULL,
              summary TEXT NOT NULL,
              details_json TEXT NOT NULL,
              continuation_kind TEXT NOT NULL DEFAULT 'runtime',
              continuation_id TEXT,
              version INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL,
              decided_at TEXT,
              decision_comment TEXT,
              decision_scope TEXT,
              continuation_dispatch_state TEXT NOT NULL DEFAULT 'none',
              continuation_lease_owner TEXT,
              continuation_lease_expires_at TEXT,
              continuation_attempt_count INTEGER NOT NULL DEFAULT 0,
              continuation_dispatched_at TEXT,
              continuation_last_error TEXT
            );
            INSERT INTO approvals_contract_v2(
              id,workspace_id,run_id,state,kind,title,summary,details_json,
              continuation_kind,continuation_id,version,created_at,decided_at,
              decision_comment,decision_scope,continuation_dispatch_state,
              continuation_lease_owner,continuation_lease_expires_at,
              continuation_attempt_count,continuation_dispatched_at,
              continuation_last_error
            )
            SELECT id,workspace_id,run_id,state,kind,title,summary,details_json,
                   continuation_kind,continuation_id,version,created_at,decided_at,
                   decision_comment,decision_scope,continuation_dispatch_state,
                   continuation_lease_owner,continuation_lease_expires_at,
                   continuation_attempt_count,continuation_dispatched_at,
                   continuation_last_error
            FROM approvals;
            DROP TABLE approvals;
            ALTER TABLE approvals_contract_v2 RENAME TO approvals;
            CREATE INDEX idx_approvals_state_created ON approvals(state, created_at DESC);
            CREATE INDEX idx_approvals_continuation_dispatch
              ON approvals(continuation_dispatch_state, continuation_lease_expires_at, created_at);
            """
        )
        connection.execute("PRAGMA foreign_keys = ON")

    def live_columns(self) -> dict[str, tuple[str, ...]]:
        with self.read_connection() as conn:
            tables = [
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            ]
            return {
                table: tuple(
                    str(row["name"])
                    for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                )
                for table in tables
            }

    def reset(self) -> None:
        with self._lock:
            if self.database_path.exists():
                self.database_path.unlink()
            self.initialize()


__all__ = ["DEFAULT_SCHEMA_PATH", "LocalStore"]
