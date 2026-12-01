"""Bus: publish/subscribe over Valkey Streams (fakeredis + optional live)."""

from __future__ import annotations

import threading

import pytest

from loom.bus import Bus, redis_url, stream_key
from loom.events import Event, EventType


def test_stream_key() -> None:
    assert stream_key("r1") == "loom:events:r1"


def test_disabled_bus_is_silent_noop() -> None:
    # No client and a bogus URL → disabled, every op no-ops without raising.
    bus = Bus.__new__(Bus)
    bus._enabled = False
    bus._r = None
    ev = Event.new("r1", EventType.RUN_STARTED, "o", {"agent": "a"})
    assert bus.enabled is False
    assert bus.publish(ev) is None
    assert bus.read_since("r1") == []
    assert list(bus.subscribe("r1")) == []


def test_publish_and_read_since_fakeredis(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    assert bus.enabled
    ev = Event.new("r1", EventType.RUN_STARTED, "o", {"agent": "a", "goal": "g"}).with_seq(0)
    sid = bus.publish(ev)
    assert sid is not None
    got = bus.read_since("r1")
    assert len(got) == 1
    assert got[0][1] == ev


def test_read_since_only_returns_run(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    bus.publish(Event.new("r1", EventType.RUN_STARTED, "o", {"agent": "a"}).with_seq(0))
    bus.publish(Event.new("r2", EventType.RUN_STARTED, "o", {"agent": "b"}).with_seq(0))
    assert len(bus.read_since("r1")) == 1
    assert len(bus.read_since("r2")) == 1


def test_subscribe_blocks_then_yields_live(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    received: list[Event] = []

    def consume() -> None:
        for _sid, ev in bus.subscribe("r1", last_id="0", block_ms=200):
            received.append(ev)
            if len(received) >= 2:
                return

    t = threading.Thread(target=consume)
    t.start()
    bus.publish(Event.new("r1", EventType.RUN_STARTED, "o", {"agent": "a"}).with_seq(0))
    bus.publish(Event.new("r1", EventType.RUN_FINISHED, "o", {"result": "ok"}).with_seq(1))
    t.join(timeout=5)
    assert not t.is_alive()
    assert [e.type for e in received] == [EventType.RUN_STARTED, EventType.RUN_FINISHED]


def _live_bus_or_skip() -> Bus:
    bus = Bus()
    if not bus.enabled:
        pytest.skip(f"live Valkey not reachable at {redis_url()}; skipping live bus test")
    return bus


def test_live_valkey_round_trip() -> None:
    bus = _live_bus_or_skip()
    from ulid import ULID

    run = f"livetest-{ULID()}"
    ev = Event.new(run, EventType.RUN_STARTED, "o", {"agent": "a"}).with_seq(0)
    bus.publish(ev)
    got = bus.read_since(run)
    assert [e.id for _sid, e in got] == [ev.id]
