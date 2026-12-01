"""The teardown report must survive its own last step failing.

``tests/test_lifespan_teardown.py`` covers the first half of this: one failing
step no longer skips the rest, and the failures are re-raised together as an
``ExceptionGroup``. This file covers the hole left in that shape.

``shutdown_store_executor()`` sits alone in the innermost ``finally``, and the
``if failures: raise ExceptionGroup`` sits *after* that ``try/finally``. An
exception escaping the ``finally`` therefore aborts the block and skips the raise:
every failure already collected -- the abandoned runtime drain, the NATS close that
started the cascade -- is silently discarded, and the shutdown reports only
"the pool would not join". That is the loudest possible way to lose the report,
because joining a pool whose workers are stuck inside a store call is exactly the
step most likely to raise in the failure modes that get here at all.

The whole thing is driven through ``TestClient(create_app())``, whose context
manager runs the real lifespan.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from punty.store import executor as store_executor


def _app(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from punty.api.app import create_app
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_RATE_LIMIT_RPS", "1000")
    monkeypatch.setenv("PUNTY_RATE_LIMIT_BURST", "1000")
    get_settings.cache_clear()
    return TestClient(create_app())


def _joining_pool_fails(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    """Make the pool join raise *after* really joining, so no threads leak."""

    from punty.api import app as app_module

    real = store_executor.shutdown_store_executor

    def join_then_fail(**kwargs: object) -> None:
        real()
        raise RuntimeError(message)

    monkeypatch.setattr(app_module, "shutdown_store_executor", join_then_fail)


def test_a_failing_pool_join_does_not_discard_the_earlier_failures(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both failures must reach the operator, not just the last one."""

    async def explode() -> None:
        raise RuntimeError("database is gone")

    with pytest.raises(ExceptionGroup) as caught, _app(monkeypatch) as client:
        monkeypatch.setattr(client.app.state.harness.nats, "close", explode)
        _joining_pool_fails(monkeypatch, "worker thread would not join")

    messages = {str(error) for error in caught.value.exceptions}
    assert messages == {"database is gone", "worker thread would not join"}, (
        "the teardown report was truncated by its own last step"
    )


def test_a_failing_pool_join_is_reported_on_an_otherwise_clean_shutdown(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is collected like every other step, so it is neither swallowed nor bare.

    Bare would be almost as bad: a caller that catches ``ExceptionGroup`` to report
    a failed shutdown would miss this one entirely.
    """

    with pytest.raises(ExceptionGroup) as caught, _app(monkeypatch) as client:
        assert client.get("/api/v1/health").status_code == 200
        _joining_pool_fails(monkeypatch, "worker thread would not join")

    assert [str(error) for error in caught.value.exceptions] == ["worker thread would not join"]


def test_the_pool_is_still_joined_when_every_earlier_step_failed(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the two above: the unconditional join is genuinely reached.

    Without it the assertions above would be satisfiable by a lifespan that simply
    never gets to the join at all.
    """

    def _explode(message: str):
        async def step(*args: object, **kwargs: object) -> None:
            raise RuntimeError(message)

        return step

    with pytest.raises(ExceptionGroup) as caught, _app(monkeypatch) as client:
        harness = client.app.state.harness
        monkeypatch.setattr(harness.scheduler, "close", _explode("scheduler wedged"))
        monkeypatch.setattr(client.app.state.projector, "close", _explode("projector wedged"))
        monkeypatch.setattr(harness.nats, "close", _explode("nats down"))
        monkeypatch.setattr(harness.hub, "close_observers", _explode("hub down"))
        monkeypatch.setattr(harness.hooks, "close", _explode("hooks wedged"))

    assert store_executor._executor is None, "the store pool was never joined"
    assert len(caught.value.exceptions) == 5
