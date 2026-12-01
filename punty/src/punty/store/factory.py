"""Store selection.

SQLite stays the default so the offline demo suite never depends on a server.
Setting ``PUNTY_DB_URL`` to a ``postgresql://`` URL swaps in the durable
adapter with no other change to the application wiring.
"""

from __future__ import annotations

from punty.config import Settings
from punty.store.base import SqlStore
from punty.store.sqlite import DEFAULT_SCHEMA_PATH, LocalStore

POSTGRES_SCHEMES = ("postgres://", "postgresql://", "postgresql+")


def is_postgres_url(url: str) -> bool:
    return url.startswith(POSTGRES_SCHEMES)


def create_store(settings: Settings) -> SqlStore:
    if is_postgres_url(settings.db_url):
        from punty.store.postgres import PostgresStore

        return PostgresStore(settings.db_url)
    return LocalStore(settings.database_path, DEFAULT_SCHEMA_PATH)


__all__ = ["POSTGRES_SCHEMES", "create_store", "is_postgres_url"]
