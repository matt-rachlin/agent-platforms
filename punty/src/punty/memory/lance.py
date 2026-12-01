from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from punty.time import iso_now


class LanceMemoryIndex:
    """Durable LanceDB text index used alongside the authoritative SQL memory rows.

    The index is *derived*: SQL is authoritative, every hit is re-read from SQL by id,
    and the whole table can be dropped and rebuilt from SQL at any time
    (:meth:`rebuild`). A missing, unconfigured, or corrupt index degrades retrieval to
    the SQL scan; it can never fabricate or authorise a memory.
    """

    TABLE = "harness_memory"

    def __init__(self, uri: str | None) -> None:
        self.uri = uri
        self._db: Any = None
        self._table: Any = None
        self._error: str | None = None
        self._last_rebuild_at: str | None = None
        self._last_rebuild_rows: int | None = None
        if uri:
            self._open(uri)

    @property
    def configured(self) -> bool:
        return bool(self.uri)

    def _open(self, uri: str) -> None:
        try:
            import lancedb  # type: ignore[import-untyped]

            if "://" not in uri:
                Path(uri).expanduser().resolve().mkdir(parents=True, exist_ok=True)
            # Local LanceDB does not need the remote-request thread pool. Disabling it
            # avoids keeping non-daemon workers alive during API shutdown.
            self._db = lancedb.connect(uri, request_thread_pool=0)
            names = self._db.table_names()
            if self.TABLE in names:
                self._table = self._db.open_table(self.TABLE)
            else:
                self._table = self._db.create_table(
                    self.TABLE,
                    data=[self._schema_row()],
                )
                self._table.delete("id = '__schema__'")
            self._table.create_fts_index("content", replace=True)
        except Exception as error:
            self._error = str(error)
            self._db = None
            self._table = None

    @staticmethod
    def _schema_row() -> dict[str, str]:
        return {
            "id": "__schema__",
            "workspace_id": "",
            "namespace": "",
            "kind": "",
            "content": "",
            "source_refs": "[]",
        }

    @staticmethod
    def _row(item: dict[str, Any]) -> dict[str, str]:
        return {
            "id": str(item["id"]),
            "workspace_id": str(item["workspace_id"]),
            "namespace": str(item["namespace"]),
            "kind": str(item["kind"]),
            "content": str(item["content"]),
            "source_refs": json.dumps(item.get("source_refs", [])),
        }

    def upsert(self, item: dict[str, Any]) -> None:
        if self._table is None:
            return
        item_id = str(item["id"])
        safe_id = item_id.replace("'", "''")
        self._table.delete(f"id = '{safe_id}'")
        self._table.add([self._row(item)])

    def delete(self, memory_id: str) -> None:
        if self._table is not None:
            safe_id = memory_id.replace("'", "''")
            self._table.delete(f"id = '{safe_id}'")

    def rebuild(
        self, items: list[dict[str, Any]], workspace_id: str | None = None
    ) -> dict[str, Any]:
        """Replace the index contents with ``items``, the authoritative SQL rows.

        Scoped to one workspace when ``workspace_id`` is given, so a single knowledge
        base can be reindexed without discarding the rest of the index.
        """

        started = iso_now()
        if not self.configured:
            return {
                "rebuilt": False,
                "reason": "LANCEDB_URI is not configured",
                "indexed_rows": 0,
                "started_at": started,
                "completed_at": iso_now(),
            }
        if self._table is None and self.uri is not None:
            # A lost or never-created Lance directory is exactly the case this path
            # exists for: try once more to open it before giving up.
            self._error = None
            self._open(self.uri)
        if self._table is None:
            return {
                "rebuilt": False,
                "reason": self._error or "LanceDB index is not connected",
                "indexed_rows": 0,
                "started_at": started,
                "completed_at": iso_now(),
            }
        rows = [self._row(item) for item in items]
        try:
            if workspace_id is None:
                # Drop and recreate: a rebuild must also discard rows whose SQL row is
                # gone, including rows written by an older schema.
                if self.TABLE in self._db.table_names():
                    self._db.drop_table(self.TABLE)
                self._table = self._db.create_table(self.TABLE, data=[self._schema_row(), *rows])
                self._table.delete("id = '__schema__'")
            else:
                safe_workspace = workspace_id.replace("'", "''")
                self._table.delete(f"workspace_id = '{safe_workspace}'")
                if rows:
                    self._table.add(rows)
            self._table.create_fts_index("content", replace=True)
        except Exception as error:  # pragma: no cover - depends on the lancedb backend
            self._error = str(error)
            return {
                "rebuilt": False,
                "reason": self._error,
                "indexed_rows": 0,
                "started_at": started,
                "completed_at": iso_now(),
            }
        self._error = None
        self._last_rebuild_at = iso_now()
        self._last_rebuild_rows = len(rows)
        return {
            "rebuilt": True,
            "reason": None,
            "indexed_rows": len(rows),
            "started_at": started,
            "completed_at": self._last_rebuild_at,
        }

    def row_count(self) -> int:
        if self._table is None:
            return 0
        try:
            return int(self._table.count_rows())
        except Exception as error:  # pragma: no cover - depends on the lancedb backend
            self._error = str(error)
            return 0

    def search(
        self,
        workspace_id: str,
        query: str,
        namespace: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if self._table is None or not query.strip():
            return []
        try:
            safe_workspace = workspace_id.replace("'", "''")
            predicate = f"workspace_id = '{safe_workspace}'"
            if namespace is not None:
                safe_namespace = namespace.replace("'", "''")
                predicate += f" AND namespace = '{safe_namespace}'"
            rows = (
                self._table.search(query, query_type="fts").where(predicate).limit(limit).to_list()
            )
            result = [dict(row) for row in rows]
            for row in result:
                row["source_refs"] = json.loads(row.get("source_refs") or "[]")
            return result
        except Exception as error:
            self._error = str(error)
            return []

    def health(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "connected": self._table is not None,
            "uri": self.uri,
            "last_error": self._error,
            # The index is derived from SQL and may be discarded and rebuilt at will.
            "derived": True,
            "optional": True,
            "rebuildable": True,
            "authority": "sql",
            "last_rebuild_at": self._last_rebuild_at,
            "last_rebuild_rows": self._last_rebuild_rows,
        }
