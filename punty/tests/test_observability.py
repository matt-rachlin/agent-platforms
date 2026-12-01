"""Logging must be configured, honour PUNTY_LOG_LEVEL, and carry correlation.

Before this existed the service configured logging nowhere and ``PUNTY_LOG_LEVEL``
was read into Settings and consumed by nothing, so an operator who set it got
silence and a production incident had no diagnosable record.
"""

from __future__ import annotations

import json
import logging

import pytest

from punty import observability
from punty.observability import (
    bound_correlation,
    configure_logging,
    correlation_id,
    run_id,
)


@pytest.fixture(autouse=True)
def _restore_logging() -> None:
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    observability._CONFIGURED = False
    yield
    root.handlers = handlers
    root.setLevel(level)
    observability._CONFIGURED = False


def _emit(capsys: pytest.CaptureFixture[str], **kwargs) -> str:
    configure_logging(force=True, **kwargs)
    logging.getLogger("punty.test").warning("boundary crossed", extra={"tool": "shell.exec"})
    return capsys.readouterr().err.strip()


def test_json_output_is_one_parseable_object_per_line(capsys) -> None:
    payload = json.loads(_emit(capsys, level="INFO", log_format="json"))
    assert payload["level"] == "WARNING"
    assert payload["message"] == "boundary crossed"
    assert payload["logger"] == "punty.test"
    # Caller-supplied ``extra`` survives; that is what makes a line queryable.
    assert payload["tool"] == "shell.exec"
    assert "timestamp" in payload


def test_configured_level_is_actually_applied(capsys) -> None:
    configure_logging(level="ERROR", log_format="json", force=True)
    logging.getLogger("punty.test").warning("should be filtered")
    assert capsys.readouterr().err.strip() == ""

    configure_logging(level="DEBUG", log_format="json", force=True)
    logging.getLogger("punty.test").debug("should be emitted")
    assert "should be emitted" in capsys.readouterr().err


def test_correlation_is_attached_to_every_record_under_the_binding(capsys) -> None:
    configure_logging(level="INFO", log_format="json", force=True)
    with bound_correlation(correlation="req-abc", run="run-42"):
        logging.getLogger("punty.test").info("inside")
    payload = json.loads(capsys.readouterr().err.strip())
    assert payload["correlation_id"] == "req-abc"
    assert payload["run_id"] == "run-42"


def test_binding_is_restored_afterwards() -> None:
    assert correlation_id.get() is None
    with bound_correlation(correlation="req-1", run="run-1"):
        assert correlation_id.get() == "req-1"
        assert run_id.get() == "run-1"
    assert correlation_id.get() is None
    assert run_id.get() is None


def test_unserialisable_extra_does_not_break_the_line(capsys) -> None:
    configure_logging(level="INFO", log_format="json", force=True)
    logging.getLogger("punty.test").info("odd", extra={"thing": object()})
    payload = json.loads(capsys.readouterr().err.strip())
    assert payload["message"] == "odd"
    assert isinstance(payload["thing"], str)


def test_configuration_replaces_handlers_rather_than_stacking(capsys) -> None:
    configure_logging(level="INFO", log_format="json", force=True)
    configure_logging(level="INFO", log_format="json", force=True)
    logging.getLogger("punty.test").info("once")
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_text_format_appends_correlation_only_when_set(capsys) -> None:
    configure_logging(level="INFO", log_format="text", force=True)
    logging.getLogger("punty.test").info("bare")
    assert "[" not in capsys.readouterr().err.split("bare")[-1]

    with bound_correlation(correlation="req-9"):
        logging.getLogger("punty.test").info("tagged")
    assert "correlation_id=req-9" in capsys.readouterr().err


def test_credentials_are_redacted_by_the_handler_itself(capsys) -> None:
    """Redaction must survive reconfiguration.

    It used to be installed onto whatever handlers existed at startup, so replacing
    the handler dropped it. Attaching it as the handler is built makes that
    impossible.
    """

    configure_logging(level="INFO", log_format="json", force=True)
    # Reconfigure, exactly the sequence that previously lost the filter.
    configure_logging(level="INFO", log_format="json", force=True)

    secret = "sk-" + "live-4f9c2b7ae1d84c0fa6b3e5d7c9a1f2e6"
    logging.getLogger("punty.test").info("calling provider with %s", secret)

    line = capsys.readouterr().err.strip()
    assert secret not in line, "credential reached the log stream"
    payload = json.loads(line)
    assert payload["message"] != ""


# --- request correlation, end to end ----------------------------------------------


def test_every_response_carries_a_correlation_id(harness_env) -> None:
    from fastapi.testclient import TestClient

    from punty.api.app import CORRELATION_HEADER, create_app

    with TestClient(create_app()) as client:
        response = client.get("/api/v1/system/event-contract")
        assert response.status_code == 200
        assert response.headers[CORRELATION_HEADER]

        # Two requests must not share an id, or the header cannot isolate one of them.
        other = client.get("/api/v1/system/event-contract")
        assert other.headers[CORRELATION_HEADER] != response.headers[CORRELATION_HEADER]


def test_an_inbound_correlation_id_survives_the_hop(harness_env) -> None:
    from fastapi.testclient import TestClient

    from punty.api.app import CORRELATION_HEADER, create_app

    with TestClient(create_app()) as client:
        response = client.get(
            "/api/v1/system/event-contract",
            headers={CORRELATION_HEADER: "edge-request-7"},
        )
        assert response.headers[CORRELATION_HEADER] == "edge-request-7"


def test_a_hostile_correlation_id_is_sanitised(harness_env) -> None:
    """The value is attacker-controlled and lands in log lines and a response header."""

    from fastapi.testclient import TestClient

    from punty.api.app import CORRELATION_HEADER, create_app

    with TestClient(create_app()) as client:
        response = client.get(
            "/api/v1/system/event-contract",
            headers={CORRELATION_HEADER: "abc\tdef" + "x" * 400},
        )
        echoed = response.headers[CORRELATION_HEADER]
        assert len(echoed) <= 128
        assert "\t" not in echoed and "\n" not in echoed and "\r" not in echoed


# --- event hub key retention -------------------------------------------------------


def test_event_hub_evicts_cold_keys_but_never_one_with_a_waiter() -> None:
    """The wake-up maps are keyed by run id and previously grew without bound."""

    import asyncio as _asyncio

    from punty.events.hub import EventHub

    async def scenario() -> None:
        hub = EventHub()
        hub.MAX_TRACKED_KEYS = 8

        # Park a real waiter on one key; it must survive whatever pressure follows.
        held = "run-held"
        waiter = _asyncio.create_task(hub.wait(held, after_sequence=10_000, timeout=5.0))
        while hub._waiters.get(held, 0) == 0:
            await _asyncio.sleep(0)

        for index in range(100):
            await hub._notify(f"run-cold-{index}", index)

        assert len(hub._conditions) <= hub.MAX_TRACKED_KEYS
        assert held in hub._conditions, "evicted a key that had a live waiter"

        # Releasing the waiter lets the key become evictable like any other.
        await hub._notify(held, 10_001)
        assert await waiter is True
        assert hub._waiters.get(held) is None

    _asyncio.run(scenario())


def test_a_waiter_is_woken_even_under_maximum_key_pressure() -> None:
    """Regression: eviction must not orphan the Condition a waiter is parked on.

    Reachable only when every other tracked key is waiter-held: the eviction sweep
    skips those, runs off the end of the map, and deletes the key that was just
    inserted. If ``wait`` registered itself only *after* fetching its condition, the
    key it is about to park on is exactly the one deleted — ``_notify`` then builds a
    fresh Condition and ``notify_all`` reaches nobody, so the waiter sleeps until its
    timeout even though its event arrived.
    """

    import asyncio as _asyncio

    from punty.events.hub import EventHub

    async def scenario() -> None:
        hub = EventHub()
        hub.MAX_TRACKED_KEYS = 1

        # Fill the single slot with a key that has a live waiter, so the eviction
        # sweep cannot reclaim it and must walk on to the newest entry.
        occupied = _asyncio.create_task(hub.wait("run-occupied", 0, timeout=5.0))
        while hub._waiters.get("run-occupied", 0) == 0:
            await _asyncio.sleep(0)

        # A second waiter now arrives on a different key, pushing the map over cap.
        target = _asyncio.create_task(hub.wait("run-target", 0, timeout=5.0))
        while hub._waiters.get("run-target", 0) == 0:
            await _asyncio.sleep(0)

        await hub._notify("run-target", 1)
        assert await target is True, "waiter missed a notify it should have received"

        await hub._notify("run-occupied", 1)
        assert await occupied is True

    _asyncio.run(scenario())
