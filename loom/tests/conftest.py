"""Shared fixtures. Postgres tests skip cleanly when no local `loom` db is
reachable; the bus tests use fakeredis (in-process) plus an optional live check.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg
import pytest

from loom.store import EventStore, default_dsn


def _pg_available(dsn: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=2):
            return True
    except Exception:
        return False


@pytest.fixture
def store() -> Iterator[EventStore]:
    """An EventStore against the local `loom` db, or skip if unavailable.

    Uses a unique run_id per test (see `run_id` fixture), so no cross-test
    cleanup is needed; the schema is ensured once here.
    """
    dsn = default_dsn()
    if not _pg_available(dsn):
        pytest.skip(f"Postgres not reachable at {dsn} (set LOOM_PG_DSN); skipping store tests")
    s = EventStore(dsn=dsn)
    s.ensure_schema()
    return s


@pytest.fixture
def run_id() -> str:
    from ulid import ULID

    return f"test-{ULID()}"


@pytest.fixture
def fake_bus_client() -> object:
    fakeredis = pytest.importorskip("fakeredis")
    return fakeredis.FakeStrictRedis(decode_responses=True)


@pytest.fixture
def live_redis_url() -> str:
    return os.environ.get("LOOM_REDIS_URL", "redis://127.0.0.1:6379/0")
