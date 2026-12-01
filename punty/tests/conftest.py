from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

#: Local development DSN, matching the convention already used by
#: ``.env.example`` and ``deploy/compose.yaml``. Override with
#: ``PUNTY_TEST_PG_URL``. Every PostgreSQL test skips when this endpoint is
#: unreachable, so the offline demo suite stays green with no server running.
DEFAULT_TEST_PG_URL = "postgresql://harness:harness@127.0.0.1:5434/harness"


def harness_database_url(request: pytest.FixtureRequest, data: Path) -> str:
    """SQLite by default; PostgreSQL when ``PUNTY_TEST_HARNESS_PG`` asks for it.

    The application-level tests — including every runtime race test written during
    the hardening pass — drive the app through ``harness_env``, which pinned SQLite
    unconditionally. That mattered more than it looks: ``SqlStore``'s own docstring
    warns that a green SQLite suite is not evidence about concurrency, because its
    process-wide ``RLock`` serialises the very interleaving those tests exist to
    produce. So the race guards were proven against the one adapter that cannot
    exhibit the races.

    This makes that pin overridable instead of rewriting the tests. Default
    behaviour is untouched, so the offline suite still needs no server; with
    ``PUNTY_TEST_HARNESS_PG=1`` each test gets its own throwaway migrated database
    via the existing ``pg_database`` factory, and the same tests run against real
    PostgreSQL semantics — row locks, MVCC, genuinely concurrent writers.

    The fixture is resolved lazily, only when the variable is set, so a box with no
    PostgreSQL does not turn the whole suite into skips.
    """

    if os.getenv("PUNTY_TEST_HARNESS_PG", "").strip().lower() not in {"1", "true", "yes"}:
        return f"sqlite:///{data / 'harness.db'}"
    return str(request.getfixturevalue("pg_database")())


@pytest.fixture()
def harness_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Path:
    data = tmp_path / "data"
    workspaces = tmp_path / "workspaces"
    artifacts = tmp_path / "artifacts"
    monkeypatch.setenv("PUNTY_DATA_DIR", str(data))
    monkeypatch.setenv("PUNTY_WORKSPACE_ROOT", str(workspaces))
    monkeypatch.setenv("PUNTY_WORKSPACE_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("PUNTY_ARTIFACT_ROOT", str(artifacts))
    monkeypatch.setenv("PUNTY_DB_URL", harness_database_url(request, data))
    monkeypatch.setenv("PUNTY_DEMO_SEED", "false")
    monkeypatch.setenv("PUNTY_MODE", "demo")
    monkeypatch.setenv("PUNTY_RUNTIME", "demo")
    monkeypatch.setenv("PUNTY_FAKE_MODEL_ENABLED", "true")
    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "false")
    monkeypatch.delenv("NATS_URL", raising=False)
    monkeypatch.delenv("LANCEDB_URI", raising=False)
    monkeypatch.setenv("PUNTY_LOCAL_EXECUTOR_ENABLED", "true")
    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "false")
    # Sandbox execution against a mutable image tag is refused by default, and the
    # suite runs against a locally built ``:dev`` image rather than a published
    # digest. Accept the weakened posture here explicitly; that the default is
    # fail-closed is itself asserted in tests/test_podman_sandbox.py.
    monkeypatch.setenv("PUNTY_ALLOW_UNPINNED_SANDBOX_IMAGE", "1")
    monkeypatch.setenv("PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION", "false")
    monkeypatch.setenv("PUNTY_STATIC_APP_DIR", str(Path.cwd() / "apps/static-demo"))
    monkeypatch.setenv("PUNTY_SCHEMA_DIR", str(Path.cwd() / "schemas"))
    monkeypatch.setenv("PUNTY_EXAMPLES_DIR", str(Path.cwd() / "examples"))
    from punty.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture()
def state(harness_env: Path):
    from punty.api.app import build_state

    return build_state()


# PostgreSQL support --------------------------------------------------------------
def admin_dsn() -> str:
    return os.getenv("PUNTY_TEST_PG_URL", DEFAULT_TEST_PG_URL)


def postgres_reachable(dsn: str, timeout: float = 2.0) -> tuple[bool, str]:
    try:
        import psycopg
    except ModuleNotFoundError:  # pragma: no cover - production extra absent
        return False, "psycopg is not installed (install the 'production' extra)"
    try:
        with psycopg.connect(dsn, connect_timeout=int(timeout)) as connection:
            connection.execute("SELECT 1")
    except Exception as error:  # noqa: BLE001 - any failure means "skip"
        return False, str(error).strip().splitlines()[0]
    return True, ""


@pytest.fixture(scope="session")
def pg_admin_dsn() -> str:
    """Session DSN for a reachable PostgreSQL, or skip the whole test."""
    dsn = admin_dsn()
    reachable, reason = postgres_reachable(dsn)
    if not reachable:
        if os.getenv("PUNTY_REQUIRE_POSTGRES_TESTS", "").lower() in {"1", "true", "yes"}:
            pytest.fail(f"required PostgreSQL is not reachable at {_redact(dsn)}: {reason}")
        pytest.skip(f"PostgreSQL is not reachable at {_redact(dsn)}: {reason}")
    return dsn


@pytest.fixture()
def pg_database(pg_admin_dsn: str) -> Iterator[Callable[[], str]]:
    """Factory creating throwaway databases; each is dropped after the test."""
    import psycopg

    created: list[str] = []
    base = pg_admin_dsn

    def make() -> str:
        name = f"harness_test_{secrets.token_hex(6)}"
        with psycopg.connect(base, autocommit=True) as connection:
            connection.execute(f'CREATE DATABASE "{name}"')
        created.append(name)
        return _with_database(base, name)

    yield make

    with psycopg.connect(base, autocommit=True) as connection:
        for name in created:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (name,)
            )
            connection.execute(f'DROP DATABASE IF EXISTS "{name}"')


@pytest.fixture()
def pg_store(pg_database: Callable[[], str]) -> Iterator[object]:
    """A migrated :class:`PostgresStore` on its own throwaway database."""
    from punty.store.postgres import PostgresStore

    store = PostgresStore(pg_database(), max_size=8)
    try:
        yield store
    finally:
        store.close()


@pytest.fixture()
def sqlite_store(tmp_path: Path) -> Iterator[object]:
    from punty.store.sqlite import LocalStore

    yield LocalStore(tmp_path / "authority.db")


@pytest.fixture(params=["sqlite", "postgres"])
def any_store(request: pytest.FixtureRequest) -> object:
    """Run a test against both adapters; the PostgreSQL leg skips when offline."""
    if request.param == "sqlite":
        return request.getfixturevalue("sqlite_store")
    return request.getfixturevalue("pg_store")


def _with_database(dsn: str, name: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{name}", parts.query, parts.fragment))


def _redact(dsn: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(dsn)
    if parts.password:
        return urlunsplit(
            (parts.scheme, parts.netloc.replace(f":{parts.password}", ":***"), parts.path, "", "")
        )
    return dsn
