"""Pull-based Prometheus metrics exporter over the event log (text format 0.0.4).

The exporter never instruments the hot path: a scrape *reads* the append-only
log via :class:`~loom.store.EventStore` and folds it into metrics on demand —
one more deterministic projection, exactly like every other Loom read surface.
Nothing in :mod:`loom.worker` or :mod:`loom.store` knows this module exists.

Accounting reuses the read foundation rather than re-deriving it:

- Per-run counts / cost / duration come from :func:`loom.query.run_aggregates`
  (the same fold ``loom runs`` renders).
- Token figures fold :class:`loom.stats.TokenTally` — the identical accumulator
  the sentinel budgets on (:mod:`loom.sentinel` imports the same class), so a
  Grafana panel and a sentinel budget trip can never disagree about a run's
  spend. Each LLM event is fed to a tally keyed by its ``model``; since
  ``TokenTally.add`` looks only at the event, the per-model partition sums to
  exactly the whole-run tally.

**Cardinality guard**: ``run_id`` is an unbounded label. By default every
family is aggregate-only (no ``run_id`` label); ``per_run=True`` (CLI
``--per-run``) switches the per-run families to ``run_id``-labelled series and
additionally emits ``loom_run_duration_seconds`` (which only makes sense per
run). ``run_filter`` narrows the scrape to runs whose id contains a substring.

CLI (mounted by ``cli.py`` calling :func:`register`, the fork.py seam):

- ``loom metrics [--per-run] [--run <substr>]`` — print one scrape to stdout.
- ``loom metrics --serve [--host 127.0.0.1] [--port 9179]`` — serve
  ``GET /metrics`` (+ ``GET /healthz``) over stdlib HTTP for Prometheus,
  in the same ThreadingHTTPServer style as :mod:`loom.serve`.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import typer

from loom.events import Event, EventType
from loom.query import run_aggregates
from loom.stats import TokenTally
from loom.store import EventStore, RunStatus

#: Prometheus text exposition format 0.0.4 content type (the scrape contract).
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9179

#: How many most-recently-active runs a scrape folds (list_runs window).
DEFAULT_RUN_LIMIT = 1000

#: Statuses counted as "active" — mirrors the sentinel's _ACTIVE_STATUSES.
_ACTIVE_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.PAUSED})

#: The event types :class:`TokenTally` accounts (fed per-model).
_LLM_TYPES = frozenset({EventType.LLM_REQUESTED, EventType.LLM_RESPONDED})


# --------------------------------------------------------------------------- #
# Exposition rendering — format 0.0.4, escaped exactly
# --------------------------------------------------------------------------- #


def _escape_label_value(value: str) -> str:
    r"""Escape a label value per format 0.0.4: ``\`` → ``\\``, ``"`` → ``\"``, LF → ``\n``."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_help(text: str) -> str:
    r"""Escape HELP text per format 0.0.4: ``\`` → ``\\``, LF → ``\n``."""
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _format_value(value: float) -> str:
    """Render a sample value: integral values as integers, the rest as floats."""
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


def _render_sample(name: str, labels: dict[str, str], value: float) -> str:
    """One ``name{labels} value`` sample line (labels sorted for determinism)."""
    if not labels:
        return f"{name} {_format_value(value)}"
    inner = ",".join(f'{k}="{_escape_label_value(v)}"' for k, v in sorted(labels.items()))
    return f"{name}{{{inner}}} {_format_value(value)}"


@dataclass
class _Family:
    """One metric family: HELP + TYPE emitted exactly once, then its samples."""

    name: str
    kind: str  # "counter" | "gauge"
    help_text: str
    samples: list[tuple[dict[str, str], float]] = field(default_factory=list)

    def add(self, labels: dict[str, str], value: float) -> None:
        self.samples.append((labels, value))

    def render(self) -> str:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} {self.kind}",
        ]
        for labels, value in sorted(self.samples, key=lambda s: sorted(s[0].items())):
            lines.append(_render_sample(self.name, labels, value))
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# The fold — log → families
# --------------------------------------------------------------------------- #


def _fold_model_tokens(events: list[Event]) -> dict[str, TokenTally]:
    """Fold a run's LLM events into one :class:`TokenTally` per model.

    Same accounting as the sentinel's whole-run tally — ``TokenTally.add`` is
    per-event, so partitioning by the event's ``model`` sums to the run total.
    """
    tallies: dict[str, TokenTally] = {}
    for ev in events:
        if ev.type in _LLM_TYPES:
            model = str(ev.payload.get("model", ""))
            tally = tallies.get(model)
            if tally is None:
                tally = tallies[model] = TokenTally()
            tally.add(ev)
    return tallies


def collect_metrics(
    store: EventStore,
    *,
    run_filter: str | None = None,
    per_run: bool = False,
    limit: int = DEFAULT_RUN_LIMIT,
) -> list[_Family]:
    """Fold the ``limit`` most-recent runs into metric families (pure read).

    ``run_filter`` keeps only runs whose id contains the substring. ``per_run``
    switches the per-run families to ``run_id``-labelled series (cardinality is
    the caller's explicit choice) and adds ``loom_run_duration_seconds``.
    """
    summaries = [
        s for s in store.list_runs(limit=limit) if run_filter is None or run_filter in s.run_id
    ]

    events_total = 0
    rejected_total = 0
    confirmations_pending = 0
    active_runs = 0
    cost_total = 0.0
    status_counts: dict[str, int] = {}
    type_counts: dict[str, int] = {}  # aggregate: event type → count
    model_tokens: dict[str, int] = {}  # aggregate: model → total tokens
    run_types: list[tuple[str, str, int]] = []  # per-run: (run_id, type, count)
    run_tokens: list[tuple[str, str, int]] = []  # per-run: (run_id, model, tokens)
    run_cost: list[tuple[str, float]] = []
    run_duration: list[tuple[str, float]] = []

    for summary in summaries:
        rid = summary.run_id
        agg = run_aggregates(rid, dsn=store.dsn)
        counts = cast(dict[str, int], agg["counts"])
        events_total += int(agg["event_count"])
        cost_total += float(agg["cost_usd"])
        rejected_total += counts.get(EventType.COMMAND_REJECTED.value, 0)
        status_counts[summary.status.value] = status_counts.get(summary.status.value, 0) + 1
        if summary.status in _ACTIVE_STATUSES:
            active_runs += 1
        if summary.awaiting_confirmation:
            confirmations_pending += 1
        for type_name, n in counts.items():
            type_counts[type_name] = type_counts.get(type_name, 0) + n

        tallies = _fold_model_tokens(store.replay(rid))
        for model, tally in tallies.items():
            model_tokens[model] = model_tokens.get(model, 0) + tally.total_tokens

        if per_run:
            run_types.extend((rid, t, n) for t, n in counts.items())
            run_tokens.extend((rid, m, tally.total_tokens) for m, tally in tallies.items())
            run_cost.append((rid, float(agg["cost_usd"])))
            run_duration.append((rid, float(agg["duration_s"])))

    fam_events = _Family("loom_events_total", "counter", "Total events in the selected runs' logs.")
    fam_events.add({}, events_total)

    fam_runs = _Family(
        "loom_runs_total", "gauge", "Runs by current status (projected from each run's log)."
    )
    for status, n in status_counts.items():
        fam_runs.add({"status": status}, n)

    fam_active = _Family("loom_active_runs", "gauge", "Runs currently active (running or paused).")
    fam_active.add({}, active_runs)

    fam_run_events = _Family(
        "loom_run_events_total",
        "counter",
        "Events by type (run_id-labelled only with --per-run; run ids are high-cardinality).",
    )
    if per_run:
        for rid, type_name, n in run_types:
            fam_run_events.add({"run_id": rid, "type": type_name}, n)
    else:
        for type_name, n in type_counts.items():
            fam_run_events.add({"type": type_name}, n)

    fam_tokens = _Family(
        "loom_run_tokens_total",
        "counter",
        "Estimated LLM tokens by model — the same TokenTally fold the sentinel budgets on.",
    )
    if per_run:
        for rid, model, tokens in run_tokens:
            fam_tokens.add({"run_id": rid, "model": model}, tokens)
    else:
        for model, tokens in model_tokens.items():
            fam_tokens.add({"model": model}, tokens)

    fam_cost = _Family(
        "loom_run_cost_usd",
        "gauge",
        "Estimated LLM spend in USD (chars/4 heuristic + price table; never a billing number).",
    )
    if per_run:
        for rid, cost in run_cost:
            fam_cost.add({"run_id": rid}, cost)
    else:
        fam_cost.add({}, cost_total)

    families = [fam_events, fam_runs, fam_active, fam_run_events, fam_tokens, fam_cost]

    if per_run:
        fam_duration = _Family(
            "loom_run_duration_seconds",
            "gauge",
            "Run wall-clock duration: last event timestamp minus first.",
        )
        for rid, duration in run_duration:
            fam_duration.add({"run_id": rid}, duration)
        families.append(fam_duration)

    fam_rejected = _Family(
        "loom_commands_rejected_total",
        "counter",
        "CommandRejected audit facts — policy denied a steering command.",
    )
    fam_rejected.add({}, rejected_total)
    families.append(fam_rejected)

    fam_pending = _Family(
        "loom_confirmations_pending",
        "gauge",
        "Runs blocked on an unresolved ConfirmationRequested (a human is needed).",
    )
    fam_pending.add({}, confirmations_pending)
    families.append(fam_pending)

    return families


def render_prometheus(
    store: EventStore,
    run_filter: str | None = None,
    *,
    per_run: bool = False,
    limit: int = DEFAULT_RUN_LIMIT,
) -> str:
    """One scrape: fold the log and render format-0.0.4 exposition text.

    Families are separated by exactly one blank line; the text ends with a
    single trailing newline. HELP/TYPE appear exactly once per family.
    """
    families = collect_metrics(store, run_filter=run_filter, per_run=per_run, limit=limit)
    return "\n\n".join(f.render() for f in families) + "\n"


# --------------------------------------------------------------------------- #
# HTTP server — GET /metrics + /healthz (loom.serve's ThreadingHTTPServer style)
# --------------------------------------------------------------------------- #


class MetricsServer:
    """A tiny pull endpoint: every ``GET /metrics`` is a fresh fold of the log.

    Stateless between scrapes (no registry, no counters to keep in sync — the
    log is the state); ``store`` is injectable so tests scrape the shared
    fixture db over the same wire path Prometheus uses.
    """

    def __init__(
        self,
        store: EventStore,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        per_run: bool = False,
        run_filter: str | None = None,
        limit: int = DEFAULT_RUN_LIMIT,
    ) -> None:
        self.store = store
        self.per_run = per_run
        self.run_filter = run_filter
        self.limit = limit
        self.scrapes = 0  # served /metrics responses (the serve loop's bar)
        self._httpd = _MetricsHTTPServer((host, port), _MetricsHandler, self)
        self._serve_thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        """The bound ``(host, port)`` — concrete even when port 0 was requested."""
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    def render(self) -> str:
        """The exposition text for one scrape (fresh fold of the log)."""
        return render_prometheus(
            self.store, self.run_filter, per_run=self.per_run, limit=self.limit
        )

    def serve_forever(self) -> None:
        """Block serving requests until :meth:`shutdown` is called."""
        self._httpd.serve_forever()

    def start_background(self) -> None:
        """Serve on a daemon thread; returns once the socket is accepting."""
        if self._serve_thread is not None:
            raise RuntimeError("server already started")
        self._serve_thread = threading.Thread(
            target=self._httpd.serve_forever, name="loom-metrics", daemon=True
        )
        self._serve_thread.start()

    def shutdown(self) -> None:
        """Stop accepting and drain the socket."""
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._serve_thread is not None:
            self._serve_thread.join(timeout=5)
            self._serve_thread = None


class _MetricsHTTPServer(ThreadingHTTPServer):
    """A :class:`ThreadingHTTPServer` carrying a back-reference to its owner."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: MetricsServer,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.owner = owner


class _MetricsHandler(BaseHTTPRequestHandler):
    """Routes ``/metrics`` and ``/healthz`` onto the owning :class:`MetricsServer`."""

    server_version = "loom-metrics/1"

    @property
    def _owner(self) -> MetricsServer:
        return cast("_MetricsHTTPServer", self.server).owner

    def log_message(self, format: str, *args: Any) -> None:
        # Silent by default — a scrape every 15s is not news (loom.serve pattern).
        return None

    def _send(self, status: HTTPStatus | int, body: bytes, content_type: str) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: HTTPStatus | int, body: dict[str, Any]) -> None:
        self._send(status, json.dumps(body, default=str).encode(), "application/json")

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/metrics":
            try:
                text = self._owner.render()
            except Exception as exc:  # a broken db must scrape as a 500, not a hang
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            self._owner.scrapes += 1
            self._send(HTTPStatus.OK, text.encode("utf-8"), CONTENT_TYPE)
            return
        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "per_run": self._owner.per_run, "run_filter": self._owner.run_filter},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no such route: GET {path}"})


# --------------------------------------------------------------------------- #
# CLI — `loom metrics` (wired via register(app), the fork.py seam)
# --------------------------------------------------------------------------- #


def _open_store() -> EventStore:
    """Build the production store (seam — tests monkeypatch this)."""
    store = EventStore()
    store.ensure_schema()
    return store


def register(app: typer.Typer) -> None:
    """Mount ``loom metrics`` on ``app`` (call from cli.py)."""

    @app.command()
    def metrics(
        per_run: bool = typer.Option(
            False,
            "--per-run/--no-per-run",
            help="Emit run_id-labelled series (high cardinality; off by default).",
        ),
        run: str = typer.Option("", "--run", help="Only runs whose id contains this substring."),
        serve: bool = typer.Option(
            False, "--serve", help="Serve GET /metrics over HTTP instead of printing once."
        ),
        host: str = typer.Option(DEFAULT_HOST, "--host", help="Bind address for --serve."),
        port: int = typer.Option(DEFAULT_PORT, "--port", help="Bind port for --serve."),
        limit: int = typer.Option(
            DEFAULT_RUN_LIMIT, "--limit", help="Max recent runs folded per scrape."
        ),
    ) -> None:
        """Prometheus metrics folded from the event log (pull-based, format 0.0.4)."""
        store = _open_store()
        run_filter = run or None
        if not serve:
            typer.echo(render_prometheus(store, run_filter, per_run=per_run, limit=limit), nl=False)
            return

        from loom.job import Job

        server = MetricsServer(
            store, host=host, port=port, per_run=per_run, run_filter=run_filter, limit=limit
        )
        bound_host, bound_port = server.address
        typer.echo(
            f"loom metrics  http://{bound_host}:{bound_port}/metrics  "
            f"per_run={per_run}  filter={run_filter or '-'}  limit={limit}"
        )
        server.start_background()
        with Job("loom metrics serve") as job:
            bar = job.bar("scrapes", total=1_000_000)
            try:
                while True:
                    time.sleep(1.0)
                    bar.update(server.scrapes, message=f"{server.scrapes} scrapes served")
            except KeyboardInterrupt:
                typer.echo("\nstopped")
            finally:
                server.shutdown()
