"""Shutdown must complete even when one teardown step fails.

The lifespan's ``finally`` was a bare sequence of awaits. The first step to raise
skipped every later one, and the steps that matter most are at the end: the
runtime drain (without which in-flight runs are abandoned with no terminal event
and stay ``running`` in the journal forever) and the store executor join (without
which worker threads are dropped while holding open transactions).

``NatsOutboxRelay.close()`` releases a consumer lease — a live database call made
while shutting down — then drains the client. In a compose or systemd stack the
database or the broker routinely goes away first, so this is the ordinary case,
not an exotic one.

Driven through ``TestClient(create_app())``, whose context manager runs the real
lifespan; the failure is injected between startup and shutdown.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from punty.store import executor as store_executor


def _app(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from punty.api.app import create_app
    from punty.config import get_settings

    # Nothing here should be refused by the transport guards.
    monkeypatch.setenv("PUNTY_RATE_LIMIT_RPS", "1000")
    monkeypatch.setenv("PUNTY_RATE_LIMIT_BURST", "1000")
    get_settings.cache_clear()
    return TestClient(create_app())


def test_a_failing_teardown_step_does_not_skip_the_runtime_drain(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drained: list[str] = []

    async def explode() -> None:
        raise RuntimeError("database is gone")

    async def record_drain(**kwargs: object) -> None:
        drained.append("runtime")

    with pytest.raises(ExceptionGroup) as caught, _app(monkeypatch) as client:
        harness = client.app.state.harness
        monkeypatch.setattr(harness.nats, "close", explode)
        monkeypatch.setattr(harness.runtime, "close", record_drain, raising=False)

    assert drained == ["runtime"], "the drain was skipped by the earlier failure"
    assert store_executor._executor is None, "store worker threads were never joined"
    failures = caught.value.exceptions
    assert any(
        isinstance(error, RuntimeError) and "database is gone" in str(error) for error in failures
    ), "the failure was swallowed instead of surfaced"


def test_every_later_step_still_runs_when_an_early_one_fails(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole tail of the sequence, not just the step after the failure."""

    ran: list[str] = []

    async def explode() -> None:
        raise RuntimeError("scheduler wedged")

    def _record(label: str):
        async def step(*args: object, **kwargs: object) -> None:
            ran.append(label)

        return step

    with pytest.raises(ExceptionGroup), _app(monkeypatch) as client:
        harness = client.app.state.harness
        monkeypatch.setattr(harness.scheduler, "close", explode)
        monkeypatch.setattr(client.app.state.projector, "close", _record("projector"))
        monkeypatch.setattr(harness.nats, "close", _record("nats"))
        monkeypatch.setattr(harness.runtime, "close", _record("runtime"), raising=False)
        monkeypatch.setattr(harness.hub, "close_observers", _record("hub"))
        monkeypatch.setattr(harness.hooks, "close", _record("hooks"))

    assert ran == ["projector", "nats", "runtime", "hub", "hooks"]
    assert store_executor._executor is None


def test_several_failing_steps_are_all_reported(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teardown that fails twice must not hide either failure."""

    def _explode(message: str):
        async def step(*args: object, **kwargs: object) -> None:
            raise RuntimeError(message)

        return step

    with pytest.raises(ExceptionGroup) as caught, _app(monkeypatch) as client:
        harness = client.app.state.harness
        monkeypatch.setattr(harness.nats, "close", _explode("nats down"))
        monkeypatch.setattr(harness.hooks, "close", _explode("hooks wedged"))

    messages = {str(error) for error in caught.value.exceptions}
    assert messages == {"nats down", "hooks wedged"}
    assert store_executor._executor is None


def test_a_clean_shutdown_raises_nothing_and_joins_the_store_pool(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control case: without an injected failure the assertions above discriminate."""

    with _app(monkeypatch) as client:
        assert client.get("/api/v1/health").status_code == 200

    assert store_executor._executor is None
