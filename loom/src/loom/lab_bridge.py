"""Mission bridge — real ``lab.bodies.*`` agents as Loom callables (ADR-063).

This is the seam that makes the platform serve the mission: the lab's deployable
bodies run as Loom callables — each on its **own** harness (``lab.platform.
agent_runtime.run_agent``, with its ADR-013 authz, ADR-026 kill/budget, and
ADR-039 containerization gates fully intact) — while their audited actions
stream live into the ADR-062 event log.

The emit seam (ADR-063 amendment 2026-07-11 / ``loom-mission-bridge-design``):
``lab.platform.control.record_action`` is the single audit choke-point every
body action already flows through. The lab exposes an optional plain-dict
**action sink** there (``set_action_sink``), fired strictly after the audit row
commits; this module installs a sink that projects each audited action into
ADR-062 events on the Loom side (the DAG rule: lab never imports loom).

What the sink sees — and honestly does NOT see:

* it sees every *action*: ``tool:{name}`` (pre-execution), ``blocked:{name}``,
  ``dry_run:{name}``, ``badargs:{name}``, kill/budget stops, and audit markers
  like ``forced_final_completion`` / ``adr039_uncontainerized_optout``;
* it does NOT see tool *results* (the lab audits the dispatch, not the
  observation) nor raw LLM turns. Observations are reconstructed **post-hoc**
  from the body's returned ``tool_results`` by the result adapter, and raw-turn
  parity is a named partial (ADR-063 amendment) — the live stream carries the
  action plane, the completion events land when the body returns.

Concurrency: the sink is process-global but dispatch is **run-scoped** via a
``ContextVar`` — concurrent bridged runs in different threads each see their own
binding; an audited action outside any bridged run is simply not Loom's to
record (the lab audit still has it).

Governance: a callable's verification posture travels from the lab's own
``posture_map()`` (ADR-014); nothing here bypasses a lab gate — a tool-carrying
body still refuses to run uncontainerized (ADR-039), which is why the bridge's
first live host-side target is a **tool-free** body (``critic``: ``tools=[]``,
legitimately outside the ADR-039 gate's scope per its own docstring).

All ``lab.*`` imports are lazy: loom's core works without the ``lab-bridge``
extra (``uv sync --extra lab-bridge`` installs the lab monorepo packages).

Steering (the control half of the seam — ADR-064 x ADR-026):

A bridged run given a live ``bus`` gets a :class:`~loom.commands.Steering`
bound to the SAME event store, plus a background command drainer
(:class:`_SteeringRelay`) that polls ``loom:commands:<run_id>`` while the body
runs on its own harness. The steer→lab mapping is deliberately narrow and
honest about what the lab harness exposes:

==================  ========================================================
Loom command        lab effect
==================  ========================================================
``interrupt``       ``lab.platform.control.kill(reason)`` — the ADR-026 kill
                    switch ``run_agent`` consults at every turn boundary; the
                    body stops with ``stop_reason="killed"`` and the audited
                    ``run_agent_killed`` action (projected to ``RunErrored``).
``kill_subtree``    same relay, gated on the root matching this run's worker
                    id (the body name) per ``Steering.is_subtree_killed``.
``query``           read-only; no lab effect (allowed through).
==================  ========================================================

Named partials (denied by :func:`bridge_policy` with an audited
``CommandRejected`` fact, never silently dropped): ``pause`` / ``resume`` /
``inject`` / ``approve`` / ``deny`` / ``edit`` / ``set_model`` — ``run_agent``
has no mid-run yield point the bridge could park, feed, or rewire, so mapping
them would be a lie. Two further honesty notes on the kill relay itself:

* **turn-granular** — ``run_agent`` checks the switch once per agent turn, so
  a kill lands at the next turn boundary, not mid-LLM-call;
* **globally scoped while in force** — ADR-026's switch is the box-wide safety
  override, not a per-run token. The relay therefore *owns* its kill: it sets a
  reason tagged with this run_id and, once the body has stopped, clears the
  switch **only if the reason is still verbatim its own** — an operator's kill
  (or any reason it didn't write) is never cleared by the bridge.

Nothing in the steering path weakens a lab gate: the bridge never passes
``allow_uncontainerized``, never touches authz, and its only write into the
lab is the same ``control.kill`` an operator would use.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib import import_module
from typing import TYPE_CHECKING, Any

from ulid import ULID

from loom.commands import CommandKind, FactStore, Steering
from loom.events import Event, EventType, worker_source
from loom.policy import Policy, PolicyRule

if TYPE_CHECKING:
    from collections.abc import Iterator

    from loom.bus import Bus
    from loom.worker import RunSink


def lab_available() -> bool:
    """True when the lab packages are importable (the ``lab-bridge`` extra)."""
    try:
        import lab.platform.control  # noqa: F401
    except ImportError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Action → event projection (loom-mission-bridge-design, corrected to the
# audit stream as it actually is: tool dispatches are recorded pre-execution
# with outcome=None; results are never audited).
# --------------------------------------------------------------------------- #


def project_action(payload: Mapping[str, Any]) -> list[tuple[EventType, dict[str, Any]]]:
    """Project one audited lab action into ADR-062 event(s).

    Total: every audited action maps to at least one event (unknown action
    shapes fall through to a generic ``ActionExecuted``), so the event log
    never silently drops an audited fact.
    """
    action = str(payload.get("action", ""))
    args = dict(payload.get("args") or {})
    prefix, _, name = action.partition(":")
    if prefix == "tool" and name:
        # Pre-execution dispatch record: the model proposed it and authz let it
        # through — emit the propose+execute pair (the observation is not
        # audited; see the module docstring).
        return [
            (EventType.ACTION_PROPOSED, {"action": name, "args": args}),
            (EventType.ACTION_EXECUTED, {"action": name, "args": args}),
        ]
    if prefix == "blocked" and name:
        return [
            (EventType.ACTION_PROPOSED, {"action": name, "args": args}),
            (EventType.TOOL_RESPONDED, {"tool": name, "result": "denied by lab authz gate"}),
        ]
    if prefix == "dry_run" and name:
        return [
            (EventType.ACTION_PROPOSED, {"action": name, "args": args}),
            (EventType.ACTION_EXECUTED, {"action": name, "args": {**args, "dry_run": True}}),
        ]
    if prefix == "badargs" and name:
        return [
            (EventType.OBSERVATION_RECEIVED, {"observation": f"badargs for tool {name}"}),
        ]
    if action in ("run_agent_killed", "run_agent_budget_exceeded"):
        reason = args.get("reason") or action.removeprefix("run_agent_")
        return [(EventType.RUN_ERRORED, {"error": str(reason)})]
    # Generic audited marker (forced_final_completion, adr039 opt-out, …).
    return [(EventType.ACTION_EXECUTED, {"action": action, "args": args})]


# --------------------------------------------------------------------------- #
# Run-scoped sink dispatch
# --------------------------------------------------------------------------- #


@dataclass
class _BridgeRunCtx:
    """Mutable per-run binding the process-global sink dispatches through."""

    run_id: str
    store: RunSink
    source: str
    last_id: str | None = None


_CURRENT: ContextVar[_BridgeRunCtx | None] = ContextVar("loom_lab_bridge_run", default=None)


@dataclass
class _SinkUsers:
    """Install-once refcount for the process-global lab sink (thread-safe)."""

    lock: threading.Lock
    count: int = 0


_SINK_USERS = _SinkUsers(lock=threading.Lock())


def _bridge_sink(payload: Mapping[str, Any]) -> None:
    """The ``record_action`` sink: project audited actions into the bound run.

    Reads the calling thread's run binding; an audited action outside any
    bridged run is not Loom's to record. Never raises (the lab side also
    guards, but the bridge keeps its own promise).
    """
    ctx = _CURRENT.get()
    if ctx is None:
        return
    for etype, ev_payload in project_action(payload):
        ev = Event.new(ctx.run_id, etype, ctx.source, ev_payload, caused_by=ctx.last_id)
        stored = ctx.store.append_event(ev)
        ctx.last_id = stored.id


@contextmanager
def bridge_run(run_id: str, store: RunSink, source: str) -> Iterator[_BridgeRunCtx]:
    """Bind this thread's audited actions to ``run_id`` and install the sink.

    Refcounted: the process-global sink is installed on first entry and
    cleared when the last bridged run exits, so a host process that never
    bridges never pays for (or observes) the seam.
    """
    from lab.platform.control import set_action_sink

    ctx = _BridgeRunCtx(run_id=run_id, store=store, source=source)
    token = _CURRENT.set(ctx)
    with _SINK_USERS.lock:
        _SINK_USERS.count += 1
        if _SINK_USERS.count == 1:
            set_action_sink(_bridge_sink)
    try:
        yield ctx
    finally:
        _CURRENT.reset(token)
        with _SINK_USERS.lock:
            _SINK_USERS.count -= 1
            if _SINK_USERS.count == 0:
                set_action_sink(None)


# --------------------------------------------------------------------------- #
# Callable-agent specs over real bodies (ADR-063 §1/§3)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class BridgeResult:
    """Uniform result a body adapter returns to Loom."""

    final: str
    observations: tuple[str, ...] = ()
    raw: Any = None


@dataclass(frozen=True)
class CallableAgentSpec:
    """A real lab body as a declarative, addressable Loom callable.

    ``entrypoint`` is a ``module:function`` dotted ref (the body's own public
    function — its own harness, unchanged). ``input_adapter`` maps a Loom job
    dict onto the body's keyword arguments; ``result_adapter`` maps the body's
    bespoke return shape onto :class:`BridgeResult`. ``verification_posture``
    comes from the lab's ``posture_map()`` and travels with the spec (ADR-014 /
    ADR-050 — trust is declared, never laundered). ``tools`` documents the
    body's tool surface (empty = closed-book, runnable on the host per the
    ADR-039 gate's own no-tool-surface rule).
    """

    name: str
    entrypoint: str
    verification_posture: str
    input_adapter: Callable[[dict[str, Any]], dict[str, Any]]
    result_adapter: Callable[[Any], BridgeResult]
    tools: tuple[str, ...] = ()
    description: str = ""

    def resolve(self) -> Callable[..., Any]:
        mod_name, _, fn_name = self.entrypoint.partition(":")
        return getattr(import_module(mod_name), fn_name)  # type: ignore[no-any-return]


# --- per-body adapters (the heterogeneous-entrypoint table, v1) ------------- #


def _critic_input(job: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"question": job["question"], "answer": job["answer"]}
    for k in ("citations", "model", "max_turns", "timeout"):
        if k in job:
            out[k] = job[k]
    return out


def _critic_result(raw: Any) -> BridgeResult:
    verdict = getattr(raw, "verdict", "")
    reason = getattr(raw, "reason", "")
    return BridgeResult(final=f"verdict={verdict}: {reason}".strip(), raw=raw)


def _coder_input(job: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"task": job["task"], "repo_root": job["repo_root"]}
    for k in ("model", "max_tool_calls", "timeout", "num_ctx"):
        if k in job:
            out[k] = job[k]
    return out


def _coder_result(raw: Any) -> BridgeResult:
    d = dict(raw)
    observations = tuple(str(r) for r in d.get("tool_results") or ())
    return BridgeResult(final=str(d.get("explanation", "")), observations=observations, raw=d)


# NOTE on secrets: neither deployed-body adapter maps ``litellm_key`` through,
# although both bodies accept it. A Loom job dict is projected into the event
# log (the RunStarted goal preview), so a key passed there would leak into an
# append-only store; the body falls back to ``settings.litellm_key`` instead,
# which never transits the bridge.


def _steward_input(job: dict[str, Any]) -> dict[str, Any]:
    # steward.report() is all-keyword, no required field: report(model=...).
    out: dict[str, Any] = {}
    for k in ("model", "max_tool_calls", "timeout", "num_ctx", "actor"):
        if k in job:
            out[k] = job[k]
    return out


def _steward_result(raw: Any) -> BridgeResult:
    d = dict(raw)
    observations = tuple(str(r) for r in d.get("tool_results") or ())
    return BridgeResult(final=str(d.get("brief", "")), observations=observations, raw=d)


def _drafter_input(job: dict[str, Any]) -> dict[str, Any]:
    # drafter.draft(slug=...) per F-049: slug is the one required field.
    out: dict[str, Any] = {"slug": job["slug"]}
    for k in ("model", "max_tool_calls", "timeout", "num_ctx"):
        if k in job:
            out[k] = job[k]
    return out


def _drafter_result(raw: Any) -> BridgeResult:
    d = dict(raw)
    observations = tuple(str(r) for r in d.get("tool_results") or ())
    return BridgeResult(final=str(d.get("draft", "")), observations=observations, raw=d)


#: name → (entrypoint, tools, input adapter, result adapter, description).
_ADAPTERS: dict[str, tuple[str, tuple[str, ...], Any, Any, str]] = {
    "critic": (
        "lab.bodies.critic.critic:critique",
        (),  # closed-book — tools=[]; host-runnable (ADR-039 no-tool-surface rule)
        _critic_input,
        _critic_result,
        "closed-book critique of an answer against citations (grounded/unverified/rejected)",
    ),
    "coder": (
        "lab.bodies.coder.body:code",
        ("fs_grep", "fs_read", "git_diff", "repo_map_query", "propose_patch"),
        _coder_input,
        _coder_result,
        "read-only repo coder: inspects a repo and proposes a unified-diff patch",
    ),
    # The two DEPLOYED bodies (EXP-024 steward, F-049 drafter). Both carry a
    # tool surface, so run_agent's ADR-039 containerization gate applies in
    # full: the bridge never passes allow_uncontainerized (the bodies don't
    # even expose it), so a host-side bridged run refuses unless the lab
    # container injected LAB_AGENT_CONTAINERIZED=1 — the invariant, intact.
    "steward": (
        "lab.bodies.steward.steward:report",
        (
            "service_health",
            "backup_status",
            "pueue_status",
            "gpu_state",
            "doc_health",
            "recent_mlflow",
            "recent_findings",
            "unauthored_experiments",
        ),
        _steward_input,
        _steward_result,
        "deployed morning-brief steward: read-only query of the lab's health surface (EXP-024)",
    ),
    "drafter": (
        "lab.bodies.drafter.drafter:draft",
        (
            "read_pre_reg",
            "analyze_report",
            "experiment_db",
            "mlflow_experiment",
            "recent_evidence",
            "finding_template",
        ),
        _drafter_input,
        _drafter_result,
        "deployed review-gated finding drafter: drafts an F-NNN markdown for a "
        "completed sweep slug (F-049)",
    ),
}


def build_from_lab() -> dict[str, CallableAgentSpec]:
    """Build the callable registry over the lab's own body registry.

    Only bodies with BOTH a lab verification declaration (``posture_map``) and a
    bridge adapter are exposed — the adapter table grows body-by-body, each an
    explicit reviewed mapping, never a blind wildcard over all 40 bodies.
    """
    from lab.bodies.registry import posture_map

    postures = posture_map()
    specs: dict[str, CallableAgentSpec] = {}
    for name, (entrypoint, tools, in_ad, res_ad, desc) in _ADAPTERS.items():
        posture = postures.get(name)
        if posture is None:
            continue  # undeclared body: the lab's own gate would refuse it too
        specs[name] = CallableAgentSpec(
            name=name,
            entrypoint=entrypoint,
            verification_posture=str(posture),
            input_adapter=in_ad,
            result_adapter=res_ad,
            tools=tools,
            description=desc,
        )
    return specs


# --------------------------------------------------------------------------- #
# Steering — Loom commands relayed onto the lab's ADR-026 kill path
# --------------------------------------------------------------------------- #

#: Loom command kinds a bridged run cannot honor: ``run_agent`` exposes no
#: mid-run pause/inject/edit/model-swap/confirmation yield point. Each is a
#: NAMED PARTIAL — denied by :func:`bridge_policy` with an audited
#: ``CommandRejected`` fact rather than silently half-applied.
UNMAPPABLE_KINDS: tuple[CommandKind, ...] = (
    CommandKind.PAUSE,
    CommandKind.RESUME,
    CommandKind.INJECT,
    CommandKind.APPROVE,
    CommandKind.DENY,
    CommandKind.EDIT,
    CommandKind.SET_MODEL,
)

_UNMAPPABLE_REASON = (
    "not mappable onto the lab harness: lab.platform.agent_runtime.run_agent has no "
    "mid-run yield point for this verb — named partial (ADR-063); "
    "a bridged run supports interrupt / kill_subtree / query"
)


def bridge_policy() -> Policy:
    """The honest default policy for a bridged run.

    Allows the mappable verbs (``interrupt`` / ``kill_subtree`` / ``query``)
    and denies every named partial with an explicit reason, so a ``pause``
    from the TUI lands as a ``CommandRejected`` audit fact instead of a
    ``RunPaused`` the body would never honor.
    """
    return Policy(
        rules=(PolicyRule(effect="deny", kinds=UNMAPPABLE_KINDS, reason=_UNMAPPABLE_REASON),)
    )


def _lab_control() -> Any:
    """The lab control module, resolved lazily (attribute access at call time
    keeps the kill path monkeypatchable in tests and the import lab-optional)."""
    from lab.platform import control

    return control


@dataclass
class _SteeringRelay:
    """Background drainer: Loom commands → the lab's ADR-026 kill switch.

    Runs on its own daemon thread for the duration of one bridged body call
    (the body blocks the calling thread on its own harness, so the command
    channel must be drained elsewhere). Each poll: drain the run's command
    stream through the :class:`~loom.commands.CommandHandler` (facts land on
    the same store, policy-gated by :func:`bridge_policy`), then relay a folded
    ``interrupt`` / matching ``kill_subtree`` onto ``control.kill``.

    Kill ownership: the reason written is ``loom-bridge:<run_id>:<kind>`` and
    :meth:`stop` clears the global switch only when the current reason is still
    verbatim that string. Fail-open like ``run_agent``'s own gate: a Postgres
    outage means the kill cannot be proven set, so neither firing nor clearing
    raises out of the relay.
    """

    steering: Steering
    worker_id: str
    run_id: str
    poll_interval: float = 0.05
    fired_reason: str | None = None
    _stop_flag: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._loop, name=f"loom-bridge-steer-{self.run_id}", daemon=True
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop_flag.is_set():
            self._poll_once()
            self._stop_flag.wait(self.poll_interval)

    def _poll_once(self) -> None:
        # The bridge's promise: steering never takes down the run's own thread.
        with contextlib.suppress(Exception):
            self.steering.drain()
        if self.fired_reason is not None:
            return
        kind: str | None = None
        if self.steering.interrupted:
            kind = "interrupt"
        elif self.steering.is_subtree_killed(self.worker_id):
            kind = "kill_subtree"
        if kind is None:
            return
        reason = f"loom-bridge:{self.run_id}:{kind}"
        with contextlib.suppress(Exception):  # fail-open, like run_agent's gate
            _lab_control().kill(reason)
            self.fired_reason = reason

    def stop(self) -> None:
        """Stop draining; release the global kill switch iff this relay set it."""
        self._stop_flag.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self.fired_reason is None:
            return
        with contextlib.suppress(Exception):
            control = _lab_control()
            killed, reason = control.is_killed()
            if killed and reason == self.fired_reason:
                control.clear_kill()


# --------------------------------------------------------------------------- #
# The uniform run() (ADR-063 §2, as amended)
# --------------------------------------------------------------------------- #


def run_callable(
    spec: CallableAgentSpec,
    job: dict[str, Any],
    store: RunSink,
    *,
    run_id: str | None = None,
    bus: Bus | None = None,
    policy: Policy | None = None,
    steer_poll_interval: float = 0.05,
) -> tuple[BridgeResult, str]:
    """Run a real body as a Loom run: lifecycle + live action stream + result.

    Emits ``RunStarted`` → (live audited actions via the sink) → post-hoc
    ``ObservationReceived`` per body tool result → ``MessageEmitted`` +
    ``RunFinished`` (or ``RunErrored`` on a body exception, re-raised). The
    body drives its OWN harness; every lab gate stays in force.

    Steering: pass a ``bus`` to make the run controllable like any worker — a
    :class:`~loom.commands.Steering` is bound to the same store and a
    :class:`_SteeringRelay` drains ``loom:commands:<run_id>`` while the body
    runs, mapping ``interrupt`` / ``kill_subtree`` (root = the body name) onto
    the lab's ADR-026 kill switch (turn-granular; see the module docstring for
    the named partials). ``policy`` defaults to :func:`bridge_policy`. A
    steering-stopped run ends in a terminal ``RunErrored`` — no
    ``RunFinished`` is emitted for a killed run — and the partial
    :class:`BridgeResult` is still returned to the caller. Requires a store
    with ``replay()`` (:class:`~loom.commands.FactStore`); raises
    :class:`TypeError` when ``bus`` is given without one.
    """
    rid = run_id or f"bridge-{ULID()}"
    source = worker_source(spec.name)

    def emit(etype: EventType, payload: dict[str, Any], caused_by: str | None) -> Event:
        return store.append_event(Event.new(rid, etype, source, payload, caused_by=caused_by))

    relay: _SteeringRelay | None = None
    if bus is not None:
        if not isinstance(store, FactStore):
            raise TypeError(
                "a steerable bridged run needs a store with replay() "
                "(loom.commands.FactStore); got a bare RunSink"
            )
        steering = Steering.for_run(
            bus,
            store,
            rid,
            poll_interval=steer_poll_interval,
            policy=policy if policy is not None else bridge_policy(),
        )
        relay = _SteeringRelay(
            steering=steering,
            worker_id=spec.name,
            run_id=rid,
            poll_interval=steer_poll_interval,
        )

    # NOTE: RunStarted's typed payload is closed (extra="forbid"), so the
    # steerable marker rides in the goal text rather than a payload field.
    steer_note = " [steerable]" if relay is not None else ""
    started = emit(
        EventType.RUN_STARTED,
        {"agent": spec.name, "goal": f"bridge:{spec.name}{steer_note} {str(job)[:160]}"},
        None,
    )
    if relay is not None:
        relay.start()
    try:
        with bridge_run(rid, store, source) as ctx:
            ctx.last_id = started.id
            try:
                raw = spec.resolve()(**spec.input_adapter(job))
            except Exception as exc:
                emit(EventType.RUN_ERRORED, {"error": f"{type(exc).__name__}: {exc}"}, ctx.last_id)
                raise
            result = spec.result_adapter(raw)
            last = ctx.last_id
    finally:
        if relay is not None:
            relay.stop()
    for obs in result.observations:
        last = emit(EventType.OBSERVATION_RECEIVED, {"observation": str(obs)[:2000]}, last).id
    if relay is not None and relay.fired_reason is not None:
        # Steering stopped this run: the terminal fact is RunErrored (the
        # interrupt handler and/or the audited run_agent_killed projection
        # already recorded the stop; this closes the bridge's own lifecycle).
        emit(
            EventType.RUN_ERRORED,
            {"error": f"stopped by loom steering ({relay.fired_reason})"},
            last,
        )
        return result, rid
    msg = emit(EventType.MESSAGE_EMITTED, {"role": "assistant", "text": result.final}, last)
    emit(EventType.RUN_FINISHED, {"result": result.final}, msg.id)
    return result, rid
