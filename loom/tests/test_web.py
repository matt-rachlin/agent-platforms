"""The browser observability + control surface — ``loom web`` (loom.web).

Starts a real :class:`~loom.web.DashboardServer` on an ephemeral port against
the real Postgres-backed ``EventStore`` (the conftest ``store`` fixture, which
skips cleanly when no local ``loom`` db is reachable) and a fakeredis-backed
:class:`~loom.bus.Bus`, and drives it over HTTP with httpx — the same wire path
a browser uses. The SSE tests read the stream incrementally while events are
appended through the store's real post-commit fan-out; the steer tests assert
the command actually lands on ``loom:commands:<run_id>`` (the gate, never a
direct event write).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import psycopg
import pytest

from loom.bus import Bus, command_stream_key
from loom.commands import Command
from loom.events import Event, EventType
from loom.store import EventStore
from loom.web import DASHBOARD_HTML, DashboardServer


@pytest.fixture
def bus(fake_bus_client: object) -> Bus:
    return Bus(client=fake_bus_client)  # type: ignore[arg-type]


@pytest.fixture
def wired_store(store: EventStore, bus: Bus, run_id: str) -> Iterator[EventStore]:
    """The fixture store re-wired to publish to the fakeredis bus.

    Appends go through the real EventStore path: Postgres commit first, then
    the bus fan-out — exactly what the SSE endpoint tails. Rows created under
    the test's unique ``run_id`` are deleted on teardown.
    """
    wired = EventStore(dsn=store.dsn, bus=bus)
    yield wired
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM events WHERE run_id = %s", (run_id,))


@pytest.fixture
def server(wired_store: EventStore, bus: Bus) -> Iterator[DashboardServer]:
    """A serving DashboardServer on an ephemeral port, torn down after the test."""
    srv = DashboardServer(host="127.0.0.1", port=0, store=wired_store, bus=bus)
    srv.start_background()
    try:
        yield srv
    finally:
        srv.shutdown()


def _base_url(srv: DashboardServer) -> str:
    host, port = srv.address
    return f"http://{host}:{port}"


def _start_run(store: EventStore, run_id: str, *, goal: str = "test the dashboard") -> None:
    store.append_event(
        Event.new(run_id, EventType.RUN_STARTED, "orchestrator", {"agent": "webtest", "goal": goal})
    )


def _take_data_frames(lines: Iterator[str], n: int) -> list[dict[str, Any]]:
    """Collect the next ``n`` SSE ``data:`` payloads from a line iterator."""
    out: list[dict[str, Any]] = []
    for line in lines:
        if line.startswith("data: "):
            out.append(json.loads(line[len("data: ") :]))
            if len(out) == n:
                break
    return out


# --------------------------------------------------------------------------- #
# healthz + the dashboard page
# --------------------------------------------------------------------------- #


def test_healthz_reports_bus_and_postgres_up(server: DashboardServer) -> None:
    with httpx.Client() as client:
        resp = client.get(f"{_base_url(server)}/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["postgres"] is True
    assert body["bus"] is True


def test_healthz_reports_postgres_down(bus: Bus) -> None:
    # A store pointed at a non-listening port: liveness answers, pg flagged down.
    dead = EventStore(dsn="postgresql://127.0.0.1:1/loom", bus=bus)
    srv = DashboardServer(host="127.0.0.1", port=0, store=dead, bus=bus)
    srv.start_background()
    try:
        with httpx.Client() as client:
            resp = client.get(f"{_base_url(srv)}/healthz")
        assert resp.status_code == 200
        assert resp.json()["postgres"] is False
    finally:
        srv.shutdown()


def test_root_serves_the_inline_dashboard_page(server: DashboardServer) -> None:
    with httpx.Client() as client:
        resp = client.get(f"{_base_url(server)}/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.text == DASHBOARD_HTML
    # Self-contained: inline script + EventSource wiring, no external assets.
    assert "EventSource" in resp.text
    assert "http://" not in resp.text.replace("http://{bound_host}", "")
    assert "/api/runs" in resp.text


# --------------------------------------------------------------------------- #
# JSON read surface — the Postgres truth
# --------------------------------------------------------------------------- #


def test_api_runs_lists_the_run(
    server: DashboardServer, wired_store: EventStore, run_id: str
) -> None:
    _start_run(wired_store, run_id)
    with httpx.Client() as client:
        resp = client.get(f"{_base_url(server)}/api/runs")
    assert resp.status_code == 200
    runs = resp.json()
    ours = next(r for r in runs if r["run_id"] == run_id)
    assert ours["status"] == "running"
    assert ours["agent"] == "webtest"
    assert ours["goal"] == "test the dashboard"
    assert ours["event_count"] == 1
    assert ours["last_seq"] == 0


def test_api_runs_applies_the_run_filter(wired_store: EventStore, bus: Bus, run_id: str) -> None:
    _start_run(wired_store, run_id)
    srv = DashboardServer(
        host="127.0.0.1", port=0, store=wired_store, bus=bus, run_filter=run_id[-10:]
    )
    srv.start_background()
    try:
        with httpx.Client() as client:
            resp = client.get(f"{_base_url(srv)}/api/runs")
        runs = resp.json()
        assert [r["run_id"] for r in runs] == [run_id]
    finally:
        srv.shutdown()


def test_api_run_detail_returns_state_aggregates_and_full_replay(
    server: DashboardServer, wired_store: EventStore, run_id: str
) -> None:
    _start_run(wired_store, run_id)
    wired_store.append_event(
        Event.new(
            run_id, EventType.MESSAGE_EMITTED, "worker:w1", {"role": "assistant", "text": "hi"}
        )
    )
    wired_store.append_event(
        Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": "done"})
    )
    with httpx.Client() as client:
        resp = client.get(f"{_base_url(server)}/api/runs/{run_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == run_id
    assert body["state"]["status"] == "finished"
    assert body["state"]["result"] == "done"
    assert body["state"]["messages"] == [{"role": "assistant", "text": "hi"}]
    assert body["aggregates"]["event_count"] == 3
    assert "cost_usd" in body["aggregates"]
    assert "total_tokens" in body["aggregates"]
    types = [ev["type"] for ev in body["events"]]
    assert types == ["RunStarted", "MessageEmitted", "RunFinished"]
    assert [ev["seq"] for ev in body["events"]] == [0, 1, 2]


def test_unknown_run_detail_is_404(server: DashboardServer) -> None:
    with httpx.Client() as client:
        resp = client.get(f"{_base_url(server)}/api/runs/no-such-run")
    assert resp.status_code == 404
    assert "error" in resp.json()


def test_unknown_route_is_404(server: DashboardServer) -> None:
    with httpx.Client() as client:
        resp = client.get(f"{_base_url(server)}/api/nope")
    assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# SSE live stream — the bus fan-out, framed for the browser
# --------------------------------------------------------------------------- #


def test_sse_stream_backfills_and_then_delivers_live_events(
    server: DashboardServer, wired_store: EventStore, run_id: str
) -> None:
    _start_run(wired_store, run_id)
    wired_store.append_event(
        Event.new(run_id, EventType.OBSERVATION_RECEIVED, "worker:w1", {"observation": "ok"})
    )
    url = f"{_base_url(server)}/api/runs/{run_id}/stream?from_start=1"
    with httpx.Client(timeout=15.0) as client, client.stream("GET", url) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        lines = resp.iter_lines()
        # Backfill: the two events already on the stream arrive first.
        backfill = _take_data_frames(lines, 2)
        assert [f["type"] for f in backfill] == ["RunStarted", "ObservationReceived"]
        assert backfill[0]["run_id"] == run_id
        assert backfill[0]["payload"]["agent"] == "webtest"
        # Live: an event appended NOW (Postgres commit → bus fan-out) arrives
        # on the open connection; the terminal event also closes the stream.
        wired_store.append_event(
            Event.new(run_id, EventType.RUN_FINISHED, "orchestrator", {"result": "done"})
        )
        live = _take_data_frames(lines, 1)
        assert live[0]["type"] == "RunFinished"
        assert live[0]["seq"] == 2
        # After the terminal event the server sends `event: end` and closes.
        tail = list(lines)
    assert any(line.startswith("event: end") for line in tail)


def test_sse_stream_without_from_start_skips_history(
    server: DashboardServer, wired_store: EventStore, run_id: str
) -> None:
    _start_run(wired_store, run_id)
    url = f"{_base_url(server)}/api/runs/{run_id}/stream"
    with httpx.Client(timeout=15.0) as client, client.stream("GET", url) as resp:
        assert resp.status_code == 200
        lines = resp.iter_lines()
        # Nothing backfilled ("$" cursor): the first frame is the event
        # published after the subscription started. Give the handler a beat to
        # reach its first XREAD before publishing.
        import time

        time.sleep(0.3)
        wired_store.append_event(
            Event.new(run_id, EventType.RUN_ERRORED, "orchestrator", {"error": "interrupted"})
        )
        frames = _take_data_frames(lines, 1)
    assert [f["type"] for f in frames] == ["RunErrored"]


def test_sse_stream_bus_down_sends_one_shot_error_and_closes(
    wired_store: EventStore, run_id: str
) -> None:
    down = Bus.__new__(Bus)  # the test_bus.py disabled-bus construction
    down._enabled = False
    down._r = None
    srv = DashboardServer(host="127.0.0.1", port=0, store=wired_store, bus=down)
    srv.start_background()
    try:
        _start_run(wired_store, run_id)
        with (
            httpx.Client(timeout=10.0) as client,
            client.stream("GET", f"{_base_url(srv)}/api/runs/{run_id}/stream") as resp,
        ):
            assert resp.status_code == 200
            all_lines = list(resp.iter_lines())  # one-shot: the stream closes itself
        assert any(line.startswith("event: error") for line in all_lines)
        data = next(line for line in all_lines if line.startswith("data: "))
        assert "bus unavailable" in json.loads(data[len("data: ") :])["error"]
        # Fail-soft: replay via the JSON endpoint still serves the full log.
        with httpx.Client() as client:
            detail = client.get(f"{_base_url(srv)}/api/runs/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["state"]["status"] == "running"
    finally:
        srv.shutdown()


# --------------------------------------------------------------------------- #
# Steering — a command publish onto loom:commands:<run_id>, never an event write
# --------------------------------------------------------------------------- #


def test_steer_publishes_a_command_on_the_command_channel(
    server: DashboardServer, wired_store: EventStore, bus: Bus, run_id: str
) -> None:
    _start_run(wired_store, run_id)
    with httpx.Client() as client:
        resp = client.post(f"{_base_url(server)}/api/runs/{run_id}/steer", json={"kind": "pause"})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["kind"] == "pause"

    # The command landed on loom:commands:<run_id> — the worker's drain channel.
    raw = bus.read_raw_since(command_stream_key(run_id))
    assert len(raw) == 1
    cmd = Command.model_validate_json(raw[0][1])
    assert cmd.kind.value == "pause"
    assert cmd.run_id == run_id
    assert cmd.source == "human"
    assert cmd.id == body["command_id"]

    # Gate, not bypass: publishing wrote NO event — only the worker's
    # CommandHandler (policy included) may turn a command into facts.
    assert len(wired_store.replay(run_id)) == 1


def test_steer_inject_carries_the_message_payload(
    server: DashboardServer, bus: Bus, run_id: str
) -> None:
    with httpx.Client() as client:
        resp = client.post(
            f"{_base_url(server)}/api/runs/{run_id}/steer",
            json={"kind": "inject", "message": "focus on the tests", "source": "controller"},
        )
    assert resp.status_code == 202
    raw = bus.read_raw_since(command_stream_key(run_id))
    cmd = Command.model_validate_json(raw[0][1])
    assert cmd.kind.value == "inject"
    assert cmd.source == "controller"
    assert cmd.payload["message"] == "focus on the tests"


def test_steer_rejects_unknown_kind_and_query(server: DashboardServer, run_id: str) -> None:
    with httpx.Client() as client:
        bad = client.post(
            f"{_base_url(server)}/api/runs/{run_id}/steer", json={"kind": "self-destruct"}
        )
        query = client.post(f"{_base_url(server)}/api/runs/{run_id}/steer", json={"kind": "query"})
        missing = client.post(f"{_base_url(server)}/api/runs/{run_id}/steer", json={})
        bad_source = client.post(
            f"{_base_url(server)}/api/runs/{run_id}/steer",
            json={"kind": "pause", "source": "root"},
        )
    assert bad.status_code == 400
    assert "self-destruct" in bad.json()["error"]
    assert query.status_code == 400
    assert missing.status_code == 400
    assert bad_source.status_code == 400


def test_steer_with_bus_down_is_503(wired_store: EventStore, run_id: str) -> None:
    down = Bus.__new__(Bus)
    down._enabled = False
    down._r = None
    srv = DashboardServer(host="127.0.0.1", port=0, store=wired_store, bus=down)
    srv.start_background()
    try:
        with httpx.Client() as client:
            resp = client.post(f"{_base_url(srv)}/api/runs/{run_id}/steer", json={"kind": "pause"})
        assert resp.status_code == 503
        assert "bus unavailable" in resp.json()["error"]
    finally:
        srv.shutdown()


def test_steer_malformed_json_is_400(server: DashboardServer, run_id: str) -> None:
    with httpx.Client() as client:
        resp = client.post(
            f"{_base_url(server)}/api/runs/{run_id}/steer",
            content=b"{not valid json",
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 400
    assert "error" in resp.json()


def test_oversize_content_length_is_413_without_reading_the_body(
    server: DashboardServer, run_id: str
) -> None:
    # F4: a Content-Length over the cap is refused up front — the server
    # answers 413 before reading a single body byte (none is ever sent here).
    import http.client

    from loom.web import MAX_BODY_BYTES

    host, port = server.address
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.putrequest("POST", f"/api/runs/{run_id}/steer")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
        conn.endheaders()  # headers only — no body follows
        resp = conn.getresponse()
        assert resp.status == 413
        assert b"too large" in resp.read()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# CLI seam
# --------------------------------------------------------------------------- #


def test_register_mounts_the_web_command() -> None:
    import typer

    from loom.web import register

    app = typer.Typer()
    register(app)
    assert any(cmd.callback and cmd.callback.__name__ == "web" for cmd in app.registered_commands)


# --------------------------------------------------------------------------- #
# --remote CLI guards (added by the remote-transport wave; loopback default
# behavior is asserted unchanged by every test above)
# --------------------------------------------------------------------------- #


def _web_app() -> Any:
    import typer

    from loom.web import register

    app = typer.Typer()
    register(app)

    @app.command()
    def _placeholder() -> None:  # keeps `web` addressable as a named subcommand
        pass  # pragma: no cover

    return app


def test_web_remote_requires_cert_material() -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(_web_app(), ["web", "--remote"])
    assert result.exit_code == 2


def test_web_remote_refuses_unspecified_bind_host(tmp_path: Any) -> None:
    # The hard rail through the CLI: --remote with --host 0.0.0.0 exits before
    # any socket exists (cert paths may be anything — bind safety runs first).
    from typer.testing import CliRunner

    result = CliRunner().invoke(
        _web_app(),
        [
            "web",
            "--remote",
            "--host",
            "0.0.0.0",
            "--server-cert",
            str(tmp_path / "s.crt"),
            "--server-key",
            str(tmp_path / "s.key"),
            "--client-ca",
            str(tmp_path / "ca.crt"),
        ],
    )
    assert result.exit_code == 2
