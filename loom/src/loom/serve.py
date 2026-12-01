"""Served job mode — a long-lived pipeline job server (ADR-065 §2, Mode-B gap #9).

``loom pipeline run`` is the one-shot stdin→stdout surface: one process, one job,
exit. A *deployed* pipeline container instead wants to accept jobs continuously
over its lifetime — the "server mode accepts jobs over a socket/HTTP for
long-lived container deployments" of ADR-065 §2. This module is that server.

It is deliberately stdlib-only (``http.server.ThreadingHTTPServer`` +
``BaseHTTPRequestHandler``): a deployed pipeline runtime already carries
Postgres+Valkey clients, jsonschema, and the agent stack — adding a web framework
to accept a POST would be weight for no gain. Concurrency is a bounded
:class:`~concurrent.futures.ThreadPoolExecutor` (``--max-concurrent``); load in
excess of a bounded queue (``--max-queue``) is **shed loudly** with HTTP 429, so a
deployed automator degrades visibly instead of growing its heap until the OOM
killer takes the container.

**The durable job record IS the event log.** Job bookkeeping here (the
job_id→state map) lives only in memory; it is a thin routing handle over the real
thing, which is the same Postgres-backed Loom run every other mode emits. A
served job is watchable in ``loom dashboard`` and resumable via ``loom pipeline
resume`` exactly like a one-shot run, because under the hood it *is* a
``run_pipeline`` call. In-memory finished records are FIFO-capped
(:data:`_RETAIN_FINISHED`) so a server that has handled a million jobs does not
retain a million dicts — the authoritative history is queried from the log.

Wire protocol (all bodies ``application/json``; every error is ``{"error": ...}``
with a 4xx/5xx):

- ``POST /jobs`` — ``{"pipeline", "version"?, "input", "stub"?, "use_cache"?}``.
  Validates the pipeline is registered and ``input`` is an object, then submits to
  the pool and responds **immediately** ``202 {"job_id", "status": "accepted"}``.
  The ``job_id`` (a server ULID) is the client's handle; the underlying Loom
  ``run_id`` is generated inside :func:`~loom.pipeline_run.run_pipeline` and
  surfaces in the status response once the job completes.
- ``GET /jobs/<job_id>`` — ``{"job_id", "state", "run_id"?, "result"?, "error"?}``
  where ``state`` is ``queued`` | ``running`` | ``done`` | ``failed``.
- ``GET /healthz`` — ``{"ok", "pipelines": [...], "bus": bool}``.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, cast

from ulid import ULID

from loom.bus import Bus
from loom.pipeline import registry as pipeline_registry
from loom.pipeline_run import BadInput, run_pipeline
from loom.store import EventStore

if TYPE_CHECKING:
    from loom.pipeline import PipelineResult
    from loom.worker import RunSink

#: How many *finished* (done/failed) job records to retain in memory before FIFO
#: eviction — the log is the durable record, this map is just a routing cache.
_RETAIN_FINISHED = 256


class JobState(StrEnum):
    """Lifecycle of a served job as seen through the server's in-memory handle."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


@dataclass
class _JobRecord:
    """A server-side handle over one submitted job (the log is the real record)."""

    job_id: str
    pipeline: str
    version: str | None
    state: JobState = JobState.QUEUED
    run_id: str | None = None
    result: PipelineResult | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the ``GET /jobs/<id>`` response."""
        body: dict[str, Any] = {"job_id": self.job_id, "state": self.state.value}
        if self.run_id is not None:
            body["run_id"] = self.run_id
        if self.result is not None:
            body["result"] = self.result.model_dump(mode="json")
        if self.error is not None:
            body["error"] = self.error
        return body


class PipelineServer:
    """A long-lived HTTP server that runs registered pipelines as background jobs.

    Concurrency is capped by ``max_concurrent`` (the pool width); the number of
    jobs simultaneously queued-or-running is capped by ``max_queue`` — a ``POST``
    that would exceed it is refused with 429 rather than silently buffered. The
    ``store``/``bus`` default to a fresh Postgres+Valkey backbone but can be
    injected (the test path passes the shared fixture store).
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8177,
        max_concurrent: int = 2,
        max_queue: int = 16,
        stub: bool = False,
        store: RunSink | None = None,
        bus: Bus | None = None,
        retain_finished: int = _RETAIN_FINISHED,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        self.max_concurrent = max_concurrent
        self.max_queue = max_queue
        self.force_stub = stub
        self.retain_finished = retain_finished

        self._bus = bus if bus is not None else Bus()
        if store is not None:
            self._store: RunSink = store
        else:
            es = EventStore(bus=self._bus)
            es.ensure_schema()
            self._store = es

        self._executor = ThreadPoolExecutor(
            max_workers=max_concurrent, thread_name_prefix="loom-job"
        )
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, _JobRecord] = OrderedDict()
        self._finished: deque[str] = deque()
        #: queued + running — the number POST checks against ``max_queue``.
        self._inflight = 0

        self._httpd = _JobHTTPServer((host, port), _JobHandler, self)
        self._serve_thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------- #

    @property
    def address(self) -> tuple[str, int]:
        """The bound ``(host, port)`` — port is concrete even when 0 was requested."""
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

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
            target=self._httpd.serve_forever, name="loom-serve", daemon=True
        )
        self._serve_thread.start()

    def shutdown(self) -> None:
        """Stop accepting, drain the socket, and shut the worker pool down."""
        self._httpd.shutdown()
        self._httpd.server_close()
        self._executor.shutdown(wait=True)
        if self._serve_thread is not None:
            self._serve_thread.join(timeout=5)
            self._serve_thread = None

    # -- job submission / lookup ------------------------------------------- #

    def submit(
        self,
        *,
        pipeline: str,
        version: str | None,
        job_input: dict[str, Any],
        stub: bool,
        use_cache: bool,
    ) -> _JobRecord:
        """Register a job and hand it to the pool. Caller has already validated.

        Raises :class:`QueueFull` when queued+running would exceed ``max_queue``.
        """
        job_id = f"job-{ULID()}"
        record = _JobRecord(job_id=job_id, pipeline=pipeline, version=version)
        with self._lock:
            if self._inflight >= self.max_queue:
                raise QueueFull(self._inflight, self.max_queue)
            self._inflight += 1
            self._jobs[job_id] = record
        self._executor.submit(self._run, record, job_input, self.force_stub or stub, use_cache)
        return record

    def get(self, job_id: str) -> _JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def _run(
        self, record: _JobRecord, job_input: dict[str, Any], stub: bool, use_cache: bool
    ) -> None:
        """Worker-thread body: run the pipeline, then record the outcome."""
        with self._lock:
            record.state = JobState.RUNNING
        try:
            spec = pipeline_registry.get(record.pipeline, version=record.version)
            result = run_pipeline(
                spec, job_input, self._store, self._bus, stub=stub, use_cache=use_cache
            )
        except BadInput as exc:
            self._finish(record, JobState.FAILED, error=f"bad input: {exc}")
        except Exception as exc:
            self._finish(record, JobState.FAILED, error=f"server error: {exc}")
        else:
            self._finish(record, JobState.DONE, result=result)

    def _finish(
        self,
        record: _JobRecord,
        state: JobState,
        *,
        result: PipelineResult | None = None,
        error: str | None = None,
    ) -> None:
        """Transition a job to a terminal state and FIFO-evict old finished records."""
        with self._lock:
            record.state = state
            if result is not None:
                record.result = result
                record.run_id = result.run_id or None
            if error is not None:
                record.error = error
            self._inflight -= 1
            self._finished.append(record.job_id)
            while len(self._finished) > self.retain_finished:
                evicted = self._finished.popleft()
                self._jobs.pop(evicted, None)

    def healthz(self) -> dict[str, Any]:
        """Liveness + capability snapshot (``GET /healthz``)."""
        import loom.pipelines  # noqa: F401 - ensure the reference pipelines are registered

        return {
            "ok": True,
            "pipelines": pipeline_registry.names(),
            "bus": self._bus.enabled,
        }


class QueueFull(Exception):
    """Raised by :meth:`PipelineServer.submit` when the bounded queue is saturated."""

    def __init__(self, inflight: int, max_queue: int) -> None:
        super().__init__(f"queue full: {inflight} in flight, max {max_queue}")
        self.inflight = inflight
        self.max_queue = max_queue


class _JobHTTPServer(ThreadingHTTPServer):
    """A :class:`ThreadingHTTPServer` that carries a back-reference to its owner."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: PipelineServer,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.owner = owner


class _JobHandler(BaseHTTPRequestHandler):
    """Routes ``/jobs`` and ``/healthz`` onto the owning :class:`PipelineServer`."""

    server_version = "loom-pipeline-serve/1"

    @property
    def _owner(self) -> PipelineServer:
        return cast("_JobHTTPServer", self.server).owner

    def log_message(self, format: str, *args: Any) -> None:
        # Silent by default: the event log is the record of work, not an access log.
        return None

    def _send_json(self, status: HTTPStatus | int, body: dict[str, Any]) -> None:
        payload = json.dumps(body, default=str).encode()
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: HTTPStatus | int, message: str) -> None:
        self._send_json(status, {"error": message})

    # -- routing ------------------------------------------------------------ #

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self._owner.healthz())
            return
        if path.startswith("/jobs/"):
            job_id = path[len("/jobs/") :]
            record = self._owner.get(job_id)
            if record is None:
                self._error(HTTPStatus.NOT_FOUND, f"unknown job_id {job_id!r}")
                return
            self._send_json(HTTPStatus.OK, record.to_dict())
            return
        self._error(HTTPStatus.NOT_FOUND, f"no such route: GET {path}")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path != "/jobs":
            self._error(HTTPStatus.NOT_FOUND, f"no such route: POST {path}")
            return
        body = self._read_json_body()
        if body is None:
            return  # error already sent

        pipeline = body.get("pipeline")
        if not isinstance(pipeline, str) or not pipeline:
            self._error(HTTPStatus.BAD_REQUEST, "field 'pipeline' (string) is required")
            return
        version = body.get("version")
        if version is not None and not isinstance(version, str):
            self._error(HTTPStatus.BAD_REQUEST, "field 'version' must be a string or null")
            return
        job_input = body.get("input", {})
        if not isinstance(job_input, dict):
            self._error(HTTPStatus.BAD_REQUEST, "field 'input' must be a JSON object")
            return

        try:
            pipeline_registry.get(pipeline, version=version)
        except (KeyError, ValueError) as exc:
            # ``str(KeyError(msg))`` re-quotes the message; take the raw arg so the
            # JSON error field carries a clean sentence, not "'unknown pipeline …'".
            message = str(exc.args[0]) if exc.args else str(exc)
            self._error(HTTPStatus.BAD_REQUEST, message)
            return

        try:
            record = self._owner.submit(
                pipeline=pipeline,
                version=version,
                job_input=job_input,
                stub=bool(body.get("stub", False)),
                use_cache=bool(body.get("use_cache", False)),
            )
        except QueueFull:
            self._error(HTTPStatus.TOO_MANY_REQUESTS, "queue full")
            return
        self._send_json(HTTPStatus.ACCEPTED, {"job_id": record.job_id, "status": "accepted"})

    def _read_json_body(self) -> dict[str, Any] | None:
        """Read + parse the request body as a JSON object, or send a 400 and return None."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "invalid Content-Length header")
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


def build_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8177,
    max_concurrent: int = 2,
    max_queue: int = 16,
    stub: bool = False,
) -> PipelineServer:
    """Register the reference pipelines and construct a :class:`PipelineServer`.

    The CLI entry point; importing :mod:`loom.pipelines` populates the registry so
    ``GET /healthz`` and ``POST /jobs`` see the shipped pipelines.
    """
    import loom.pipelines  # noqa: F401 - registers the reference pipelines

    return PipelineServer(
        host=host,
        port=port,
        max_concurrent=max_concurrent,
        max_queue=max_queue,
        stub=stub,
    )
