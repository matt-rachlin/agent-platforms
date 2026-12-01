"""Loom control surface as an MCP server — the Slice-3 external-controller seam.

This is the ADR-064 §3 decision made concrete: **the control surface is exposed
as an MCP server so Claude Code sockets in with a transport it speaks natively.**
The human TUI and an external Claude Code instance become *indistinguishable
clients of one protocol* — both subscribe to the same event fan-out and both
steer through the same single-consumer command channel. Neither is privileged in
transport; only in policy (ADR-064 §2).

The seam realized is four-way::

    worker  ──emits fact events──▶  loom:events:<run_id>  ──┬──▶ human TUI (subscribe)
                                                            └──▶ Claude Code   (run_events / run_state)

    human TUI ──┐                                           ┌──▶ CommandHandler ──▶ fact events
                ├──publish Command──▶ loom:commands:<run_id>─┤   (the ONLY writer)
    Claude Code ┘  (steer, source=controller)               └──▶ worker drains at yield points

An external controller is **just another command publisher** (:func:`publish_command`
from Slice 2). Its ``steer(run_id, kind, ...)`` builds a
``Command(source="controller", ...)`` and drops it on ``loom:commands:<run_id>`` —
the exact channel the human TUI uses. From there the flow is identical regardless
of source: the worker drains it, the :class:`~loom.commands.CommandHandler`
validates it, and only then appends the resulting fact event(s).

The load-bearing ADR-064 §6 guarantee — *privileged in policy, not transport* —
is realized precisely because ``steer`` has no special write path:

- ``steer(run_id, "inject", msg)`` publishes a command that the handler turns into
  a ``MessageEmitted`` — untrusted context, nothing more. It **cannot** resolve a
  pending confirmation (an inject never flips ``awaiting_confirmation``).
- Only an explicit ``steer(run_id, "approve")`` resolves a pending confirmation,
  and even then the worker's ``dispatch_tool`` authz check still runs *after* the
  approval. The confirmation gate and the authz gate are downstream of injection
  and run identically whether ``source`` is ``human`` or ``controller``.

Tools
-----

OBSERVE (read-only, ADR-058 fail-closed posture — these never write the log):

- ``list_runs(limit)``          — recent runs + coarse status.
- ``run_state(run_id)``         — the projection (status, turns, last
  action/observation, ``awaiting_confirmation``).
- ``run_events(run_id, since_seq)`` — events after ``since_seq`` (replay/backfill
  for an attaching controller catching up on a live run).
- ``pending_confirmation(run_id)``  — the prompt blocking the run, if any.

- ``check_policy(kind, source?, control_token?)`` — dry-run policy verdict for a
  would-be steer (read-only; nothing published).

CONTROL (the single write path — a command publish, gate-not-bypass):

- ``steer(run_id, kind, message?, name?, args?, model?, root_worker?,
  control_token?)`` — publish a ``controller`` command; ``kind ∈ {pause, resume,
  inject, interrupt, approve, deny, edit, set_model, kill_subtree}``.

Auth (ADR-064 §6 — minimal for this slice)
------------------------------------------

The server binds **loopback only**: stdio (a local Claude Code subprocess) or
``127.0.0.1`` for the HTTP transport (:data:`FastMCP` already defaults ``host`` to
``127.0.0.1``). The observe-token vs control-token split is now policy-as-code
(:mod:`loom.policy`, Slice 6): a :class:`~loom.policy.Policy` can require an
observe token for the read tools and a control token for ``steer``; the handler
re-checks the same policy downstream of injection and appends a
``CommandRejected`` audit fact on denial.

Remote hardening (the wave-5B command layer — implemented here) vs transport
(deferred): a remote controller passes ``steer`` a full **signed**
:class:`~loom.commands.Command` envelope via ``signed_command``. That path is
verified with :func:`~loom.commands.verify_incoming` (Ed25519 against the
:class:`~loom.signing.TrustStore`), checked for freshness/uniqueness by a
:class:`~loom.remote.ReplayGuard`, and journaled to the
:mod:`loom.command_journal` *before* publish — any failure means nothing is
published. The unsigned loopback path (stdio / 127.0.0.1) is unchanged.
Wrapping FastMCP's own HTTP transport in mTLS is **deferred**: FastMCP/uvicorn
doesn't expose the server socket for :func:`loom.remote.server_ssl_context`
wrapping without forking its runner, and this file's design is explicitly
"privileged in policy, not transport" — the load-bearing security for a remote
controller is the command layer above (signature + replay + journal + the
handler-side policy gate), which holds regardless of transport. A remote MCP
deployment should ride the mTLS-terminated ``loom web --remote`` plane or a
tailnet-scoped tunnel; the server itself still binds loopback only.

The steer path's safety does **not** rest on transport trust. It rests on the
command going through the same authz + confirmation gates as a human command
(above). A controller that can reach this server can *inject* prompts; it does not
thereby inherit tool/spend authority — the single most load-bearing rule in
ADR-064.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from pydantic import ValidationError

from loom.commands import Command, CommandKind, publish_command, verify_incoming
from loom.events import Event
from loom.policy import Policy, default_policy
from loom.remote import ReplayGuard
from loom.signing import TrustStore
from loom.store import RunSummary, project

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from loom.bus import Bus
    from loom.commands import CommandSource

#: The steering verbs a controller may issue via ``steer``. ``query`` is excluded
#: — read intent is served by the dedicated observe tools, not a write command.
CONTROLLER_KINDS: frozenset[CommandKind] = frozenset(
    {
        CommandKind.PAUSE,
        CommandKind.RESUME,
        CommandKind.INJECT,
        CommandKind.INTERRUPT,
        CommandKind.APPROVE,
        CommandKind.DENY,
        CommandKind.EDIT,
        CommandKind.SET_MODEL,
        CommandKind.KILL_SUBTREE,
    }
)


@runtime_checkable
class RunReader(Protocol):
    """The read side the control surface needs: replay + a recent-runs index.

    :class:`loom.store.EventStore` satisfies it against Postgres; the worker's
    :class:`loom.worker.ListSink` satisfies it in-memory, so the surface runs the
    identical code path offline in tests that it runs live.
    """

    def replay(self, run_id: str) -> list[Event]: ...

    def list_runs(self, limit: int = 20) -> list[RunSummary]: ...


# --------------------------------------------------------------------------- #
# The control surface — plain functions, MCP-independent (headless-testable)
# --------------------------------------------------------------------------- #


@dataclass
class ControlSurface:
    """The observe + control functions behind the MCP tools.

    Kept free of any MCP dependency so every tool is exercised headless in tests
    by calling the method directly. :func:`build_server` wraps these as FastMCP
    tools; nothing in the tool wrappers has logic the methods don't.

    ``store`` is the read side (any :class:`RunReader`). ``bus`` is where
    ``steer`` publishes commands — the *same* ``loom:commands`` channel the human
    TUI publishes on.

    Slice-6 policy plumbing:

    - ``policy`` is the declarative :class:`~loom.policy.Policy` this surface
      enforces locally on OBSERVE reads (``assert_observe``) and consults for the
      *advisory* verdict returned in ``steer`` receipts. The **authoritative**
      command gate remains the worker-side :class:`~loom.commands.CommandHandler`
      — downstream of injection, so a publisher that bypasses this surface still
      hits the same policy at the handler.
    - ``observe_token`` / ``control_token`` are the credentials *this attached
      controller presented* (e.g. via env at ``loom serve-control`` time). The
      control token rides in each steer command's payload so the handler-side
      token gate can verify it; the handler only copies whitelisted payload
      fields into facts, so tokens never reach the event log.

    Wave-5B remote-command hardening (transport-agnostic — see the module
    docstring):

    - ``trust_store`` is the Ed25519 authorization list a ``signed_command``
      steer is verified against (``None`` → :meth:`TrustStore.default`).
    - ``replay_guard`` rejects stale/duplicate signed commands; one guard per
      surface so its id cache spans the surface's lifetime.
    - ``journal_dsn`` is where signed steers are recorded BEFORE publish
      (``None`` → the default loom Postgres). Journal down → the signed steer
      is refused, never published unaudited.
    """

    store: RunReader
    bus: Bus
    policy: Policy = field(default_factory=default_policy)
    observe_token: str | None = None
    control_token: str | None = None
    trust_store: TrustStore | None = None
    replay_guard: ReplayGuard = field(default_factory=ReplayGuard)
    journal_dsn: str | None = None

    # --- OBSERVE (read-only) ------------------------------------------------ #

    def _assert_observe(self) -> None:
        """Gate reads on the observe token (the control token implies it)."""
        self.policy.assert_observe(self.observe_token or self.control_token)

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """Recent runs with coarse status (newest first)."""
        self._assert_observe()
        return [s.summarize() for s in self.store.list_runs(limit)]

    def run_state(self, run_id: str) -> dict[str, Any]:
        """The current projection of ``run_id`` (status, turns, last action, …)."""
        self._assert_observe()
        state = project(self.store.replay(run_id))
        return {
            "run_id": state.run_id,
            "status": state.status.value,
            "agent": state.agent,
            "goal": state.goal,
            "event_count": state.event_count,
            "last_seq": state.last_seq,
            "last_action": state.last_action,
            "last_observation": state.last_observation,
            "result": state.result,
            "error": state.error,
            "awaiting_confirmation": state.awaiting_confirmation,
            "confirmation_prompt": state.confirmation_prompt,
            "messages": state.messages,
        }

    def run_events(self, run_id: str, since_seq: int = -1) -> list[dict[str, Any]]:
        """Events of ``run_id`` with ``seq > since_seq`` (replay/backfill).

        An attaching controller catches up by calling this with ``since_seq=-1``
        (the whole log), then polls with the last ``seq`` it saw. Read-only — the
        durable Postgres log, not the live bus, so nothing is ever missed.
        """
        self._assert_observe()
        return [_event_dict(ev) for ev in self.store.replay(run_id) if ev.seq > since_seq]

    def pending_confirmation(self, run_id: str) -> dict[str, Any] | None:
        """The confirmation prompt blocking ``run_id``, or ``None`` if not blocked.

        A controller reads this to decide whether an ``approve``/``deny`` steer has
        anything to resolve — the same projection the handler's policy consults.
        """
        self._assert_observe()
        state = project(self.store.replay(run_id))
        if not state.awaiting_confirmation:
            return None
        return {"run_id": run_id, "prompt": state.confirmation_prompt}

    # --- CONTROL (the single write path) ------------------------------------ #

    def steer(
        self,
        run_id: str,
        kind: str,
        message: str | None = None,
        *,
        name: str | None = None,
        args: dict[str, Any] | None = None,
        model: str | None = None,
        root_worker: str | None = None,
        control_token: str | None = None,
        signed_command: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Publish a ``controller`` command onto ``run_id``'s command channel.

        This is the ONLY write path the surface exposes, and it has no privileged
        shortcut: it builds a ``Command(source="controller", kind, payload)`` and
        hands it to :func:`publish_command` — the identical
        ``loom:commands`` → :class:`~loom.commands.CommandHandler` → fact-event
        flow the human TUI uses. ``kind ∈ CONTROLLER_KINDS``. Kind-specific
        parameters: ``message`` for ``inject``; ``name`` + ``args`` for ``edit``;
        ``model`` for ``set_model``; ``root_worker`` for ``kill_subtree`` (each
        ignored by the other kinds). ``control_token`` (default: the surface's
        own) is attached to the payload for the handler-side token gate.

        ``signed_command`` is the remote-controller path: the full Ed25519-signed
        :class:`Command` envelope, built and signed client-side. When given, the
        other kind parameters are ignored (the envelope IS the command) and the
        request runs the hardened path — signature verification, replay guard,
        journal-before-publish (:meth:`_steer_signed`). A verification or
        freshness failure returns ``{published: False, verified: False,
        denied: <reason>}`` and publishes nothing.

        Returns a receipt ``{published, kind, source, command_id, stream_id,
        policy}``. ``published`` is ``False`` when the bus is down (the command is
        not lost — it simply was never accepted; the caller can retry).
        ``policy`` is this surface's *advisory* verdict; the authoritative check
        runs in the worker-side handler, which appends ``CommandRejected`` (and
        mutates nothing) on denial — watch ``run_events`` for it.
        """
        if signed_command is not None:
            return self._steer_signed(run_id, signed_command)
        try:
            cmd_kind = CommandKind(kind)
        except ValueError as exc:
            known = ", ".join(sorted(k.value for k in CONTROLLER_KINDS))
            raise ValueError(f"unknown steer kind {kind!r}; expected one of: {known}") from exc
        if cmd_kind not in CONTROLLER_KINDS:
            known = ", ".join(sorted(k.value for k in CONTROLLER_KINDS))
            raise ValueError(f"steer kind {kind!r} not permitted; expected one of: {known}")

        payload: dict[str, Any] = {}
        if cmd_kind is CommandKind.INJECT and message:
            payload["message"] = message
        elif cmd_kind is CommandKind.EDIT:
            payload["name"] = name or ""
            payload["args"] = dict(args or {})
        elif cmd_kind is CommandKind.SET_MODEL:
            payload["model"] = model or ""
        elif cmd_kind is CommandKind.KILL_SUBTREE:
            payload["root_worker"] = root_worker or ""
        token = control_token if control_token is not None else self.control_token
        if token:
            payload["control_token"] = token
        # source="controller" is the whole point: a controller command is a
        # first-class command, indistinguishable in transport from the human's.
        cmd = Command.new(run_id, cmd_kind, source="controller", payload=payload)
        verdict = self.policy.check(cmd)
        stream_id = publish_command(self.bus, cmd)
        return {
            "published": stream_id is not None,
            "kind": cmd_kind.value,
            "source": cmd.source,
            "command_id": cmd.id,
            "stream_id": stream_id,
            "policy": verdict.as_dict(),
        }

    def _steer_signed(self, run_id: str, envelope: dict[str, Any]) -> dict[str, Any]:
        """The hardened remote-command path: verify → replay-check → journal → publish.

        Command-layer defense in depth, deliberately transport-agnostic (module
        docstring): whatever carried the envelope here, it executes only if the
        signature verifies against the trust store, the command is fresh and
        unseen, and the journal recorded it. The publish itself is the ordinary
        channel — the worker-side policy gate still rules downstream, exactly
        as for an unsigned local steer. Malformed/disallowed envelopes raise
        ``ValueError`` (caller bug); signature/freshness failures return a
        deny receipt (attack surface — journaled best-effort, never raised).
        """
        try:
            cmd = Command.model_validate(envelope)
        except ValidationError as exc:
            raise ValueError(
                f"malformed signed command envelope ({exc.error_count()} validation errors)"
            ) from exc
        if cmd.kind not in CONTROLLER_KINDS:
            known = ", ".join(sorted(k.value for k in CONTROLLER_KINDS))
            raise ValueError(
                f"steer kind {cmd.kind.value!r} not permitted; expected one of: {known}"
            )
        if cmd.run_id != run_id:
            # run_id is a signed field — a signed command must not be spliced
            # onto a different run by the caller.
            raise ValueError(
                f"signed command run_id {cmd.run_id!r} does not match steer target {run_id!r}"
            )
        if cmd.source != "controller":
            # F5: a remote controller must not sign as "human" to dodge a
            # source-keyed policy — signed envelopes speak as the controller.
            raise ValueError(
                f"signed command must declare source='controller' (got {cmd.source!r})"
            )
        trust = self.trust_store if self.trust_store is not None else TrustStore.default()
        ok, reason = verify_incoming(cmd, trust)
        if not ok:
            self._journal_best_effort(cmd, reason=f"signature: {reason}")
            return self._deny_receipt(cmd, f"signature verification failed: {reason}")
        ok, reason = self.replay_guard.check(cmd)
        if not ok:
            self._journal_best_effort(cmd, reason=f"replay: {reason}")
            return self._deny_receipt(cmd, reason)
        from loom.command_journal import record_command

        try:
            # Audit BEFORE publish; fail closed — no journal row, no steer.
            record_command(cmd, verdict="pending", dsn=self.journal_dsn)
        except Exception:
            # F2: nothing was published — release the replay reservation so an
            # honest retry of the same envelope isn't rejected as a replay.
            self.replay_guard.release(cmd)
            return self._deny_receipt(
                cmd, "command journal unavailable — refusing an unaudited remote steer"
            )
        verdict = self.policy.check(cmd)
        stream_id = publish_command(self.bus, cmd)
        if stream_id is None:
            # F2: the publish failed (bus down) — the id is un-burned; the
            # caller's retry of this exact signed envelope must pass.
            self.replay_guard.release(cmd)
        return {
            "published": stream_id is not None,
            "verified": True,
            "kind": cmd.kind.value,
            "source": cmd.source,
            "signer": cmd.signer,
            "command_id": cmd.id,
            "stream_id": stream_id,
            "policy": verdict.as_dict(),
        }

    def _journal_best_effort(self, cmd: Command, *, reason: str) -> None:
        """Journal a rejected signed steer if the journal is up (deny-path audit)."""
        from loom.command_journal import record_command

        with contextlib.suppress(Exception):
            record_command(cmd, verdict="rejected", reason=reason, dsn=self.journal_dsn)

    @staticmethod
    def _deny_receipt(cmd: Command, reason: str) -> dict[str, Any]:
        """A structured refusal: nothing was published, and here is why."""
        return {
            "published": False,
            "verified": False,
            "denied": reason,
            "kind": cmd.kind.value,
            "source": cmd.source,
            "signer": cmd.signer,
            "command_id": cmd.id,
            "stream_id": None,
        }

    def check_policy(
        self, kind: str, source: str = "controller", control_token: str | None = None
    ) -> dict[str, Any]:
        """The policy verdict a command of ``kind`` from ``source`` would get.

        Dry-run only — nothing is published. Uses this surface's policy (the same
        one the handler should be configured with) so a controller can see
        whether a steer would be rejected before spending it. ``control_token``
        defaults to the surface's own credential.
        """
        if source not in ("human", "controller"):
            raise ValueError(f"unknown source {source!r}; expected 'human' or 'controller'")
        payload: dict[str, Any] = {}
        token = control_token if control_token is not None else self.control_token
        if token:
            payload["control_token"] = token
        cmd = Command.new(
            "policy-check",
            CommandKind(kind),
            source=cast("CommandSource", source),
            payload=payload,
        )
        verdict = self.policy.check(cmd)
        return {"kind": kind, "source": source, **verdict.as_dict()}


def _event_dict(ev: Event) -> dict[str, Any]:
    """A JSON-serializable view of an event for the observe tools."""
    return {
        "seq": ev.seq,
        "id": ev.id,
        "type": ev.type.value,
        "source": ev.source,
        "caused_by": ev.caused_by,
        "ts": ev.timestamp.isoformat(),
        "payload": ev.payload,
    }


# --------------------------------------------------------------------------- #
# FastMCP wrapping — Claude Code attaches here as an MCP client
# --------------------------------------------------------------------------- #

_INSTRUCTIONS = """\
Loom control plane — observe and steer live agent runs.

You are an external controller attached to the same runs a human TUI is watching.
You are privileged only in policy, never in transport: your steering is untrusted
input to the authz + confirmation gates, exactly like the human's.

Observe (read-only): list_runs, run_state, run_events, pending_confirmation,
check_policy (dry-run policy verdict for a would-be steer).
Steer (write): steer(run_id, kind, message?, name?, args?, model?, root_worker?,
control_token?) with kind ∈ {pause, resume, inject, interrupt, approve, deny,
edit, set_model, kill_subtree}.

An `inject` adds context but CANNOT approve a pending confirmation — only an
explicit `approve` resolves it, and the tool's authz gate still runs afterward.
Every steer is additionally checked against a declarative policy at the
worker-side handler; a denied command appends a CommandRejected audit fact and
changes nothing. When a control token is configured, present it to steer.\
"""


def build_server(surface: ControlSurface, *, name: str = "loom-control") -> FastMCP:
    """Wrap a :class:`ControlSurface` as a FastMCP server.

    Each tool is a thin adapter over the corresponding surface method — no logic
    lives in the wrappers, so the headless surface tests fully cover them. The
    server binds loopback by default (see the module docstring on auth).
    """
    from mcp.server.fastmcp import FastMCP

    mcp: FastMCP = FastMCP(name, instructions=_INSTRUCTIONS)

    @mcp.tool()
    def list_runs(limit: int = 20) -> list[dict[str, Any]]:
        """List recent runs with coarse status (newest first)."""
        return surface.list_runs(limit)

    @mcp.tool()
    def run_state(run_id: str) -> dict[str, Any]:
        """Current projection of a run: status, turns, last action/observation."""
        return surface.run_state(run_id)

    @mcp.tool()
    def run_events(run_id: str, since_seq: int = -1) -> list[dict[str, Any]]:
        """Events for a run with seq > since_seq (replay/backfill on attach)."""
        return surface.run_events(run_id, since_seq)

    @mcp.tool()
    def pending_confirmation(run_id: str) -> dict[str, Any] | None:
        """The confirmation prompt blocking a run, or null if not blocked."""
        return surface.pending_confirmation(run_id)

    @mcp.tool()
    def steer(
        run_id: str,
        kind: str,
        message: str | None = None,
        name: str | None = None,
        args: dict[str, Any] | None = None,
        model: str | None = None,
        root_worker: str | None = None,
        control_token: str | None = None,
        signed_command: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Steer a run: pause|resume|inject|interrupt|approve|deny|edit|set_model|kill_subtree.

        Kind-specific params: message (inject), name+args (edit), model
        (set_model), root_worker (kill_subtree), control_token (when the policy
        requires one). Publishes a controller command through the SAME gate the
        human TUI uses — an inject cannot approve a pending confirmation; only
        `approve` can, and the tool's authz gate still runs after approval. The
        receipt carries an advisory policy verdict; the authoritative policy
        check runs at the handler (denial → CommandRejected on the log).
        signed_command (a full Ed25519-signed Command envelope, for REMOTE
        controllers) runs the hardened path instead: signature verification,
        replay guard, and journal-before-publish; a failure returns
        {published: false, denied: <reason>} and publishes nothing.
        """
        return surface.steer(
            run_id,
            kind,
            message,
            name=name,
            args=args,
            model=model,
            root_worker=root_worker,
            control_token=control_token,
            signed_command=signed_command,
        )

    @mcp.tool()
    def check_policy(
        kind: str, source: str = "controller", control_token: str | None = None
    ) -> dict[str, Any]:
        """Dry-run the steering policy: the verdict a command of `kind` from `source` would get.

        Read-only — nothing is published. Use before a steer to see whether the
        policy would reject it (and why).
        """
        return surface.check_policy(kind, source, control_token)

    return mcp


def build_default_server(*, name: str = "loom-control") -> FastMCP:
    """Build a server wired to the live Postgres store + Valkey bus.

    Convenience for ``loom serve-control``: constructs an :class:`EventStore`
    (truth) and a :class:`Bus` (the command channel) and wraps them. The active
    policy comes from ``$LOOM_POLICY_FILE`` (open default when unset); the
    credentials this server presents on behalf of its attached controller come
    from ``$LOOM_CONTROL_TOKEN`` / ``$LOOM_OBSERVE_TOKEN``.
    """
    import os

    from loom.bus import Bus
    from loom.policy import active_policy
    from loom.store import EventStore

    policy, _src = active_policy()
    surface = ControlSurface(
        store=EventStore(),
        bus=Bus(),
        policy=policy,
        observe_token=os.environ.get("LOOM_OBSERVE_TOKEN") or None,
        control_token=os.environ.get("LOOM_CONTROL_TOKEN") or None,
    )
    return build_server(surface, name=name)


def serve(
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    name: str = "loom-control",
) -> None:
    """Run the Loom control MCP server (loopback-bound).

    ``transport="stdio"`` is the default a local Claude Code launches as a
    subprocess. ``transport="http"`` serves streamable-HTTP on ``host:port`` —
    ``host`` stays ``127.0.0.1`` (loopback) for this slice; a remote controller is
    Slice-6 mTLS hardening, not this bind.
    """
    server = build_default_server(name=name)
    if transport == "stdio":
        server.run(transport="stdio")
        return
    if transport == "http":
        server.settings.host = host
        server.settings.port = port
        server.run(transport="streamable-http")
        return
    raise ValueError(f"unknown transport {transport!r}; expected 'stdio' or 'http'")
