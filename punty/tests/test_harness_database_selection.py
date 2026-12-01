"""The harness fixture's database is selectable, and the selection actually binds.

Every application-level test — including all of the runtime race guards written
during the hardening pass — drives the app through ``harness_env``, which pinned
SQLite unconditionally. ``SqlStore``'s own docstring warns that a green SQLite
suite is not evidence about concurrency: its process-wide ``RLock`` serialises the
exact interleaving those guards exist to catch. So the race work was proven
against the one adapter that cannot exhibit the races.

``PUNTY_TEST_HARNESS_PG=1`` now points the same fixtures at a throwaway migrated
PostgreSQL database. This file exists because that switch is the kind of thing that
gets quietly neutered: if it stops taking effect, every race test keeps passing —
on SQLite — and the coverage silently evaporates with nothing turning red.
"""

from __future__ import annotations

import os

import pytest

from tests.conftest import DEFAULT_TEST_PG_URL, harness_database_url


class _Request:
    """Stands in for the pytest request; records whether the PG factory was asked for."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.asked: list[str] = []

    def getfixturevalue(self, name: str) -> object:
        self.asked.append(name)
        return lambda: self.url


def test_the_default_stays_sqlite_so_the_offline_suite_needs_no_server(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PUNTY_TEST_HARNESS_PG", raising=False)
    request = _Request("postgresql://unused/db")

    url = harness_database_url(request, tmp_path)  # type: ignore[arg-type]

    assert url.startswith("sqlite:///")
    assert request.asked == [], (
        "the PostgreSQL fixture was resolved even though the override is off; "
        "that turns every harness test into a skip on a box with no server"
    )


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes"])
def test_the_override_switches_to_a_throwaway_postgres_database(
    tmp_path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PUNTY_TEST_HARNESS_PG", value)
    request = _Request("postgresql://harness@127.0.0.1:5434/harness_test_abc")

    url = harness_database_url(request, tmp_path)  # type: ignore[arg-type]

    assert url.startswith("postgresql://"), (
        f"PUNTY_TEST_HARNESS_PG={value!r} did not switch the harness off SQLite, so "
        "the runtime race guards would keep running against the adapter whose "
        "process lock makes the races they test unreachable"
    )
    assert request.asked == ["pg_database"], (
        "the throwaway-database factory was not used; sharing one database across "
        "tests leaks state between them"
    )


@pytest.mark.parametrize("value", ["", "0", "no", "off"])
def test_an_unset_or_falsey_value_is_not_treated_as_opt_in(
    tmp_path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PUNTY_TEST_HARNESS_PG", value)
    assert harness_database_url(_Request("postgresql://x/y"), tmp_path).startswith("sqlite:///")  # type: ignore[arg-type]


@pytest.mark.skipif(
    os.getenv("PUNTY_TEST_HARNESS_PG", "").strip().lower() not in {"1", "true", "yes"},
    reason="only meaningful when the suite was asked to run against PostgreSQL",
)
def test_when_asked_for_postgres_the_running_app_really_is_on_postgres(harness_env) -> None:
    """End to end: the app the tests build is talking to PostgreSQL, not SQLite.

    The unit checks above verify the selection function. This verifies the wiring —
    that ``harness_env`` passes the chosen URL to the settings the app reads, which
    is the part a refactor could break while leaving the function correct.
    """

    from punty.config import get_settings

    get_settings.cache_clear()
    assert get_settings().db_url.startswith("postgresql://"), (
        "PUNTY_TEST_HARNESS_PG was set but the app is still on SQLite"
    )
    assert DEFAULT_TEST_PG_URL  # the module's documented endpoint, referenced not guessed
