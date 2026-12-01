"""Loom policy-as-code — the declarative authz layer over the steering gate
(Slice 6 control hardening).

ADR-064 §2 said controllers are "privileged only in policy, never in transport".
Until this module, "policy" was implicit (the handler's confirmation check).
This makes it explicit and declarative: a :class:`Policy` is data — token
requirements plus an ordered rule set — that the :class:`~loom.commands.
CommandHandler` consults **before** applying any command. A denied command
appends a single ``CommandRejected`` audit fact (payload ``{command_kind,
source, reason}``) and mutates nothing else; the worker-side
:class:`~loom.commands.Steering` also skips its local fold for a rejected
command, so a denied ``pause`` can never park the loop.

Two load-bearing properties:

- **Observe/control token split.** A controller may observe (the read-only
  surface tools + ``query``) with the *observe* token, but steering (every
  mutating kind) requires the *control* token when one is configured. The
  control token implies observe. Tokens are compared with
  :func:`hmac.compare_digest` and are carried in the command payload — they are
  **never** copied into fact events (the handler only writes whitelisted
  payload fields).
- **Downstream of injection.** :meth:`Policy.assert_authorized` runs inside the
  handler, i.e. *after* a command has been drained off the channel — injected
  steering is untrusted input to this gate, never a bypass of it. Anything that
  can publish on ``loom:commands:<run_id>`` still cannot steer without passing
  the policy, and even an *allowed* ``inject`` remains a ``MessageEmitted`` that
  can never resolve a confirmation (the ADR-064 §6 rule is unchanged, one gate
  further down).

Rule evaluation is fail-closed where it matters: the token gate runs first and
is absolute; then the highest-priority matching rule wins, with ``deny``
beating ``allow`` at equal priority; :attr:`Policy.default_effect` decides when
nothing matches (``allow`` by default — the open, back-compatible posture).
"""

from __future__ import annotations

import hmac
import os
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from loom.commands import Command, CommandKind

if TYPE_CHECKING:
    import typer

#: Command kinds that mutate a run (directly or via worker-side effects) —
#: these require the control token when one is configured. ``query`` is the
#: only read-only verb on the command channel.
CONTROL_KINDS: frozenset[CommandKind] = frozenset(
    k for k in CommandKind if k is not CommandKind.QUERY
)

#: Read-only command kinds — gated by the observe token (control implies it).
OBSERVE_KINDS: frozenset[CommandKind] = frozenset({CommandKind.QUERY})

#: Env var naming a JSON policy file to load as the active policy.
POLICY_FILE_ENV = "LOOM_POLICY_FILE"

Effect = Literal["allow", "deny"]


class PolicyDenied(Exception):
    """Raised when a command (or an observe call) fails the policy gate."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PolicyRule(BaseModel):
    """One declarative allow/deny rule over command source x kind.

    ``sources`` / ``kinds`` of ``None`` match anything; otherwise membership.
    ``priority`` orders rules (higher wins); at equal priority ``deny`` beats
    ``allow``. ``reason`` is surfaced verbatim in verdicts / audit facts.
    """

    model_config = ConfigDict(frozen=True)

    effect: Effect
    sources: tuple[str, ...] | None = None
    kinds: tuple[CommandKind, ...] | None = None
    priority: int = 0
    reason: str = ""

    def matches(self, cmd: Command) -> bool:
        """Whether this rule applies to ``cmd`` (source AND kind both match)."""
        if self.sources is not None and cmd.source not in self.sources:
            return False
        return not (self.kinds is not None and cmd.kind not in self.kinds)

    def describe(self) -> str:
        """Human-readable one-liner for verdicts when ``reason`` is empty."""
        srcs = ",".join(self.sources) if self.sources is not None else "*"
        kinds = ",".join(k.value for k in self.kinds) if self.kinds is not None else "*"
        return f"{self.effect} source={srcs} kind={kinds} (priority {self.priority})"


class Verdict(BaseModel):
    """The outcome of a policy check — carried into receipts and audit facts."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    reason: str = ""
    rule: PolicyRule | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-friendly view for control-surface receipts."""
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "rule": None if self.rule is None else self.rule.describe(),
        }


_ALLOW = Verdict(allowed=True, reason="")


class Policy(BaseModel):
    """A declarative policy over the steering command gate.

    - ``control_token`` — when set, every mutating command must present a
      matching ``control_token`` in its payload (unless its source is in
      ``token_exempt_sources``, e.g. the local human TUI).
    - ``observe_token`` — when set, observation (surface reads + ``query``)
      must present it; the control token also satisfies it.
    - ``rules`` — per-source/per-kind allow/deny with priority.
    - ``default_effect`` — verdict when no rule matches (default ``allow``).
    - ``require_signature`` — when ``True``, the run only accepts commands
      carrying a valid Ed25519 signature from a trusted signer. Enforced by
      the :class:`~loom.commands.CommandHandler` (which needs a
      :class:`~loom.signing.TrustStore`) BEFORE this policy's own check runs —
      so even a command ``XADD``-ed straight onto ``loom:commands:<run_id>``
      is verified at the drain. ``False`` (the default) keeps the historical
      unsigned loopback behavior byte-for-byte.
    """

    model_config = ConfigDict(frozen=True)

    control_token: str | None = None
    observe_token: str | None = None
    token_exempt_sources: tuple[str, ...] = ()
    rules: tuple[PolicyRule, ...] = ()
    default_effect: Effect = "allow"
    require_signature: bool = False

    # --- the command gate (runs inside the handler, downstream of injection) - #

    def check(self, cmd: Command) -> Verdict:
        """Evaluate ``cmd``: token gate first (absolute), then rules, then default."""
        token_verdict = self._check_token(cmd)
        if not token_verdict.allowed:
            return token_verdict
        best: PolicyRule | None = None
        for rule in self.rules:
            if not rule.matches(cmd):
                continue
            if best is None or (rule.priority, rule.effect == "deny") > (
                best.priority,
                best.effect == "deny",
            ):
                best = rule
        if best is not None:
            allowed = best.effect == "allow"
            reason = best.reason or best.describe()
            return Verdict(allowed=allowed, reason="" if allowed else reason, rule=best)
        if self.default_effect == "allow":
            return _ALLOW
        return Verdict(
            allowed=False,
            reason=f"denied by default policy (no rule matches {cmd.kind.value} from {cmd.source})",
        )

    def assert_authorized(self, cmd: Command) -> None:
        """Raise :class:`PolicyDenied` unless ``cmd`` passes :meth:`check`.

        This is the gate the :class:`~loom.commands.CommandHandler` runs for
        every drained command — downstream of injection by construction.
        """
        verdict = self.check(cmd)
        if not verdict.allowed:
            raise PolicyDenied(verdict.reason)

    def _check_token(self, cmd: Command) -> Verdict:
        if cmd.source in self.token_exempt_sources:
            return _ALLOW
        presented = str(cmd.payload.get("control_token") or "")
        if (
            cmd.kind in CONTROL_KINDS
            and self.control_token is not None
            and not _token_ok(presented, self.control_token)
        ):
            return Verdict(
                allowed=False,
                reason=f"control token required to steer ({cmd.kind.value})"
                if not presented
                else "control token invalid",
            )
        if cmd.kind in OBSERVE_KINDS:
            observed = str(cmd.payload.get("observe_token") or "") or presented
            return self.check_observe(observed or None)
        return _ALLOW

    # --- the observe gate (runs at the control surface's read tools) --------- #

    def check_observe(self, presented: str | None) -> Verdict:
        """Whether ``presented`` grants observation. Control token implies it."""
        if self.observe_token is None:
            return _ALLOW
        token = presented or ""
        if _token_ok(token, self.observe_token):
            return _ALLOW
        if self.control_token is not None and _token_ok(token, self.control_token):
            return _ALLOW
        return Verdict(
            allowed=False,
            reason="observe token required" if not presented else "observe token invalid",
        )

    def assert_observe(self, presented: str | None) -> None:
        """Raise :class:`PolicyDenied` unless ``presented`` grants observation."""
        verdict = self.check_observe(presented)
        if not verdict.allowed:
            raise PolicyDenied(verdict.reason)

    # --- introspection -------------------------------------------------------- #

    def redacted_dump(self) -> dict[str, Any]:
        """A JSON-friendly dump with token *values* masked (presence kept)."""
        data = self.model_dump(mode="json")
        for key in ("control_token", "observe_token"):
            if data.get(key):
                data[key] = "***"
        return data


def _token_ok(presented: str, expected: str) -> bool:
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


# --------------------------------------------------------------------------- #
# Construction helpers
# --------------------------------------------------------------------------- #


def default_policy() -> Policy:
    """The open, back-compatible policy: no tokens, no rules, default-allow.

    Every pre-Slice-6 behavior is preserved under it — the handler consults it
    and it always says yes, so the confirmation gate remains the only check.
    """
    return Policy()


def controller_locked_policy(control_token: str, *, observe_token: str | None = None) -> Policy:
    """The observe/control split, ready-made: humans steer freely; a controller
    may observe (optionally with ``observe_token``) but must present
    ``control_token`` to steer."""
    return Policy(
        control_token=control_token,
        observe_token=observe_token,
        token_exempt_sources=("human",),
    )


def load_policy(path: str) -> Policy:
    """Load a :class:`Policy` from a JSON file (pydantic-validated)."""
    with open(path, encoding="utf-8") as fh:
        return Policy.model_validate_json(fh.read())


def active_policy() -> tuple[Policy, str]:
    """The process-wide active policy + where it came from.

    ``$LOOM_POLICY_FILE`` names a JSON policy file; absent that, the open
    :func:`default_policy` applies. Returns ``(policy, source_description)``.
    """
    path = os.environ.get(POLICY_FILE_ENV, "").strip()
    if path:
        return load_policy(path), path
    return default_policy(), "built-in default (open; set $LOOM_POLICY_FILE to override)"


# --------------------------------------------------------------------------- #
# CLI — `loom policy show` (wired by cli.py calling register(app))
# --------------------------------------------------------------------------- #


def register(app: typer.Typer) -> None:
    """Attach the ``loom policy`` sub-commands to ``app`` (call from cli.py)."""
    import json

    import typer as _typer

    policy_app = _typer.Typer(no_args_is_help=True, help="Inspect the steering policy.")

    @policy_app.command("show")
    def show(
        file: str = _typer.Option(
            "", "--file", "-f", help=f"Policy JSON file (default: ${POLICY_FILE_ENV} or built-in)."
        ),
    ) -> None:
        """Show the active policy (token values redacted)."""
        if file:
            pol, source = load_policy(file), file
        else:
            pol, source = active_policy()
        _typer.echo(f"# source: {source}")
        _typer.echo(json.dumps(pol.redacted_dump(), indent=2))

    app.add_typer(policy_app, name="policy")
