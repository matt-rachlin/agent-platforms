"""Mission-bridge production tests — the DEPLOYED bodies (steward, drafter)
plus steerability: a bridged run must be observable AND killable.

Skips entirely when the lab packages are not installed (the ``lab-bridge``
extra), exactly like test_lab_bridge.py. The lab side is doubled the same way:

* the audit db uses the in-memory cursor-double so the REAL ``record_action``
  (hash chain + post-commit sink) runs without the lab's Postgres;
* the ADR-026 kill switch (``control.kill`` / ``is_killed`` / ``clear_kill``)
  is an in-memory flag, so tests can prove exactly when the bridge fired and
  cleared it without an ``agent_control`` table;
* bodies are dependency-injected callables (the ``resolve`` monkeypatch) that
  simulate ``run_agent``'s real contract: poll the kill switch at turn
  boundaries, audit ``run_agent_killed`` on stop, return the body's dict shape.

The Loom side is real: Postgres EventStore (skip when unreachable) + a
fakeredis Bus carrying the actual ``loom:commands:<run_id>`` channel — the
same channel the TUI / ``loom steer`` / the MCP control surface publish on.

Load-bearing claims proven here:

* steward/drafter adapters map input→kwargs and result→BridgeResult per the
  bodies' real signatures (``report(model=...)``, ``draft(slug=...)``);
* ``interrupt`` and a matching ``kill_subtree`` stop a bridged run via the
  lab kill path, the run's terminal fact is ``RunErrored`` (no RunFinished),
  and the bridge releases the global switch it set (ownership);
* a non-matching ``kill_subtree`` and every named-partial verb leave the run
  untouched (the partials land as audited ``CommandRejected`` facts);
* an operator's kill is honored but NEVER cleared by the bridge;
* the CLI lists the bodies and runs one as a watchable+steerable Loom run.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from ulid import ULID

from loom.bus import Bus
from loom.commands import Command, CommandKind, publish_command
from loom.events import EventType
from loom.lab_bridge import (
    _ADAPTERS,
    BridgeResult,
    CallableAgentSpec,
    bridge_policy,
    build_from_lab,
    lab_available,
    run_callable,
)
from loom.store import EventStore

pytestmark = pytest.mark.skipif(
    not lab_available(), reason="lab packages not installed (uv sync --extra lab-bridge)"
)

_WAIT = 15.0  # generous body-side deadline; every test path exits far sooner
_TICK = 0.02


# --------------------------------------------------------------------------- #
# adapter unit tests (pure — no db, no bus)
# --------------------------------------------------------------------------- #


def test_steward_adapter_maps_report_kwargs_and_brief() -> None:
    _, tools, in_ad, res_ad, _ = _ADAPTERS["steward"]
    assert "service_health" in tools
    assert "unauthored_experiments" in tools
    # report() has no required field; optionals pass through, junk does not.
    assert in_ad({}) == {}
    job = {"model": "gemma4-12b", "num_ctx": 8192, "junk": True, "litellm_key": "sk-secret"}
    kwargs = in_ad(job)
    assert kwargs == {"model": "gemma4-12b", "num_ctx": 8192}
    # secrets NEVER map through the job dict (they would land in the event log)
    assert "litellm_key" not in kwargs
    res = res_ad({"brief": "## Services\nall up", "tool_results": [{"ok": True}], "stop": "stop"})
    assert isinstance(res, BridgeResult)
    assert res.final.startswith("## Services")
    assert res.observations == ("{'ok': True}",)
    assert res.raw["stop"] == "stop"


def test_drafter_adapter_requires_slug_and_maps_draft() -> None:
    _, tools, in_ad, res_ad, _ = _ADAPTERS["drafter"]
    assert "analyze_report" in tools
    assert "finding_template" in tools
    with pytest.raises(KeyError):
        in_ad({})  # slug is the one required field (F-049 draft(slug=...))
    kwargs = in_ad({"slug": "exp-046-foo", "timeout": 60, "litellm_key": "sk-secret"})
    assert kwargs == {"slug": "exp-046-foo", "timeout": 60}
    res = res_ad(
        {"slug": "exp-046-foo", "draft": "---\ndoc_id: f-nnn\n---\n# F", "tool_results": []}
    )
    assert res.final.startswith("---")
    assert res.observations == ()


def test_build_from_lab_exposes_deployed_bodies_with_entrypoints() -> None:
    specs = build_from_lab()
    assert specs["steward"].entrypoint == "lab.bodies.steward.steward:report"
    assert specs["drafter"].entrypoint == "lab.bodies.drafter.drafter:draft"
    # tool-carrying: the ADR-039 containerization gate applies to both, intact
    assert len(specs["steward"].tools) == 8
    assert len(specs["drafter"].tools) == 6
    # the real entrypoints resolve to the real body functions
    assert specs["steward"].resolve().__name__ == "report"
    assert specs["drafter"].resolve().__name__ == "draft"


def test_bridge_policy_allows_kill_verbs_and_denies_named_partials() -> None:
    pol = bridge_policy()
    rid = f"test-{ULID()}"
    for kind in (CommandKind.INTERRUPT, CommandKind.KILL_SUBTREE, CommandKind.QUERY):
        assert pol.check(Command.new(rid, kind)).allowed, kind
    for kind in (
        CommandKind.PAUSE,
        CommandKind.RESUME,
        CommandKind.INJECT,
        CommandKind.APPROVE,
        CommandKind.DENY,
        CommandKind.EDIT,
        CommandKind.SET_MODEL,
    ):
        verdict = pol.check(Command.new(rid, kind))
        assert not verdict.allowed, kind
        assert "named partial" in verdict.reason


# --------------------------------------------------------------------------- #
# lab-side doubles: audit cursor (real record_action) + in-memory kill switch
# --------------------------------------------------------------------------- #


class _AuditCursor:
    """Minimal stand-in for the audit db (the lab's test_audit_chain pattern)."""

    def __init__(self) -> None:
        self.inserts: list[tuple[Any, ...]] = []
        self._next: Any = None

    def execute(self, sql: Any, params: tuple[Any, ...] = ()) -> None:
        s = str(sql).strip()
        if s.startswith("SELECT row_hash"):
            self._next = (self.inserts[-1][-1],) if self.inserts else None
        elif s.startswith("INSERT"):
            self.inserts.append(params)
            self._next = None
        else:
            self._next = None

    def fetchone(self) -> Any:
        return self._next

    def __enter__(self) -> _AuditCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        pass


class _AuditConn:
    def __init__(self, cur: _AuditCursor) -> None:
        self._cur = cur

    def cursor(self) -> _AuditCursor:
        return self._cur

    def commit(self) -> None:
        pass

    def __enter__(self) -> _AuditConn:
        return self

    def __exit__(self, *_: Any) -> None:
        pass


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> _AuditCursor:
    from lab.platform import control

    cur = _AuditCursor()
    monkeypatch.setattr(control, "pg_connection", lambda: _AuditConn(cur))
    return cur


@pytest.fixture
def kill_switch(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """In-memory ADR-026 switch; the bridge reaches it via lazy attribute
    access on ``lab.platform.control``, so these monkeypatches are what it hits."""
    from lab.platform import control

    state: dict[str, Any] = {"killed": False, "reason": None, "kills": [], "clears": 0}

    def _kill(reason: str) -> None:
        state["killed"], state["reason"] = True, reason
        state["kills"].append(reason)

    def _is_killed() -> tuple[bool, str | None]:
        return (state["killed"], state["reason"])

    def _clear_kill() -> None:
        state["killed"], state["reason"] = False, None
        state["clears"] += 1

    monkeypatch.setattr(control, "kill", _kill)
    monkeypatch.setattr(control, "is_killed", _is_killed)
    monkeypatch.setattr(control, "clear_kill", _clear_kill)
    return state


def _spec_for(body: Any, name: str = "fake") -> CallableAgentSpec:
    spec = CallableAgentSpec(
        name=name,
        entrypoint="unused:unused",
        verification_posture="none",
        input_adapter=dict,
        result_adapter=lambda raw: BridgeResult(
            final=str(raw.get("final", "")),
            observations=tuple(raw.get("observations", ())),
            raw=raw,
        ),
    )
    object.__setattr__(spec, "_resolved", body)  # frozen dataclass, test-only slot
    return spec


@pytest.fixture
def _resolve_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CallableAgentSpec, "resolve", lambda self: self._resolved, raising=True)


def _killable_body(**_job: Any) -> dict[str, Any]:
    """Simulates run_agent's real contract: consult the ADR-026 switch at each
    turn boundary; on kill, audit ``run_agent_killed`` and stop cleanly."""
    from lab.platform import control

    deadline = time.monotonic() + _WAIT
    while time.monotonic() < deadline:
        killed, reason = control.is_killed()
        if killed:
            control.record_action(
                "fake", "run_agent_killed", args={"reason": reason}, outcome="killed"
            )
            return {"final": "partial brief", "stop": "killed"}
        time.sleep(_TICK)
    return {"final": "never killed", "stop": "max_turns"}


def _run_bridged_in_thread(
    spec: CallableAgentSpec, store: EventStore, bus: Bus, rid: str
) -> tuple[threading.Thread, dict[str, Any]]:
    out: dict[str, Any] = {}

    def _worker() -> None:
        try:
            out["result"], out["rid"] = run_callable(spec, {}, store, run_id=rid, bus=bus)
        except Exception as exc:  # surfaced by the asserting test
            out["error"] = exc

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return t, out


# --------------------------------------------------------------------------- #
# steerability end-to-end: a bridged run is killable from the command channel
# --------------------------------------------------------------------------- #


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_interrupt_kills_bridged_run_and_releases_owned_switch(
    store: EventStore, fake_bus_client: Any, kill_switch: dict[str, Any]
) -> None:
    """The core steer proof: interrupt → ADR-026 kill → body stops → terminal
    RunErrored → the bridge clears the switch it set."""
    bus = Bus(client=fake_bus_client)
    rid = f"test-bridge-{ULID()}"
    t, out = _run_bridged_in_thread(_spec_for(_killable_body, name="steward"), store, bus, rid)

    # Any controller — TUI keybinding, `loom steer`, MCP surface — is just a
    # publisher on loom:commands:<run_id>; the relay drains from stream start.
    publish_command(bus, Command.new(rid, CommandKind.INTERRUPT))
    t.join(timeout=30)
    assert not t.is_alive(), "bridged run must stop after an interrupt"
    assert "error" not in out, out.get("error")

    # the partial result still comes back to the caller
    assert out["result"].final == "partial brief"
    # the relay fired the lab kill path with an owned, run-tagged reason …
    assert kill_switch["kills"] == [f"loom-bridge:{rid}:interrupt"]
    # … and released the box-global switch once the body stopped (ownership)
    assert kill_switch["killed"] is False
    assert kill_switch["clears"] == 1

    types = [e.type for e in store.replay(rid)]
    assert types[0] is EventType.RUN_STARTED
    assert EventType.RUN_ERRORED in types  # audited run_agent_killed projection + bridge terminal
    assert EventType.RUN_FINISHED not in types  # a killed run never reads as finished


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_kill_subtree_matching_root_kills(
    store: EventStore, fake_bus_client: Any, kill_switch: dict[str, Any]
) -> None:
    bus = Bus(client=fake_bus_client)
    rid = f"test-bridge-{ULID()}"
    t, out = _run_bridged_in_thread(_spec_for(_killable_body, name="drafter"), store, bus, rid)

    publish_command(
        bus, Command.new(rid, CommandKind.KILL_SUBTREE, payload={"root_worker": "drafter"})
    )
    t.join(timeout=30)
    assert not t.is_alive()
    assert kill_switch["kills"] == [f"loom-bridge:{rid}:kill_subtree"]
    assert kill_switch["killed"] is False  # released after the stop
    events = store.replay(rid)
    assert any(e.type is EventType.SUBTREE_KILLED for e in events)  # the handler's fact
    assert not any(e.type is EventType.RUN_FINISHED for e in events)
    assert out["result"].raw["stop"] == "killed"


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_kill_subtree_other_root_leaves_run_alone(
    store: EventStore, fake_bus_client: Any, kill_switch: dict[str, Any]
) -> None:
    """Selectivity: a kill_subtree for a different worker root must not relay."""
    bus = Bus(client=fake_bus_client)
    rid = f"test-bridge-{ULID()}"

    def body(**_job: Any) -> dict[str, Any]:
        # wait until the drainer has processed the command (its SubtreeKilled
        # fact is on the log), then finish normally — deterministic, no sleeps
        deadline = time.monotonic() + _WAIT
        while time.monotonic() < deadline:
            if any(e.type is EventType.SUBTREE_KILLED for e in store.replay(rid)):
                return {"final": "done"}
            time.sleep(_TICK)
        return {"final": "command never drained"}

    t, out = _run_bridged_in_thread(_spec_for(body, name="steward"), store, bus, rid)
    publish_command(
        bus, Command.new(rid, CommandKind.KILL_SUBTREE, payload={"root_worker": "some-other"})
    )
    t.join(timeout=30)
    assert not t.is_alive()
    assert out["result"].final == "done"
    assert kill_switch["kills"] == []  # never relayed
    types = [e.type for e in store.replay(rid)]
    assert EventType.RUN_FINISHED in types


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_pause_is_rejected_named_partial(
    store: EventStore, fake_bus_client: Any, kill_switch: dict[str, Any]
) -> None:
    """A pause lands as an audited CommandRejected — never a RunPaused the
    body would not honor, never a silent drop."""
    bus = Bus(client=fake_bus_client)
    rid = f"test-bridge-{ULID()}"

    def body(**_job: Any) -> dict[str, Any]:
        deadline = time.monotonic() + _WAIT
        while time.monotonic() < deadline:
            if any(e.type is EventType.COMMAND_REJECTED for e in store.replay(rid)):
                return {"final": "unpausable, finished fine"}
            time.sleep(_TICK)
        return {"final": "command never drained"}

    t, out = _run_bridged_in_thread(_spec_for(body, name="steward"), store, bus, rid)
    publish_command(bus, Command.new(rid, CommandKind.PAUSE))
    t.join(timeout=30)
    assert not t.is_alive()
    assert out["result"].final == "unpausable, finished fine"
    assert kill_switch["kills"] == []
    events = store.replay(rid)
    rejected = [e for e in events if e.type is EventType.COMMAND_REJECTED]
    assert len(rejected) == 1
    assert rejected[0].payload["command_kind"] == "pause"
    assert "named partial" in rejected[0].payload["reason"]
    assert not any(e.type is EventType.RUN_PAUSED for e in events)
    assert any(e.type is EventType.RUN_FINISHED for e in events)  # run unaffected


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_operator_kill_is_honored_but_never_cleared(
    store: EventStore, fake_bus_client: Any, kill_switch: dict[str, Any]
) -> None:
    """An operator's box-wide kill stops the body (its own gate), and the
    bridge must NOT release a switch it did not set."""
    bus = Bus(client=fake_bus_client)
    rid = f"test-bridge-{ULID()}"
    t, out = _run_bridged_in_thread(_spec_for(_killable_body, name="steward"), store, bus, rid)

    # operator sets the switch out-of-band (not via loom steering)
    kill_switch["killed"], kill_switch["reason"] = True, "operator: emergency stop"
    t.join(timeout=30)
    assert not t.is_alive()
    assert out["result"].raw["stop"] == "killed"
    assert kill_switch["kills"] == []  # the relay never fired
    assert kill_switch["clears"] == 0  # and never cleared the operator's kill
    assert kill_switch["killed"] is True
    assert kill_switch["reason"] == "operator: emergency stop"
    # the audited run_agent_killed still projected into the log (observable)
    assert any(e.type is EventType.RUN_ERRORED for e in store.replay(rid))


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_steerable_run_requires_a_replayable_store(fake_bus_client: Any) -> None:
    class _BareSink:
        def append_event(self, event: Any) -> Any:
            return event

    with pytest.raises(TypeError, match="FactStore"):
        run_callable(
            _spec_for(lambda **_: {"final": "x"}),
            {},
            _BareSink(),
            bus=Bus(client=fake_bus_client),
        )


# --------------------------------------------------------------------------- #
# CLI — `loom bridge list` / `loom bridge run` (register(app) surface)
# --------------------------------------------------------------------------- #


def _bridge_app() -> Any:
    import typer

    from loom.bridge_cli import register

    app = typer.Typer()
    register(app)
    return app


def test_parse_job_pairs_and_json() -> None:
    from loom.bridge_cli import parse_job

    job = parse_job(["slug=exp-046-foo", "num_ctx=8192"], '{"model": "gemma4-12b", "num_ctx": 1}')
    assert job == {"model": "gemma4-12b", "slug": "exp-046-foo", "num_ctx": 8192}  # pairs win
    with pytest.raises(ValueError, match="key=value"):
        parse_job(["notapair"])
    with pytest.raises(ValueError, match="JSON object"):
        parse_job([], "[1]")


def test_cli_list_shows_bridgeable_bodies() -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(_bridge_app(), ["bridge", "list"])
    assert result.exit_code == 0
    for name in ("critic", "coder", "steward", "drafter"):
        assert name in result.output


def test_cli_run_unknown_body_exits_2() -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(_bridge_app(), ["bridge", "run", "no-such-body"])
    assert result.exit_code == 2


def test_cli_run_bad_json_exits_2() -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(_bridge_app(), ["bridge", "run", "steward", "--json", "{nope"])
    assert result.exit_code == 2


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_cli_run_executes_body_as_watchable_run(
    store: EventStore, monkeypatch: pytest.MonkeyPatch, kill_switch: dict[str, Any]
) -> None:
    """`loom bridge run` prints the run_id up front (watchable while running)
    and lands the run's lifecycle on the shared event store."""
    from typer.testing import CliRunner

    from loom import lab_bridge

    def body(**job: Any) -> dict[str, Any]:
        return {"final": f"brief for model={job.get('model')}", "stop": "stop"}

    fake_specs = {"steward": _spec_for(body, name="steward")}
    monkeypatch.setattr(lab_bridge, "build_from_lab", lambda: fake_specs)

    result = CliRunner().invoke(_bridge_app(), ["bridge", "run", "steward", "model=gemma4-12b"])
    assert result.exit_code == 0, result.output
    assert "run_id     = bridge-" in result.output
    assert "watch with : loom watch bridge-" in result.output
    assert "brief for model=gemma4-12b" in result.output
    assert "stop       = stop" in result.output

    rid = next(
        line.split("=", 1)[1].strip()
        for line in result.output.splitlines()
        if line.startswith("run_id")
    )
    types = [e.type for e in store.replay(rid)]
    assert types[0] is EventType.RUN_STARTED
    assert types[-1] is EventType.RUN_FINISHED


@pytest.mark.usefixtures("audit", "_resolve_fake")
def test_cli_run_missing_required_field_exits_2(
    store: EventStore, monkeypatch: pytest.MonkeyPatch, kill_switch: dict[str, Any]
) -> None:
    from typer.testing import CliRunner

    from loom import lab_bridge
    from loom.lab_bridge import _drafter_input

    spec = _spec_for(lambda **_: {"final": ""}, name="drafter")
    object.__setattr__(spec, "input_adapter", _drafter_input)
    monkeypatch.setattr(lab_bridge, "build_from_lab", lambda: {"drafter": spec})

    result = CliRunner().invoke(_bridge_app(), ["bridge", "run", "drafter"])  # no slug
    assert result.exit_code == 2
