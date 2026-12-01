"""Pull-based Prometheus exporter: exposition-format correctness, the fold's
numbers (tokens/cost/events agreeing with `run_aggregates` + the sentinel's
`TokenTally`), the run_id cardinality guard, and the HTTP scrape endpoint.

Runs against the real local `loom` Postgres via the shared `store` fixture
(skips cleanly when unreachable). Every test seeds runs under a unique prefix,
asserts through `run_filter=<prefix>`, and deletes its rows on teardown.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import psycopg
import pytest
import typer
from typer.testing import CliRunner
from ulid import ULID

import loom.metrics as metrics_mod
from loom.events import Event, EventType, worker_source
from loom.metrics import CONTENT_TYPE, MetricsServer, register, render_prometheus
from loom.query import run_aggregates
from loom.stats import TokenTally
from loom.store import EventStore

# --------------------------------------------------------------------------- #
# Fixtures — unique-prefix runs, rows deleted on teardown
# --------------------------------------------------------------------------- #


@dataclass
class Rig:
    """Seeds runs under a unique prefix so `run_filter=prefix` isolates them."""

    store: EventStore
    prefix: str

    def rid(self, name: str) -> str:
        return f"{self.prefix}-{name}"

    def append(self, run_id: str, type_: EventType, payload: dict[str, Any]) -> Event:
        return self.store.append_event(Event.new(run_id, type_, worker_source("w1"), payload))

    def start(self, run_id: str, agent: str = "a", goal: str = "g") -> Event:
        return self.store.append_event(
            Event.new(run_id, EventType.RUN_STARTED, "orchestrator", {"agent": agent, "goal": goal})
        )

    def render(self, *, per_run: bool = False) -> str:
        return render_prometheus(self.store, self.prefix, per_run=per_run)


@pytest.fixture
def rig(store: EventStore) -> Iterator[Rig]:
    r = Rig(store=store, prefix=f"mtest{ULID()}")
    yield r
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM events WHERE run_id LIKE %s", (f"{r.prefix}%",))


# --------------------------------------------------------------------------- #
# Exposition parsing helpers — a strict format-0.0.4 reader
# --------------------------------------------------------------------------- #

_SAMPLE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)"  # metric name
    r"(?:\{(.*)\})?"  # optional label block
    r" (-?(?:\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|NaN|[+-]Inf))$"  # value
)
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\\n]|\\.)*)"')


def _unescape(value: str) -> str:
    return re.sub(r'\\(\\|"|n)', lambda m: {"\\": "\\", '"': '"', "n": "\n"}[m.group(1)], value)


SampleKey = tuple[str, frozenset[tuple[str, str]]]


def parse_exposition(text: str) -> tuple[dict[str, str], dict[str, str], dict[SampleKey, float]]:
    """Parse `(helps, types, samples)`; asserts every line is well-formed and
    HELP/TYPE appear exactly once per family."""
    assert text.endswith("\n")
    assert not text.endswith("\n\n")
    helps: dict[str, str] = {}
    types: dict[str, str] = {}
    samples: dict[SampleKey, float] = {}
    prev_blank = False
    for line in text.splitlines():
        if not line:
            assert not prev_blank, "two consecutive blank lines"
            prev_blank = True
            continue
        prev_blank = False
        if line.startswith("# HELP "):
            name, help_text = line[len("# HELP ") :].split(" ", 1)
            assert name not in helps, f"duplicate HELP for {name}"
            helps[name] = help_text
        elif line.startswith("# TYPE "):
            name, kind = line[len("# TYPE ") :].split(" ", 1)
            assert name not in types, f"duplicate TYPE for {name}"
            assert kind in {"counter", "gauge"}
            types[name] = kind
        else:
            m = _SAMPLE_RE.match(line)
            assert m is not None, f"malformed sample line: {line!r}"
            name, label_blob, value = m.group(1), m.group(2), m.group(3)
            labels: dict[str, str] = {}
            if label_blob:
                # the label pairs must tile the whole block (nothing unparsed)
                reassembled = ",".join(f'{k}="{v}"' for k, v in _LABEL_RE.findall(label_blob))
                assert reassembled == label_blob, f"unparsed label content: {label_blob!r}"
                labels = {k: _unescape(v) for k, v in _LABEL_RE.findall(label_blob)}
            samples[(name, frozenset(labels.items()))] = float(value)
    return helps, types, samples


def sample(samples: dict[SampleKey, float], name: str, **labels: str) -> float:
    return samples[(name, frozenset(labels.items()))]


# --------------------------------------------------------------------------- #
# Format correctness + the cardinality guard
# --------------------------------------------------------------------------- #


def test_exposition_format_parses(rig: Rig) -> None:
    rid = rig.rid("fmt")
    rig.start(rid)
    text = rig.render()

    helps, types, samples = parse_exposition(text)
    expected = {
        "loom_events_total": "counter",
        "loom_runs_total": "gauge",
        "loom_active_runs": "gauge",
        "loom_run_events_total": "counter",
        "loom_run_tokens_total": "counter",
        "loom_run_cost_usd": "gauge",
        "loom_commands_rejected_total": "counter",
        "loom_confirmations_pending": "gauge",
    }
    for name, kind in expected.items():
        assert helps.get(name), f"missing HELP for {name}"
        assert types[name] == kind
    # cardinality guard: no run_id label anywhere in the default output
    assert 'run_id="' not in text
    # duration is per-run-only, so absent entirely from the aggregate output
    assert "loom_run_duration_seconds" not in text
    assert sample(samples, "loom_events_total") == 1.0
    assert sample(samples, "loom_run_events_total", type="RunStarted") == 1.0


def test_per_run_flag_adds_run_id_series(rig: Rig) -> None:
    rid = rig.rid("card")
    rig.start(rid)
    text = rig.render(per_run=True)
    _, types, samples = parse_exposition(text)
    assert types["loom_run_duration_seconds"] == "gauge"
    assert sample(samples, "loom_run_events_total", run_id=rid, type="RunStarted") == 1.0
    assert sample(samples, "loom_run_duration_seconds", run_id=rid) >= 0.0
    assert sample(samples, "loom_run_cost_usd", run_id=rid) == 0.0


# --------------------------------------------------------------------------- #
# The numbers — N LLM turns, agreeing with run_aggregates + the sentinel tally
# --------------------------------------------------------------------------- #


def test_run_token_event_cost_numbers(rig: Rig) -> None:
    rid = rig.rid("nums")
    rig.start(rid)
    n_turns = 3
    for _ in range(n_turns):
        rig.append(
            rid,
            EventType.LLM_REQUESTED,
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "x" * 400}]},
        )
        rig.append(rid, EventType.LLM_RESPONDED, {"model": "gpt-4o", "text": "y" * 400})
    rig.store.append_event(Event.new(rid, EventType.RUN_FINISHED, "orchestrator", {"result": "ok"}))

    _, _, samples = parse_exposition(rig.render(per_run=True))

    # events: RunStarted + 3 x (req+resp) + RunFinished
    assert sample(samples, "loom_events_total") == 2 + 2 * n_turns
    assert sample(samples, "loom_run_events_total", run_id=rid, type="LLMRequested") == n_turns
    assert sample(samples, "loom_run_events_total", run_id=rid, type="LLMResponded") == n_turns

    # tokens: 400 chars ≈ 100 tokens per side per turn — and the value must be
    # exactly what the sentinel's TokenTally folds from the same log
    tally = TokenTally()
    for ev in rig.store.replay(rid):
        tally.add(ev)
    assert tally.total_tokens == 100 * 2 * n_turns
    assert sample(samples, "loom_run_tokens_total", run_id=rid, model="gpt-4o") == float(
        tally.total_tokens
    )

    # cost: exactly the run_aggregates fold (which is tally.cost_usd), and > 0
    agg = run_aggregates(rid, dsn=rig.store.dsn)
    assert agg["cost_usd"] > 0.0
    assert sample(samples, "loom_run_cost_usd", run_id=rid) == pytest.approx(agg["cost_usd"])
    assert agg["cost_usd"] == pytest.approx(tally.cost_usd)

    assert sample(samples, "loom_run_duration_seconds", run_id=rid) == pytest.approx(
        agg["duration_s"]
    )

    # aggregate view of the same run: tokens roll up by model, no run_id labels
    _, _, agg_samples = parse_exposition(rig.render())
    assert sample(agg_samples, "loom_run_tokens_total", model="gpt-4o") == float(tally.total_tokens)
    assert sample(agg_samples, "loom_run_cost_usd") == pytest.approx(agg["cost_usd"])


def test_status_counts_and_active_runs(rig: Rig) -> None:
    running, errored, paused = rig.rid("run"), rig.rid("err"), rig.rid("pause")
    for rid in (running, errored, paused):
        rig.start(rid)
    rig.append(errored, EventType.RUN_ERRORED, {"error": "boom"})
    rig.append(paused, EventType.RUN_PAUSED, {"reason": "look"})

    _, _, samples = parse_exposition(rig.render())
    assert sample(samples, "loom_runs_total", status="running") == 1.0
    assert sample(samples, "loom_runs_total", status="errored") == 1.0
    assert sample(samples, "loom_runs_total", status="paused") == 1.0
    # active = running + paused (the sentinel's definition)
    assert sample(samples, "loom_active_runs") == 2.0


def test_rejected_commands_and_pending_confirmations(rig: Rig) -> None:
    rid = rig.rid("ctl")
    rig.start(rid)
    rig.append(rid, EventType.CONFIRMATION_REQUESTED, {"prompt": "ok to rm?"})
    rig.append(rid, EventType.COMMAND_REJECTED, {"command_kind": "interrupt", "reason": "policy"})
    _, _, samples = parse_exposition(rig.render())
    assert sample(samples, "loom_commands_rejected_total") == 1.0
    assert sample(samples, "loom_confirmations_pending") == 1.0

    # resolving the confirmation drops the gauge, the rejected counter stays
    rig.append(rid, EventType.CONFIRMATION_RESOLVED, {"approved": True})
    _, _, samples = parse_exposition(rig.render())
    assert sample(samples, "loom_confirmations_pending") == 0.0
    assert sample(samples, "loom_commands_rejected_total") == 1.0


def test_label_escaping(rig: Rig) -> None:
    rid = rig.rid("esc")
    rig.start(rid)
    weird_model = 'we"ird\\mo\ndel'
    rig.append(rid, EventType.LLM_RESPONDED, {"model": weird_model, "text": "z" * 40})

    text = rig.render(per_run=True)
    # the raw exposition carries the escaped form…
    assert 'model="we\\"ird\\\\mo\\ndel"' in text
    # …and a strict parse round-trips it back to the original value
    _, _, samples = parse_exposition(text)
    assert sample(samples, "loom_run_tokens_total", run_id=rid, model=weird_model) == 10.0


# --------------------------------------------------------------------------- #
# HTTP endpoint — the wire path Prometheus scrapes
# --------------------------------------------------------------------------- #


def test_http_metrics_endpoint(rig: Rig) -> None:
    rid = rig.rid("http")
    rig.start(rid)
    server = MetricsServer(rig.store, host="127.0.0.1", port=0, per_run=True, run_filter=rig.prefix)
    server.start_background()
    try:
        host, port = server.address
        base = f"http://{host}:{port}"
        with httpx.Client() as client:
            resp = client.get(f"{base}/metrics")
            assert resp.status_code == 200
            assert resp.headers["content-type"] == CONTENT_TYPE
            assert resp.headers["content-type"].startswith("text/plain; version=0.0.4")
            _, types, samples = parse_exposition(resp.text)
            assert types["loom_events_total"] == "counter"
            assert sample(samples, "loom_run_events_total", run_id=rid, type="RunStarted") == 1.0

            health = client.get(f"{base}/healthz")
            assert health.status_code == 200
            assert health.json()["ok"] is True

            assert client.get(f"{base}/nope").status_code == 404
        assert server.scrapes == 1
    finally:
        server.shutdown()


# --------------------------------------------------------------------------- #
# CLI — loom metrics (one-shot)
# --------------------------------------------------------------------------- #


def test_cli_one_shot(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rid = rig.rid("cli")
    rig.start(rid)
    monkeypatch.setattr(metrics_mod, "_open_store", lambda: rig.store)

    app = typer.Typer()
    register(app)

    @app.command()
    def other() -> None:  # pragma: no cover - forces subcommand mode, like the real CLI
        pass

    runner = CliRunner()

    res = runner.invoke(app, ["metrics", "--run", rig.prefix])
    assert res.exit_code == 0, res.output
    _, types, samples = parse_exposition(res.output)
    assert types["loom_runs_total"] == "gauge"
    assert sample(samples, "loom_events_total") == 1.0
    assert 'run_id="' not in res.output  # default stays aggregate-only

    res = runner.invoke(app, ["metrics", "--run", rig.prefix, "--per-run"])
    assert res.exit_code == 0, res.output
    assert f'run_id="{rid}"' in res.output
