"""Browser observability + control surface — the live web dashboard (``loom web``).

The TUI (:mod:`loom.tui` / :mod:`loom.dashboard`) is the terminal-native view;
this module is the browser-native one: a single self-contained HTTP server that
lists runs, replays any run's full event log, tails a live run over
**Server-Sent Events**, and steers an active run — all against the same two
backbones every other surface uses:

- **Postgres is the truth.** Every JSON endpoint reads through
  :class:`~loom.store.EventStore` / :mod:`loom.query` — replay + projection of
  the append-only ``events`` table. The dashboard works fully (minus live tail)
  when the bus is down.
- **The bus is the now.** ``GET /api/runs/<run_id>/stream`` subscribes to
  ``loom:events:<run_id>`` via :meth:`loom.bus.Bus.subscribe` and pushes each
  committed event as an SSE ``data:`` frame as it arrives — the browser sees
  exactly the post-commit fan-out the TUI sees.
- **Steering is a command publish, never a write.** The steer button POSTs to
  ``/api/runs/<run_id>/steer``, which builds a :class:`~loom.commands.Command`
  and calls :func:`~loom.commands.publish_command` — the identical channel the
  TUI and the MCP controller use. The worker drains it and the
  :class:`~loom.commands.CommandHandler` applies the same policy gate
  (ADR-064 §6): a browser inject is untrusted context, it can never resolve a
  confirmation, and a policy denial lands as a ``CommandRejected`` audit fact.
  This server has **no** event-append path at all.

Deliberately stdlib-only (``http.server.ThreadingHTTPServer``, the
:mod:`loom.serve` house pattern) with the page inlined as string constants — no
web framework, no external assets, no CDN.

Security posture: binds **loopback by default**. A non-loopback ``--host``
exposes live steering (pause/inject/approve/…) to anyone who can reach the
port — choose it explicitly and only on a trusted network.

**Remote mode (``--remote``)** layers the :mod:`loom.remote` defense-in-depth
chain on top: the bind address comes from :func:`loom.remote.resolve_bind_host`
(the Tailscale IP — never ``0.0.0.0``), every connection must present a client
certificate signed by ``--client-ca`` (mTLS, ``CERT_REQUIRED``), the verified
cert CN must map to a role in the :class:`~loom.remote.ClientRegistry` (GETs
need ``observe`` or ``control``; steering needs ``control``), and the steer
body must be a **signed** :class:`~loom.commands.Command` that passes
:func:`~loom.commands.verify_incoming` (401 otherwise) and the
:class:`~loom.remote.ReplayGuard` (409 otherwise), and is journaled to the
:mod:`loom.command_journal` *before* publish. The command then rides the same
``publish_command`` → worker-side policy gate as every local steer — remote
mode adds gates, it never adds a write path. Loopback mode (the default) is
byte-for-byte unchanged: unsigned steering over the trusted local transport.

Wire surface:

- ``GET /``                          — the HTML dashboard (inline CSS/JS).
- ``GET /api/runs``                  — JSON run index (id, status, agent, goal,
  event_count, last_seq, …) via :func:`loom.query.find_runs`.
- ``GET /api/runs/<run_id>``         — projection + aggregates + full replay.
- ``GET /api/runs/<run_id>/stream``  — SSE live tail (``?from_start=1`` backfills
  from the stream head). One-shot ``event: error`` frame when the bus is down.
- ``POST /api/runs/<run_id>/steer``  — ``{kind, message?, source?, payload?}`` →
  a command publish. 202 on publish, 400 on a bad kind, 503 when the bus is down.
- ``GET /healthz``                   — liveness + bus/postgres status.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import ssl
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import psycopg
import typer
from pydantic import ValidationError

from loom.bus import Bus
from loom.commands import Command, CommandKind, CommandSource, publish_command, verify_incoming
from loom.events import EventType
from loom.query import find_runs, run_aggregates
from loom.remote import RemoteAuth, peer_cn, peer_has_client_auth
from loom.store import EventStore, project

#: Steering verbs the browser may issue. ``query`` is excluded — read intent is
#: served by the JSON endpoints, not a write command (control_server pattern).
STEERABLE_KINDS: frozenset[CommandKind] = frozenset(CommandKind) - {CommandKind.QUERY}

#: Event types that end a run — the SSE stream closes cleanly after one arrives
#: (nothing further can be appended to a finished/errored run's log).
_TERMINAL_TYPES: frozenset[EventType] = frozenset({EventType.RUN_FINISHED, EventType.RUN_ERRORED})

#: How many runs the index endpoint returns (newest activity first).
_RUNS_LIMIT = 200

#: Hard cap on any request body (F4). Steering commands are a few hundred
#: bytes; 4 MiB is generous headroom. A larger Content-Length is answered 413
#: without reading a single body byte.
MAX_BODY_BYTES = 4 * 1024 * 1024


class DashboardServer:
    """The observability dashboard server: replay + live SSE tail + steer.

    ``store``/``bus`` default to a fresh Postgres+Valkey backbone but can be
    injected (the test path passes the shared fixture store and a fakeredis
    bus). ``run_filter`` narrows the run index to run ids containing the
    substring (the ``loom web --run`` option). Read-only against the event
    log; the only write it can cause is a command publish.

    Remote mode: ``ssl_context`` (from :func:`loom.remote.server_ssl_context`)
    wraps every accepted connection in mTLS, and ``remote`` (a
    :class:`~loom.remote.RemoteAuth`) supplies the identity/authenticity/
    freshness gates the handler enforces above the transport. Both ``None``
    (the default) is exactly the historical loopback server.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8178,
        store: EventStore | None = None,
        bus: Bus | None = None,
        run_filter: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        remote: RemoteAuth | None = None,
    ) -> None:
        self.run_filter = run_filter
        self.remote = remote
        self._bus = bus if bus is not None else Bus()
        if store is not None:
            self._store = store
        else:
            self._store = EventStore(bus=self._bus)
            # Fail-soft: with Postgres down the server still starts (and serves
            # the page + a truthful /healthz) rather than crashing at boot.
            with contextlib.suppress(Exception):
                self._store.ensure_schema()
        if remote is not None:
            # The journal is a remote-steer precondition (audit before publish);
            # ensure its schema up front. Failure here is soft — a steer against
            # a dead Postgres answers 503 at request time (fail closed).
            with contextlib.suppress(Exception):
                from loom.command_journal import ensure_schema

                ensure_schema(dsn=self._store.dsn)
        self._httpd = _DashHTTPServer((host, port), _DashHandler, self, ssl_context=ssl_context)
        self._serve_thread: threading.Thread | None = None

    # -- lifecycle (the loom.serve house pattern) ---------------------------- #

    @property
    def address(self) -> tuple[str, int]:
        """The bound ``(host, port)`` — port is concrete even when 0 was requested."""
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    @property
    def bus(self) -> Bus:
        return self._bus

    @property
    def bus_enabled(self) -> bool:
        return self._bus.enabled

    def serve_forever(self) -> None:
        """Block serving requests until :meth:`shutdown` is called."""
        self._httpd.serve_forever()

    def start_background(self) -> None:
        """Serve on a daemon thread; returns once the socket is accepting."""
        if self._serve_thread is not None:
            raise RuntimeError("server already started")
        self._serve_thread = threading.Thread(
            target=self._httpd.serve_forever, name="loom-web", daemon=True
        )
        self._serve_thread.start()

    def shutdown(self) -> None:
        """Stop accepting and drain the socket (SSE handler threads are daemons)."""
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._serve_thread is not None:
            self._serve_thread.join(timeout=5)
            self._serve_thread = None

    # -- read surface (Postgres truth) --------------------------------------- #

    def runs_index(self) -> list[dict[str, Any]]:
        """The run index for ``GET /api/runs`` — newest activity first."""
        summaries = find_runs(limit=_RUNS_LIMIT, dsn=self._store.dsn)
        if self.run_filter:
            summaries = [s for s in summaries if self.run_filter in s.run_id]
        return [s.summarize() for s in summaries]

    def run_detail(self, run_id: str) -> dict[str, Any] | None:
        """Projection + aggregates + full replayed log, or ``None`` if unknown."""
        events = self._store.replay(run_id)
        if not events:
            return None
        state = dataclasses.asdict(project(events))
        return {
            "run_id": run_id,
            "state": state,
            "aggregates": run_aggregates(run_id, dsn=self._store.dsn),
            "events": [ev.model_dump(mode="json") for ev in events],
        }

    def healthz(self) -> dict[str, Any]:
        """Liveness + backbone status (``GET /healthz``)."""
        pg_ok = True
        try:
            with psycopg.connect(self._store.dsn, connect_timeout=2) as conn:
                conn.execute("SELECT 1")
        except Exception:
            pg_ok = False
        return {"ok": pg_ok, "postgres": pg_ok, "bus": self._bus.enabled}

    # -- control surface (a command publish — gate, not bypass) --------------- #

    def publish_steer(
        self,
        run_id: str,
        kind: CommandKind,
        *,
        source: CommandSource = "human",
        payload: dict[str, Any] | None = None,
    ) -> tuple[Command, str | None]:
        """Build + publish a steering :class:`Command`; return ``(cmd, stream_id)``.

        The ONLY write path this server has. ``stream_id`` is ``None`` when the
        bus is down (the handler maps that to a 503 — steering needs the
        command channel). Policy runs downstream, in the worker's
        :class:`~loom.commands.CommandHandler` — same gate as the TUI.
        """
        cmd = Command.new(run_id, kind, source=source, payload=payload)
        return cmd, publish_command(self._bus, cmd)

    def journal_remote(self, cmd: Command, *, verdict: str, reason: str | None = None) -> int:
        """Record a remote steer in the durable command journal (audit layer).

        Called on the accept path BEFORE publish (raises → the handler answers
        503 and nothing is published: no journal row, no remote steer) and
        best-effort on the deny paths (a rejected/replayed attempt is worth a
        row too).
        """
        from loom.command_journal import record_command

        return record_command(cmd, verdict=verdict, reason=reason, dsn=self._store.dsn)

    def settle_remote_verdict(self, command_id: str, verdict: str, reason: str | None) -> None:
        """Best-effort verdict update on an already-journaled remote command."""
        from loom.command_journal import set_verdict

        with contextlib.suppress(Exception):
            set_verdict(command_id, verdict, reason, dsn=self._store.dsn)


class _DashHTTPServer(ThreadingHTTPServer):
    """A :class:`ThreadingHTTPServer` carrying a back-reference to its owner.

    With ``ssl_context`` set, each accepted connection is wrapped (mTLS
    handshake included) in the per-connection handler thread — a peer that
    stalls or fails its handshake never blocks the accept loop, and a failed
    handshake (no cert / wrong CA) tears down just that connection.
    """

    daemon_threads = True  # SSE tails must never block shutdown
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: DashboardServer,
        *,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.owner = owner
        self.ssl_context = ssl_context

    def finish_request(self, request: Any, client_address: Any) -> None:
        if self.ssl_context is None:
            super().finish_request(request, client_address)
            return
        # wrap_socket takes over the fd (handshake happens here, on this
        # connection's own thread); a handshake failure raises and is swallowed
        # by handle_error below — the uncertified peer never reaches a handler.
        tls = self.ssl_context.wrap_socket(request, server_side=True)
        try:
            super().finish_request(tls, client_address)
        finally:
            with contextlib.suppress(OSError):
                tls.close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Routine in remote mode: failed/aborted handshakes and dropped
        # connections. Silent, matching the handler's no-access-log posture;
        # anything else falls through to the default traceback.
        exc = sys.exc_info()[1]
        if isinstance(exc, ssl.SSLError | OSError):
            return
        super().handle_error(request, client_address)


def _sse_frame(data: str, *, event: str | None = None) -> bytes:
    """Encode one SSE frame (optional ``event:`` name + ``data:`` line)."""
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {data}\n\n".encode()


class _DashHandler(BaseHTTPRequestHandler):
    """Routes the dashboard page + JSON/SSE API onto the :class:`DashboardServer`."""

    server_version = "loom-web/1"

    @property
    def _owner(self) -> DashboardServer:
        return cast("_DashHTTPServer", self.server).owner

    def log_message(self, format: str, *args: Any) -> None:
        # Silent by default: the event log is the record of work, not an access log.
        return None

    def _send_json(self, status: HTTPStatus | int, body: dict[str, Any] | list[Any]) -> None:
        payload = json.dumps(body, default=str).encode()
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, html: str) -> None:
        payload = html.encode()
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: HTTPStatus | int, message: str) -> None:
        self._send_json(status, {"error": message})

    # -- remote-mode gates (loopback mode: both are no-ops) ------------------- #

    def _remote_gate(self, *, control: bool = False) -> bool:
        """Identity layer: verified peer CN → role; deny (403) on any gap.

        Loopback mode (no ``remote`` config) always passes — the trusted local
        transport keeps its historical behavior. In remote mode the connection
        is mTLS by construction, so a missing/invalid peer cert here means
        something is deeply wrong — denied, never assumed.
        """
        remote = self._owner.remote
        if remote is None:
            return True
        conn = self.connection
        if not isinstance(conn, ssl.SSLSocket) or not peer_has_client_auth(conn):
            # F3: a CA-signed leaf without the clientAuth EKU (e.g. the
            # server's own serverAuth cert) is not a client credential.
            self._drain_body()
            self._error(
                HTTPStatus.FORBIDDEN,
                "client certificate lacks the clientAuth extended key usage",
            )
            return False
        cn = peer_cn(conn)
        role = remote.registry.role_for(cn) if cn else None
        if role is None:
            self._drain_body()  # unread body → RST would eat the error response
            self._error(HTTPStatus.FORBIDDEN, f"client certificate CN {cn!r} is not authorized")
            return False
        if control and role != "control":
            self._drain_body()
            self._error(
                HTTPStatus.FORBIDDEN,
                f"role {role!r} may observe but not steer (control role required)",
            )
            return False
        return True

    def _drain_body(self) -> None:
        """Read + discard any request body before an early error response.

        Closing the connection with unread request bytes in the receive buffer
        makes the kernel RST it, which can destroy the (already-written) error
        response on the client side. Bounded by Content-Length; best-effort.
        """
        with contextlib.suppress(ValueError, OSError):
            length = int(self.headers.get("Content-Length", 0))
            while length > 0:
                chunk = self.rfile.read(min(length, 65536))
                if not chunk:
                    break
                length -= len(chunk)

    # -- routing ------------------------------------------------------------- #

    def do_GET(self) -> None:
        if not self._remote_gate():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/":
            self._send_html(DASHBOARD_HTML)
            return
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self._owner.healthz())
            return
        if path == "/api/runs":
            try:
                self._send_json(HTTPStatus.OK, self._owner.runs_index())
            except psycopg.Error as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"postgres unavailable: {exc}")
            return
        if path.startswith("/api/runs/"):
            rest = path[len("/api/runs/") :]
            if rest.endswith("/stream"):
                self._stream(rest[: -len("/stream")])
                return
            self._detail(rest)
            return
        self._error(HTTPStatus.NOT_FOUND, f"no such route: GET {path}")

    def do_POST(self) -> None:
        if not self._remote_gate(control=True):
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path.startswith("/api/runs/") and path.endswith("/steer"):
            run_id = path[len("/api/runs/") : -len("/steer")]
            if run_id:
                if self._owner.remote is not None:
                    self._steer_remote(run_id)
                else:
                    self._steer(run_id)
                return
        self._error(HTTPStatus.NOT_FOUND, f"no such route: POST {path}")

    # -- handlers ------------------------------------------------------------ #

    def _detail(self, run_id: str) -> None:
        try:
            detail = self._owner.run_detail(run_id)
        except psycopg.Error as exc:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"postgres unavailable: {exc}")
            return
        if detail is None:
            self._error(HTTPStatus.NOT_FOUND, f"unknown run {run_id!r} — no events in the log")
            return
        self._send_json(HTTPStatus.OK, detail)

    def _stream(self, run_id: str) -> None:
        """SSE live tail: each bus event becomes one ``data:`` frame.

        Subscribes via :meth:`Bus.subscribe` (``XREAD BLOCK`` under the hood).
        ``?from_start=1`` starts from the stream head (backfill of everything
        the capped live stream retains), otherwise only new events. The stream
        closes after a terminal event (RunFinished/RunErrored) — the log of a
        finished run can't grow. Bus down → one ``event: error`` frame and
        close (fail-soft: replay via ``GET /api/runs/<id>`` still works).
        """
        query = parse_qs(urlsplit(self.path).query)
        from_start = query.get("from_start", ["0"])[0] in {"1", "true", "yes"}
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        bus = self._owner.bus
        if not bus.enabled:
            msg = {
                "error": "bus unavailable — live stream disabled; "
                "replay via GET /api/runs/<run_id> still works"
            }
            self.wfile.write(_sse_frame(json.dumps(msg), event="error"))
            return
        try:
            for _stream_id, ev in bus.subscribe(
                run_id, last_id="0" if from_start else "$", block_ms=1000
            ):
                self.wfile.write(_sse_frame(ev.model_dump_json()))
                self.wfile.flush()
                if ev.type in _TERMINAL_TYPES:
                    self.wfile.write(_sse_frame("{}", event="end"))
                    return
        except OSError:
            return  # client went away — the write raised; nothing to clean up

    def _steer(self, run_id: str) -> None:
        body = self._read_json_body()
        if body is None:
            return  # error already sent
        kind_raw = body.get("kind")
        if not isinstance(kind_raw, str) or not kind_raw:
            self._error(HTTPStatus.BAD_REQUEST, "field 'kind' (string) is required")
            return
        try:
            kind = CommandKind(kind_raw)
        except ValueError:
            known = ", ".join(sorted(k.value for k in STEERABLE_KINDS))
            self._error(HTTPStatus.BAD_REQUEST, f"unknown kind {kind_raw!r} — one of: {known}")
            return
        if kind not in STEERABLE_KINDS:
            self._error(HTTPStatus.BAD_REQUEST, f"kind {kind_raw!r} is not steerable")
            return
        source_raw = body.get("source", "human")
        if source_raw not in ("human", "controller"):
            self._error(HTTPStatus.BAD_REQUEST, "field 'source' must be 'human' or 'controller'")
            return
        extra = body.get("payload", {})
        if not isinstance(extra, dict):
            self._error(HTTPStatus.BAD_REQUEST, "field 'payload' must be a JSON object")
            return
        payload: dict[str, Any] = dict(extra)
        message = body.get("message")
        if message is not None:
            if not isinstance(message, str):
                self._error(HTTPStatus.BAD_REQUEST, "field 'message' must be a string")
                return
            payload["message"] = message
        cmd, stream_id = self._owner.publish_steer(
            run_id, kind, source=cast("CommandSource", source_raw), payload=payload
        )
        if stream_id is None:
            self._error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "bus unavailable — steering requires the command channel",
            )
            return
        self._send_json(
            HTTPStatus.ACCEPTED,
            {"ok": True, "command_id": cmd.id, "kind": kind.value, "stream_id": stream_id},
        )

    def _steer_remote(self, run_id: str) -> None:
        """The remote steer path — every layer must pass, in order.

        Transport (mTLS) and identity (control role) already held to reach
        here. This method enforces authenticity (401), freshness (409), and
        audit-before-publish (503 when the journal can't record), then hands
        the command to the SAME ``publish_command`` channel as a local steer —
        authorization (policy) still runs downstream in the worker's
        :class:`~loom.commands.CommandHandler`. Unlike the loopback path, the
        body must be a full signed ``Command`` envelope built and signed by
        the remote controller (the server never signs on a client's behalf).
        """
        remote = self._owner.remote
        assert remote is not None  # routed here only in remote mode
        body = self._read_json_body()
        if body is None:
            return  # error already sent
        try:
            cmd = Command.model_validate(body)
        except ValidationError as exc:
            self._error(
                HTTPStatus.BAD_REQUEST,
                f"remote steer requires a full signed Command envelope: {exc.error_count()} "
                "validation error(s)",
            )
            return
        if cmd.run_id != run_id:
            # The run_id is a signed field — a signed command for one run must
            # not be spliceable onto another via the URL.
            self._error(
                HTTPStatus.BAD_REQUEST,
                f"command run_id {cmd.run_id!r} does not match the URL run id {run_id!r}",
            )
            return
        if cmd.kind not in STEERABLE_KINDS:
            self._error(HTTPStatus.BAD_REQUEST, f"kind {cmd.kind.value!r} is not steerable")
            return
        if cmd.source != "controller":
            # F5: a remote controller must not sign as "human" to dodge a
            # source-keyed policy — the remote plane speaks as itself.
            self._error(
                HTTPStatus.BAD_REQUEST,
                f"remote steer commands must declare source='controller' (got {cmd.source!r})",
            )
            return
        ok, reason = verify_incoming(cmd, remote.trust_store)
        if not ok:
            with contextlib.suppress(Exception):  # audit the attempt, best-effort
                self._owner.journal_remote(cmd, verdict="rejected", reason=f"signature: {reason}")
            self._error(HTTPStatus.UNAUTHORIZED, f"signature verification failed: {reason}")
            return
        ok, reason = remote.replay_guard.check(cmd)
        if not ok:
            with contextlib.suppress(Exception):
                self._owner.journal_remote(cmd, verdict="rejected", reason=f"replay: {reason}")
            self._error(HTTPStatus.CONFLICT, reason)
            return
        try:
            self._owner.journal_remote(cmd, verdict="pending")
        except Exception:
            # Fail closed: an unauditable remote steer does not execute. The
            # replay reservation is released (F2) — nothing was published, so
            # an honest retry of the same envelope must not 409.
            remote.replay_guard.release(cmd)
            self._error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "command journal unavailable — refusing an unaudited remote steer",
            )
            return
        stream_id = publish_command(self._owner.bus, cmd)
        if stream_id is None:
            # F2: the publish failed, so the command id is un-burned — the
            # retry of this exact signed envelope is legitimate, not a replay.
            remote.replay_guard.release(cmd)
            self._owner.settle_remote_verdict(cmd.id, "rejected", "bus unavailable")
            self._error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "bus unavailable — steering requires the command channel",
            )
            return
        self._send_json(
            HTTPStatus.ACCEPTED,
            {
                "ok": True,
                "command_id": cmd.id,
                "kind": cmd.kind.value,
                "signer": cmd.signer,
                "stream_id": stream_id,
            },
        )

    def _read_json_body(self) -> dict[str, Any] | None:
        """Read + parse the body as a JSON object, or send a 400/413 and return None."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "invalid Content-Length header")
            return None
        if length > MAX_BODY_BYTES:
            # F4: refuse before reading a single body byte — no unbounded read.
            self._error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"request body too large: {length} bytes (max {MAX_BODY_BYTES})",
            )
            return None
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            self._error(HTTPStatus.BAD_REQUEST, f"malformed JSON body: {exc}")
            return None
        if not isinstance(parsed, dict):
            self._error(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
            return None
        return parsed


# --------------------------------------------------------------------------- #
# The dashboard page — inline HTML/CSS/JS, no external assets
# --------------------------------------------------------------------------- #

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>loom — observability</title>
<style>
  :root { --bg:#101418; --panel:#181e24; --line:#2a333d; --fg:#d7dde3; --dim:#7a8794;
          --accent:#5cc8ff; --ok:#68d391; --warn:#f6ad55; --err:#fc8181; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--fg);
         font:14px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
  header { display:flex; align-items:baseline; gap:12px; padding:10px 16px;
           border-bottom:1px solid var(--line); }
  header h1 { font-size:16px; margin:0; color:var(--accent); }
  #health { color:var(--dim); font-size:12px; }
  main { display:grid; grid-template-columns: 380px 1fr; gap:0;
         height:calc(100vh - 42px); }
  #runs { border-right:1px solid var(--line); overflow-y:auto; }
  #detail { overflow-y:auto; padding:12px 16px; }
  table { width:100%; border-collapse:collapse; }
  th, td { text-align:left; padding:5px 8px; border-bottom:1px solid var(--line);
           white-space:nowrap; overflow:hidden; text-overflow:ellipsis; max-width:170px; }
  th { color:var(--dim); font-weight:normal; position:sticky; top:0; background:var(--bg); }
  tbody tr { cursor:pointer; }
  tbody tr:hover { background:var(--panel); }
  tbody tr.sel { background:#1d2a36; }
  .status { font-weight:bold; }
  .status.running { color:var(--ok); } .status.paused { color:var(--warn); }
  .status.errored { color:var(--err); } .status.finished { color:var(--dim); }
  .status.idle { color:var(--dim); }
  #statebox { background:var(--panel); border:1px solid var(--line); border-radius:6px;
              padding:10px 12px; margin-bottom:10px; }
  #statebox .kv { display:inline-block; margin-right:18px; color:var(--dim); }
  #statebox .kv b { color:var(--fg); font-weight:normal; }
  #steer button { background:#223041; color:var(--fg); border:1px solid var(--line);
                  border-radius:4px; padding:4px 10px; margin:6px 6px 0 0; cursor:pointer; }
  #steer button:hover { border-color:var(--accent); color:var(--accent); }
  #confirm { color:var(--warn); margin-top:6px; }
  #events { margin-top:6px; }
  .ev { border-bottom:1px solid var(--line); padding:3px 0; }
  .ev .seq { color:var(--dim); display:inline-block; min-width:44px; }
  .ev .type { color:var(--accent); display:inline-block; min-width:180px; }
  .ev .src { color:var(--dim); display:inline-block; min-width:120px; }
  .ev .live { color:var(--ok); }
  #streamnote { color:var(--dim); font-size:12px; margin:6px 0; }
  .placeholder { color:var(--dim); padding:24px; }
</style>
</head>
<body>
<header>
  <h1>loom</h1>
  <span>event-sourced run observability</span>
  <span id="health">…</span>
</header>
<main>
  <section id="runs">
    <table>
      <thead><tr><th>run</th><th>status</th><th>agent</th><th>ev</th></tr></thead>
      <tbody id="runrows"></tbody>
    </table>
  </section>
  <section id="detail">
    <div class="placeholder" id="hint">select a run to inspect its log + live stream</div>
    <div id="statebox" style="display:none">
      <div>
        <span class="kv">run <b id="d-run"></b></span>
        <span class="kv">status <b id="d-status"></b></span>
        <span class="kv">agent <b id="d-agent"></b></span>
      </div>
      <div>
        <span class="kv">goal <b id="d-goal"></b></span>
      </div>
      <div>
        <span class="kv">events <b id="d-count"></b></span>
        <span class="kv">turns <b id="d-turns"></b></span>
        <span class="kv">tokens <b id="d-tokens"></b></span>
        <span class="kv">est cost <b id="d-cost"></b></span>
      </div>
      <div id="confirm" style="display:none"></div>
      <div id="steer"></div>
    </div>
    <div id="streamnote" style="display:none"></div>
    <div id="events"></div>
  </section>
</main>
<script>
"use strict";
let selected = null;
let source = null;
const ACTIVE = ["running", "paused", "idle"];
const KINDS = ["pause", "resume", "interrupt", "inject", "approve", "deny"];

function esc(s) {
  return String(s).replace(/[&<>"]/g, c =>
    ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
}

async function refreshHealth() {
  try {
    const h = await (await fetch("/healthz")).json();
    document.getElementById("health").textContent =
      "pg:" + (h.postgres ? "up" : "DOWN") + "  bus:" + (h.bus ? "up" : "down");
  } catch (e) {
    document.getElementById("health").textContent = "server unreachable";
  }
}

async function refreshRuns() {
  let runs;
  try { runs = await (await fetch("/api/runs")).json(); } catch (e) { return; }
  if (!Array.isArray(runs)) return;
  const tbody = document.getElementById("runrows");
  tbody.innerHTML = runs.map(r =>
    '<tr data-run="' + esc(r.run_id) + '"' +
    (r.run_id === selected ? ' class="sel"' : '') + '>' +
    '<td title="' + esc(r.run_id) + '">' + esc(r.run_id) + '</td>' +
    '<td class="status ' + esc(r.status) + '">' + esc(r.status) +
    (r.awaiting_confirmation ? " ⚠" : "") + '</td>' +
    '<td>' + esc(r.agent || "-") + '</td>' +
    '<td>' + esc(r.event_count) + '</td></tr>').join("");
  for (const tr of tbody.querySelectorAll("tr")) {
    tr.onclick = () => selectRun(tr.dataset.run);
  }
}

function eventRow(ev, live) {
  const payload = JSON.stringify(ev.payload || {});
  return '<div class="ev' + '">' +
    '<span class="seq">' + esc(ev.seq) + '</span>' +
    '<span class="type' + (live ? ' live' : '') + '">' + esc(ev.type) + '</span>' +
    '<span class="src">' + esc(ev.source) + '</span> ' +
    esc(payload.length > 220 ? payload.slice(0, 219) + "…" : payload) + '</div>';
}

function renderSteer(state) {
  const steer = document.getElementById("steer");
  if (!ACTIVE.includes(state.status)) { steer.innerHTML = ""; return; }
  steer.innerHTML = KINDS.map(k =>
    '<button data-kind="' + k + '">' + k + '</button>').join("");
  for (const btn of steer.querySelectorAll("button")) {
    btn.onclick = () => steerRun(btn.dataset.kind);
  }
}

async function steerRun(kind) {
  const body = { kind: kind };
  if (kind === "inject") {
    const msg = prompt("message to inject:");
    if (msg === null) return;
    body.message = msg;
  }
  const resp = await fetch("/api/runs/" + encodeURIComponent(selected) + "/steer", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const out = await resp.json();
  if (!resp.ok) alert("steer failed: " + (out.error || resp.status));
  setTimeout(() => selectRun(selected), 300);
}

async function selectRun(runId) {
  selected = runId;
  if (source) { source.close(); source = null; }
  const resp = await fetch("/api/runs/" + encodeURIComponent(runId));
  if (!resp.ok) return;
  const d = await resp.json();
  document.getElementById("hint").style.display = "none";
  document.getElementById("statebox").style.display = "";
  document.getElementById("d-run").textContent = d.run_id;
  document.getElementById("d-status").textContent = d.state.status;
  document.getElementById("d-agent").textContent = d.state.agent || "-";
  document.getElementById("d-goal").textContent = d.state.goal || "-";
  document.getElementById("d-count").textContent = d.state.event_count;
  document.getElementById("d-turns").textContent = d.aggregates.turns;
  document.getElementById("d-tokens").textContent =
    d.aggregates.tokens_in + " in / " + d.aggregates.tokens_out + " out";
  document.getElementById("d-cost").textContent =
    "$" + Number(d.aggregates.cost_usd).toFixed(4);
  const confirm = document.getElementById("confirm");
  if (d.state.awaiting_confirmation) {
    confirm.style.display = "";
    confirm.textContent = "awaiting confirmation: " + d.state.confirmation_prompt;
  } else { confirm.style.display = "none"; }
  renderSteer(d.state);
  document.getElementById("events").innerHTML =
    d.events.map(ev => eventRow(ev, false)).join("");
  refreshRuns();
  openStream(runId);
}

function openStream(runId) {
  const note = document.getElementById("streamnote");
  note.style.display = "";
  note.textContent = "live: connecting…";
  source = new EventSource(
    "/api/runs/" + encodeURIComponent(runId) + "/stream");
  source.onopen = () => { note.textContent = "live: streaming (bus fan-out)"; };
  source.onmessage = (m) => {
    try {
      const ev = JSON.parse(m.data);
      document.getElementById("events").insertAdjacentHTML(
        "beforeend", eventRow(ev, true));
      document.getElementById("d-count").textContent = ev.seq + 1;
    } catch (e) { /* ignore malformed frame */ }
  };
  source.addEventListener("error", (m) => {
    if (m.data) {
      note.textContent = "live: " + JSON.parse(m.data).error;
      source.close();
    } else {
      note.textContent = "live: disconnected (replay above is still the truth)";
    }
  });
  source.addEventListener("end", () => {
    note.textContent = "live: run reached a terminal state — stream closed";
    source.close();
  });
}

refreshHealth();
refreshRuns();
setInterval(refreshHealth, 10000);
setInterval(refreshRuns, 5000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (cli.py wires this in)
# --------------------------------------------------------------------------- #


def register(app: typer.Typer) -> None:
    """Mount ``loom web`` — the browser observability + control surface."""

    @app.command()
    def web(
        host: str = typer.Option(
            "",
            "--host",
            help=(
                "Bind address. Default: loopback (127.0.0.1); with --remote, the "
                "Tailscale interface IP. A non-loopback host without --remote "
                "exposes live STEERING (pause/inject/approve/…) to anyone who can "
                "reach the port — choose it explicitly and only on a trusted "
                "network. The unspecified address (0.0.0.0/::) is always refused "
                "in remote mode."
            ),
        ),
        port: int = typer.Option(8178, "--port", help="Port to serve on."),
        run: str = typer.Option(
            "", "--run", help="Only list runs whose id contains this substring."
        ),
        remote: bool = typer.Option(
            False,
            "--remote",
            help=(
                "Serve the user-authorized remote control plane: mTLS "
                "(client cert REQUIRED), cert-CN roles (observe/control), signed "
                "steering commands, replay defense, and journaled audit. Requires "
                "--server-cert/--server-key/--client-ca (see loom.remote for the "
                "PKI bootstrap). Binds the tailnet IP — never 0.0.0.0."
            ),
        ),
        server_cert: str = typer.Option(
            "", "--server-cert", help="Remote mode: the server's TLS certificate (PEM)."
        ),
        server_key: str = typer.Option(
            "", "--server-key", help="Remote mode: the server's TLS private key (PEM)."
        ),
        client_ca: str = typer.Option(
            "",
            "--client-ca",
            help="Remote mode: the CA that signs authorized CLIENT certificates (PEM).",
        ),
    ) -> None:
        """Serve the live browser dashboard: runs, replay, SSE tail, steering.

        Postgres replay is the truth (works with the bus down); the SSE tail
        rides the ``loom:events:<run_id>`` fan-out; steer buttons publish
        commands to ``loom:commands:<run_id>`` — the same channel + policy gate
        as the TUI. Ctrl-C shuts down cleanly. ``--remote`` opts in to the
        mTLS + signed-command control plane (see the module docstring); without
        it the server behaves exactly as it always has.
        """
        import time
        from pathlib import Path

        from loom.job import Job

        ssl_ctx: ssl.SSLContext | None = None
        remote_auth: RemoteAuth | None = None
        if remote:
            from loom.remote import resolve_bind_host, server_ssl_context

            missing = [
                flag
                for flag, value in (
                    ("--server-cert", server_cert),
                    ("--server-key", server_key),
                    ("--client-ca", client_ca),
                )
                if not value
            ]
            if missing:
                typer.echo(f"--remote requires {', '.join(missing)}", err=True)
                raise typer.Exit(code=2)
            try:
                bind_host = resolve_bind_host(host or None)
            except (ValueError, RuntimeError) as exc:
                typer.echo(str(exc), err=True)
                raise typer.Exit(code=2) from exc
            ssl_ctx = server_ssl_context(Path(server_cert), Path(server_key), Path(client_ca))
            remote_auth = RemoteAuth.default()
        else:
            bind_host = host or "127.0.0.1"

        server = DashboardServer(
            host=bind_host,
            port=port,
            run_filter=run or None,
            ssl_context=ssl_ctx,
            remote=remote_auth,
        )
        bound_host, bound_port = server.address
        scheme = "https" if remote else "http"
        typer.echo(
            f"loom web → {scheme}://{bound_host}:{bound_port}  "
            f"(bus={'up' if server.bus_enabled else 'down — replay only'}"
            f"{f', run~{run}' if run else ''})",
            err=True,
        )
        if remote and remote_auth is not None:
            typer.echo(
                "remote mode: mTLS client cert REQUIRED; steering needs a control-role "
                "CN + a signed, fresh command (journaled before publish). "
                f"clients={remote_auth.registry.path}  "
                f"trusted signers={remote_auth.trust_store.path}",
                err=True,
            )
        elif bound_host not in ("127.0.0.1", "::1", "localhost"):
            typer.echo(
                "WARNING: non-loopback bind — steering is exposed to the network",
                err=True,
            )
        typer.echo(
            "GET / | /api/runs | /api/runs/<id> | /api/runs/<id>/stream (SSE) | "
            "/healthz | POST /api/runs/<id>/steer   (Ctrl-C to stop)",
            err=True,
        )
        with Job("loom web") as job:
            bar = job.bar("uptime", total=1_000_000)
            server.start_background()
            heartbeat = 0
            try:
                while True:
                    time.sleep(1.0)
                    heartbeat += 1
                    bar.update(heartbeat, message="serving")
            except KeyboardInterrupt:  # pragma: no cover - interactive
                typer.echo("\nshutting down …", err=True)
            finally:
                server.shutdown()
