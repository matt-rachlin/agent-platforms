"""Loom control plane — the CQRS command channel + handler (ADR-064, §6).

Observe and control are split. Events (:mod:`loom.events`) are immutable facts
that only the runtime appends. **Commands are requests** ("please do this") from
a human (the TUI) or an external controller (Slice 3). They ride a *separate*
single-consumer Valkey Stream — ``loom:commands:<run_id>`` — that the worker is
the sole reader of, so ordering is total (the arbitration substrate ADR-064
§5 builds on).

A command never writes the log directly. It hits the :class:`CommandHandler`,
which validates it, applies policy, and *only then* appends the resulting fact
event(s) via the store. The handler is therefore the single writer of
command-derived facts, and it inherits the ADR-062 append path — the load-bearing
rule from ADR-064 §6:

    Injected steering is untrusted input to the tool-permission gate, never a
    bypass of it. An ``inject`` produces a ``MessageEmitted`` and nothing more —
    it can never resolve a pending confirmation. Only an explicit ``approve`` /
    ``deny`` writes a ``ConfirmationResolved``, and the worker's dispatch authz
    check still runs *after* an approval.

Command→fact map (handler policy):

===============  ==========================================================
kind             fact event(s) appended
===============  ==========================================================
``pause``        ``RunPaused``
``resume``       ``RunResumed``
``inject``       ``MessageEmitted`` (``source`` = the command's source)
``interrupt``    ``RunErrored(error="interrupted")`` — the clean terminal stop
``approve``      ``ConfirmationResolved(approved=True)``  *iff a confirm is pending*
``deny``         ``ConfirmationResolved(approved=False)`` *iff a confirm is pending*
``edit``         ``ActionEdited(name, args)`` — change the next proposed action
``set_model``    ``ModelChanged(old_model, new_model)`` — swap the model mid-run
``kill_subtree`` ``SubtreeKilled(root_worker)`` — cancel a worker group
``query``        — (read-only; no fact)
*(any, denied)*  ``CommandRejected(command_kind, source, reason)`` — audit only
===============  ==========================================================

Slice-6 hardening: the handler consults a declarative :class:`loom.policy.Policy`
**before** applying any command (``assert_authorized`` runs downstream of
injection — a drained command is untrusted input to the gate, never a bypass).
A denied command appends exactly one ``CommandRejected`` audit fact and mutates
nothing: no state event, no worker-side fold (``Steering`` skips its local
apply for a rejected command).

Wave-5 hardening — the signature as the trust anchor at the handler
-------------------------------------------------------------------

A run can require that every command it accepts is Ed25519-signed by a trusted
signer: set ``require_signature=True`` on its :class:`loom.policy.Policy` and
hand the :class:`CommandHandler` a :class:`loom.signing.TrustStore` (via the
handler's ``trust_store`` param or ``Steering.for_run(..., trust_store=...)``).
Every drained command — whatever ingress it rode: the mTLS web plane, the MCP
surface, or a raw ``XADD`` onto ``loom:commands:<run_id>`` — is then checked
with :func:`verify_incoming` BEFORE the policy gate. A failure (unsigned,
unknown signer, bad signature, or no trust store configured) appends exactly
one ``CommandRejected`` audit fact and nothing else: no derived fact, no
worker-side fold. The remote-ingress checks (401/409 + journal) remain, but
they are no longer the only line — the handler, which every command passes
through, is. With ``require_signature=False`` (the default) behavior is
byte-for-byte the historical unsigned loopback flow.

Deployment requirement (audit F1): the Valkey instance carrying
``loom:commands:*`` must be **loopback-only or AUTH-protected — never the
tailnet-listening instance**. Anyone who can ``XADD`` to the command stream can
enqueue commands; ``require_signature`` makes an unsigned/forged command inert
at the handler, but the stream itself should still not be reachable from the
network. The code fix and this deployment posture together close the finding.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field
from ulid import ULID

from loom.events import Event, EventType
from loom.store import project

if TYPE_CHECKING:
    from loom.bus import Bus
    from loom.policy import Policy
    from loom.signing import Signer, TrustStore

#: A command originates from the human TUI or an external controller (Slice 3).
#: Both are indistinguishable to the runtime at the transport — privileged only
#: in the policy the handler applies (ADR-064 §2).
CommandSource = Literal["human", "controller"]


class CommandKind(StrEnum):
    """The steering verbs the control plane accepts (ADR-064 §2)."""

    PAUSE = "pause"
    RESUME = "resume"
    INJECT = "inject"
    INTERRUPT = "interrupt"
    APPROVE = "approve"
    DENY = "deny"
    QUERY = "query"
    # --- Slice-6 steering build-out (2026-07-11) ---
    EDIT = "edit"  # change the next proposed action → ActionEdited
    SET_MODEL = "set_model"  # swap the worker's model mid-run → ModelChanged
    KILL_SUBTREE = "kill_subtree"  # cancel a worker group → SubtreeKilled


class Command(BaseModel):
    """An immutable steering request on the command channel (ADR-064 §2).

    Frozen, like an :class:`~loom.events.Event`, so it can be logged as a
    tamper-evident audit record. Unlike an event it never enters the run log
    directly — it is translated to fact event(s) by the :class:`CommandHandler`.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    run_id: str
    source: CommandSource
    kind: CommandKind
    priority: int = 0
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: datetime
    # Optional Ed25519 provenance (loom.signing). ``None``/``None`` — the
    # default — is exactly the pre-signing command: local paths stay unsigned;
    # the remote transport requires both via ``verify_incoming``. The signature
    # covers the SIGNED_FIELDS above, never these two envelope fields.
    signer: str | None = None
    signature: str | None = None

    @classmethod
    def new(
        cls,
        run_id: str,
        kind: CommandKind | str,
        *,
        source: CommandSource = "human",
        payload: dict[str, Any] | None = None,
        priority: int = 0,
    ) -> Command:
        """Build a command (fresh ULID id, UTC ``ts``)."""
        return cls(
            id=str(ULID()),
            run_id=run_id,
            source=source,
            kind=CommandKind(kind),
            priority=priority,
            payload=dict(payload or {}),
            ts=datetime.now(UTC),
        )

    def signed(self, signer: str, signature: str) -> Command:
        """A copy carrying signer provenance (the model is frozen, never mutated)."""
        return self.model_copy(update={"signer": signer, "signature": signature})


# --------------------------------------------------------------------------- #
# Channel — publish (any controller) + drain (the worker, single-consumer)
# --------------------------------------------------------------------------- #


def publish_command(bus: Bus, cmd: Command, *, signer: Signer | None = None) -> str | None:
    """Publish ``cmd`` to its run's command stream. Returns the stream id.

    Any controller calls this — the TUI keybindings, ``loom steer``, a Slice-3
    external client. No-ops (returns ``None``) when the bus is down.

    ``signer`` (a :class:`loom.signing.Signer`) is opt-in: when given, the
    command is Ed25519-signed before publish so the receiving side can verify
    it via :func:`verify_incoming`. When omitted (every existing caller),
    behavior is byte-for-byte the unsigned publish — no crypto on the local
    path. Journaling likewise stays at the control entry seams, never here.
    """
    from loom.bus import command_stream_key

    if signer is not None:
        from loom.signing import sign_command

        cmd = cmd.signed(signer.name, sign_command(cmd, signer))
    return bus.publish_raw(command_stream_key(cmd.run_id), cmd.model_dump_json())


def verify_incoming(cmd: Command, trust_store: TrustStore) -> tuple[bool, str]:
    """Gate for remotely-received commands: ``(ok, reason)``.

    The remote transport (a later slice) calls this on every command before it
    touches the stream. Policy is strict-by-absence: an unsigned command is
    ``(False, "unsigned")`` — the remote path can require signatures while the
    local path keeps publishing unsigned. Never raises on the accept path.
    """
    if cmd.signer is None or cmd.signature is None:
        return (False, "unsigned")
    if not trust_store.is_authorized(cmd.signer):
        return (False, f"unknown signer: {cmd.signer}")
    if not trust_store.verify(cmd, cmd.signature, cmd.signer):
        return (False, f"bad signature from signer: {cmd.signer}")
    return (True, "verified")


def drain_commands(bus: Bus, run_id: str, since: str = "0") -> list[tuple[str, Command]]:
    """Read all commands after ``since`` — the worker's single-consumer drain.

    Returns ``(stream_id, Command)`` pairs in total order; advance ``since`` to
    the last returned id to poll for more. Non-blocking; ``[]`` when empty/down.
    """
    from loom.bus import command_stream_key

    key = command_stream_key(run_id)
    out: list[tuple[str, Command]] = []
    for stream_id, raw in bus.read_raw_since(key, last_id=since):
        out.append((stream_id, Command.model_validate_json(raw)))
    return out


# --------------------------------------------------------------------------- #
# Handler — the only writer of command-derived facts
# --------------------------------------------------------------------------- #


@runtime_checkable
class FactStore(Protocol):
    """What the handler needs: append a fact + replay for policy checks.

    :class:`loom.store.EventStore` satisfies it; the worker's ``ListSink`` grows
    a matching ``replay`` so offline tests share the exact code path.
    """

    def append_event(self, event: Event) -> Event: ...

    def replay(self, run_id: str) -> list[Event]: ...


@dataclass
class CommandHandler:
    """Validate → apply policy → append the resulting fact event(s).

    The single trusted writer of command-derived facts (ADR-064 §6). Every fact
    is attributed to the command's ``source``, so ``loom:events`` doubles as a
    steering audit: a ``MessageEmitted`` from ``human`` is visibly a human
    injection, not something the agent said.

    ``policy`` (Slice 6) is the declarative authz gate consulted *before* any
    command is applied — ``None`` means the open :func:`loom.policy.default_policy`
    (allow everything, no tokens), which preserves pre-Slice-6 behavior exactly.
    A denied command appends one ``CommandRejected`` audit fact and nothing else.

    ``trust_store`` (wave-5 hardening) is the Ed25519 authorization list a
    signature-required run verifies against. It is only consulted when the
    policy sets ``require_signature=True``; a signature-required run with
    ``trust_store=None`` rejects everything (fail closed). ``None`` with the
    default policy is exactly the historical unsigned handler.
    """

    store: FactStore
    policy: Policy | None = None
    trust_store: TrustStore | None = None

    def handle(self, cmd: Command) -> list[Event]:
        """Apply ``cmd`` and return the fact event(s) appended (possibly none).

        The signature gate (when the policy requires one) and the policy run
        first, downstream of injection: anything that reached the command
        channel — human, controller, or an injected/forged publish — is
        untrusted input to these gates. Denial → a single ``CommandRejected``
        audit fact; the run is not mutated.
        """
        from loom.policy import PolicyDenied, default_policy

        policy = self.policy if self.policy is not None else default_policy()
        if policy.require_signature:
            # The trust anchor at the drain (audit F1): every command — however
            # it reached the stream — must carry a valid signature from a
            # trusted signer. No trust store means nothing can verify: fail
            # closed, never open.
            ok, reason = (
                verify_incoming(cmd, self.trust_store)
                if self.trust_store is not None
                else (False, "no trust store configured")
            )
            if not ok:
                return [
                    self._append(
                        cmd,
                        EventType.COMMAND_REJECTED,
                        {
                            "command_kind": cmd.kind.value,
                            "source": cmd.source,
                            "reason": f"signature required: {reason}",
                        },
                    )
                ]
        try:
            policy.assert_authorized(cmd)
        except PolicyDenied as exc:
            return [
                self._append(
                    cmd,
                    EventType.COMMAND_REJECTED,
                    {"command_kind": cmd.kind.value, "source": cmd.source, "reason": exc.reason},
                )
            ]
        match cmd.kind:
            case CommandKind.PAUSE:
                return [self._append(cmd, EventType.RUN_PAUSED, {"reason": self._reason(cmd)})]
            case CommandKind.RESUME:
                return [self._append(cmd, EventType.RUN_RESUMED, {})]
            case CommandKind.INJECT:
                text = str(cmd.payload.get("message", ""))
                role = str(cmd.payload.get("role", "user"))
                return [self._append(cmd, EventType.MESSAGE_EMITTED, {"role": role, "text": text})]
            case CommandKind.INTERRUPT:
                return [self._append(cmd, EventType.RUN_ERRORED, {"error": "interrupted"})]
            case CommandKind.APPROVE | CommandKind.DENY:
                # Policy: only resolve a confirmation that is actually pending.
                # This is what makes an inject unable to auto-approve — an inject
                # is a MessageEmitted, so it never flips awaiting_confirmation.
                state = project(self.store.replay(cmd.run_id))
                if not state.awaiting_confirmation:
                    return []
                approved = cmd.kind is CommandKind.APPROVE
                return [
                    self._append(
                        cmd,
                        EventType.CONFIRMATION_RESOLVED,
                        {"approved": approved, "note": self._reason(cmd)},
                    )
                ]
            case CommandKind.EDIT:
                # Change the next proposed action. Validation: an edit without a
                # target action name changes nothing → no fact (same shape as an
                # approve with nothing pending).
                name = str(cmd.payload.get("name", cmd.payload.get("action", "")))
                if not name:
                    return []
                args = dict(cmd.payload.get("args") or {})
                return [
                    self._append(
                        cmd,
                        EventType.ACTION_EDITED,
                        {"name": name, "args": args, "source": cmd.source},
                    )
                ]
            case CommandKind.SET_MODEL:
                new_model = str(cmd.payload.get("model", ""))
                if not new_model:
                    return []
                old_model = self._current_model(cmd.run_id)
                return [
                    self._append(
                        cmd,
                        EventType.MODEL_CHANGED,
                        {"old_model": old_model, "new_model": new_model, "source": cmd.source},
                    )
                ]
            case CommandKind.KILL_SUBTREE:
                root = str(cmd.payload.get("root_worker", cmd.payload.get("worker", "")))
                if not root:
                    return []
                return [
                    self._append(
                        cmd,
                        EventType.SUBTREE_KILLED,
                        {"root_worker": root, "source": cmd.source},
                    )
                ]
            case CommandKind.QUERY:
                return []
        return []  # pragma: no cover - exhaustive match above

    def _current_model(self, run_id: str) -> str:
        """The model in effect per the log: the last ``ModelChanged`` wins.

        The run log doesn't record the spec's initial model, so before any swap
        this is ``""`` (unknown-to-the-log) — the audit still fully orders swaps.
        """
        model = ""
        for ev in self.store.replay(run_id):
            if ev.type is EventType.MODEL_CHANGED:
                model = str(ev.payload.get("new_model", model))
        return model

    def _append(self, cmd: Command, etype: EventType, payload: dict[str, Any]) -> Event:
        ev = Event.new(cmd.run_id, etype, cmd.source, payload)
        return self.store.append_event(ev)

    @staticmethod
    def _reason(cmd: Command) -> str:
        return str(cmd.payload.get("reason", cmd.payload.get("note", "")))


# --------------------------------------------------------------------------- #
# Steering — the worker-side coordinator wired to the loop yield points
# --------------------------------------------------------------------------- #


@dataclass
class Steering:
    """Drains the command channel at the worker's yield points (§5 / §6).

    The worker consults one :class:`Steering` per run. At each turn boundary and
    each tool-call boundary it calls :meth:`drain`, which reads new commands in
    total order, runs each through the :class:`CommandHandler` (appending the
    fact event), and folds the resulting local state:

    - ``pause`` / ``resume`` → :attr:`paused`; the worker parks in
      :meth:`wait_if_paused` (idle poll + sleep, never a busy loop).
    - ``inject`` → queued in :attr:`_injections`, drained into the conversation
      by :meth:`take_injections` *before the next model call*, attributed to its
      source. It writes a ``MessageEmitted`` fact and nothing else.
    - ``interrupt`` → :attr:`interrupted`; the worker returns the partial state
      (the handler already logged the terminal ``RunErrored``).
    - ``approve`` / ``deny`` → a ``ConfirmationResolved`` fact, surfaced through
      :meth:`await_confirmation`. Only these resolve a pending confirmation.
    - ``edit`` → queued in :attr:`_edits`, drained via :meth:`take_edits` so the
      worker can replace the next proposed action (the ``ActionEdited`` fact is
      already on the log).
    - ``set_model`` → :attr:`model_override`; the worker reads it before each
      LLM call to swap the model mid-run (``ModelChanged`` fact logged).
    - ``kill_subtree`` → appended to :attr:`killed_subtrees`; a worker checks
      :meth:`is_subtree_killed` for itself/its group and winds down.

    A command the handler's policy **rejected** (it appended ``CommandRejected``)
    is *not* folded locally — a denied ``pause`` cannot park the loop, a denied
    ``inject`` never reaches the conversation.

    ``on_fact`` lets the worker fold handler-appended facts into its own local
    event list so the returned :class:`~loom.store.RunState` stays consistent.
    """

    bus: Bus
    handler: CommandHandler
    run_id: str
    poll_interval: float = 0.05
    on_fact: Callable[[Event], None] | None = None

    cursor: str = "0"
    paused: bool = False
    interrupted: bool = False
    model_override: str | None = None
    killed_subtrees: list[str] = field(default_factory=list)
    _injections: list[tuple[str, str]] = field(default_factory=list)
    _edits: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    _confirmation_approved: bool | None = None

    @classmethod
    def for_run(
        cls,
        bus: Bus,
        store: FactStore,
        run_id: str,
        *,
        poll_interval: float = 0.05,
        policy: Policy | None = None,
        trust_store: TrustStore | None = None,
    ) -> Steering:
        """Build a :class:`Steering` with a handler bound to ``store``.

        ``store`` must be the *same* sink the worker appends its own events to,
        so command-derived facts share the run's gap-free ``seq`` ordering.
        ``policy`` is the Slice-6 authz gate (``None`` = open default policy).
        ``trust_store`` (``None`` default keeps every existing caller working)
        supplies the handler's signature-verification anchor for a run whose
        policy sets ``require_signature=True``.
        """
        return cls(
            bus=bus,
            handler=CommandHandler(store, policy=policy, trust_store=trust_store),
            run_id=run_id,
            poll_interval=poll_interval,
        )

    def drain(self) -> list[Command]:
        """Read + apply all pending commands in order. Returns the commands seen."""
        seen: list[Command] = []
        for stream_id, cmd in drain_commands(self.bus, self.run_id, self.cursor):
            self.cursor = stream_id
            facts = self.handler.handle(cmd)
            rejected = any(f.type is EventType.COMMAND_REJECTED for f in facts)
            for f in facts:
                if self.on_fact is not None:
                    self.on_fact(f)
                if f.type is EventType.CONFIRMATION_RESOLVED:
                    self._confirmation_approved = bool(f.payload["approved"])
            if not rejected:
                # A policy-denied command must have NO worker-side effect: the
                # CommandRejected audit fact is its entire footprint.
                self._apply(cmd)
            seen.append(cmd)
        return seen

    def _apply(self, cmd: Command) -> None:
        match cmd.kind:
            case CommandKind.PAUSE:
                self.paused = True
            case CommandKind.RESUME:
                self.paused = False
            case CommandKind.INTERRUPT:
                self.interrupted = True
            case CommandKind.INJECT:
                self._injections.append((cmd.source, str(cmd.payload.get("message", ""))))
            case CommandKind.EDIT:
                name = str(cmd.payload.get("name", cmd.payload.get("action", "")))
                if name:
                    self._edits.append((cmd.source, name, dict(cmd.payload.get("args") or {})))
            case CommandKind.SET_MODEL:
                model = str(cmd.payload.get("model", ""))
                if model:
                    self.model_override = model
            case CommandKind.KILL_SUBTREE:
                root = str(cmd.payload.get("root_worker", cmd.payload.get("worker", "")))
                if root:
                    self.killed_subtrees.append(root)
            case _:
                # approve/deny surface via the CONFIRMATION_RESOLVED fact above;
                # query is a no-op.
                pass

    def wait_if_paused(self) -> None:
        """Block while paused — idle (poll + sleep), until resume or interrupt."""
        while self.paused and not self.interrupted:
            self.drain()
            if self.paused and not self.interrupted:
                time.sleep(self.poll_interval)

    def take_injections(self) -> list[tuple[str, str]]:
        """Return and clear queued ``(source, message)`` injections."""
        out = self._injections
        self._injections = []
        return out

    def take_edits(self) -> list[tuple[str, str, dict[str, Any]]]:
        """Return and clear queued ``(source, name, args)`` action edits.

        The worker consumes these at its tool-call boundary to replace the next
        proposed action; the ``ActionEdited`` fact is already on the log.
        """
        out = self._edits
        self._edits = []
        return out

    def is_subtree_killed(self, worker_id: str) -> bool:
        """Whether ``worker_id`` falls under any killed subtree root.

        Matches the root exactly or as a ``/``-path prefix (``root_worker="w1"``
        kills ``w1`` and ``w1/child``), so a group cancel reaches descendants.
        """
        for root in self.killed_subtrees:
            if worker_id == root or worker_id.startswith(root + "/"):
                return True
        return False

    def await_confirmation(self) -> bool | None:
        """Block until an ``approve``/``deny`` resolves the pending confirmation.

        Returns ``True`` (approved), ``False`` (denied), or ``None`` if an
        ``interrupt`` arrived first. An ``inject`` (or any non-approve command)
        drained while blocked is applied for its own effect but can **never**
        resolve the confirmation — the security-critical ADR-064 §6 rule.
        """
        self._confirmation_approved = None
        while True:
            self.drain()
            if self.interrupted:
                return None
            if self._confirmation_approved is not None:
                result = self._confirmation_approved
                self._confirmation_approved = None
                return result
            time.sleep(self.poll_interval)
