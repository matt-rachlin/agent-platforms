"""Policy-as-code over the steering gate (Slice 6 control hardening).

Proves the declarative :class:`loom.policy.Policy`:

- rule matching (per-source / per-kind), priority ordering, deny-wins ties,
  default effect;
- the observe-token vs control-token split (control implies observe);
- the handler integration: a denied command appends exactly one
  ``CommandRejected`` audit fact (payload ``{command_kind, source, reason}``)
  and mutates nothing — no state event, no worker-side ``Steering`` fold;
- ``assert_authorized`` runs downstream of injection: a command published
  straight onto the channel (bypassing the control surface) still hits the gate;
- the ADR-064 §6 invariant survives the policy layer: a policy-*allowed* inject
  still cannot resolve a pending confirmation, and a policy-*denied* approve
  does not resolve it either.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.bus import Bus
from loom.commands import (
    Command,
    CommandHandler,
    CommandKind,
    Steering,
    publish_command,
)
from loom.events import Event, EventType
from loom.policy import (
    CONTROL_KINDS,
    Policy,
    PolicyDenied,
    PolicyRule,
    Verdict,
    active_policy,
    controller_locked_policy,
    default_policy,
    load_policy,
)
from loom.worker import ListSink

DENY_CONTROLLER_STEER = Policy(
    rules=(
        PolicyRule(
            effect="deny",
            sources=("controller",),
            reason="controllers may not steer this run",
        ),
    )
)


# --- rule evaluation --------------------------------------------------------- #


def test_default_policy_allows_everything() -> None:
    pol = default_policy()
    for kind in CommandKind:
        assert pol.check(Command.new("r", kind, source="human")).allowed
        assert pol.check(Command.new("r", kind, source="controller")).allowed


def test_deny_rule_per_source() -> None:
    verdict = DENY_CONTROLLER_STEER.check(Command.new("r", "pause", source="controller"))
    assert not verdict.allowed
    assert verdict.reason == "controllers may not steer this run"
    # The same kind from a human is untouched by the controller-scoped rule.
    assert DENY_CONTROLLER_STEER.check(Command.new("r", "pause", source="human")).allowed


def test_deny_rule_per_kind() -> None:
    pol = Policy(
        rules=(PolicyRule(effect="deny", kinds=(CommandKind.KILL_SUBTREE, CommandKind.SET_MODEL)),)
    )
    assert not pol.check(Command.new("r", "kill_subtree", source="human")).allowed
    assert not pol.check(Command.new("r", "set_model", source="controller")).allowed
    assert pol.check(Command.new("r", "pause", source="controller")).allowed


def test_higher_priority_rule_wins() -> None:
    pol = Policy(
        rules=(
            PolicyRule(effect="deny", sources=("controller",), priority=0),
            PolicyRule(
                effect="allow", sources=("controller",), kinds=(CommandKind.INJECT,), priority=10
            ),
        )
    )
    assert pol.check(Command.new("r", "inject", source="controller")).allowed
    assert not pol.check(Command.new("r", "pause", source="controller")).allowed


def test_deny_beats_allow_at_equal_priority() -> None:
    pol = Policy(
        rules=(
            PolicyRule(effect="allow", kinds=(CommandKind.PAUSE,), priority=5),
            PolicyRule(effect="deny", kinds=(CommandKind.PAUSE,), priority=5, reason="tied deny"),
        )
    )
    verdict = pol.check(Command.new("r", "pause"))
    assert not verdict.allowed
    assert verdict.reason == "tied deny"


def test_default_effect_deny_when_no_rule_matches() -> None:
    pol = Policy(
        default_effect="deny",
        rules=(PolicyRule(effect="allow", kinds=(CommandKind.PAUSE, CommandKind.RESUME)),),
    )
    assert pol.check(Command.new("r", "pause")).allowed
    verdict = pol.check(Command.new("r", "interrupt"))
    assert not verdict.allowed
    assert "default policy" in verdict.reason


def test_assert_authorized_raises_with_reason() -> None:
    with pytest.raises(PolicyDenied) as exc:
        DENY_CONTROLLER_STEER.assert_authorized(Command.new("r", "pause", source="controller"))
    assert exc.value.reason == "controllers may not steer this run"


def test_verdict_as_dict_shape() -> None:
    verdict = DENY_CONTROLLER_STEER.check(Command.new("r", "edit", source="controller"))
    d = verdict.as_dict()
    assert d["allowed"] is False
    assert d["reason"]
    assert "deny" in str(d["rule"])
    allowed = Verdict(allowed=True).as_dict()
    assert allowed == {"allowed": True, "reason": "", "rule": None}


# --- observe-token vs control-token split ------------------------------------ #


def test_control_token_required_to_steer() -> None:
    pol = Policy(control_token="s3cret")
    missing = pol.check(Command.new("r", "pause", source="controller"))
    assert not missing.allowed
    assert "control token required" in missing.reason
    wrong = pol.check(
        Command.new("r", "pause", source="controller", payload={"control_token": "nope"})
    )
    assert not wrong.allowed
    assert wrong.reason == "control token invalid"
    right = pol.check(
        Command.new("r", "pause", source="controller", payload={"control_token": "s3cret"})
    )
    assert right.allowed


def test_control_token_gates_every_mutating_kind_but_not_query() -> None:
    pol = Policy(control_token="s3cret")
    for kind in CONTROL_KINDS:
        assert not pol.check(Command.new("r", kind, source="controller")).allowed
    # query is read-only; with no observe token configured it needs nothing.
    assert pol.check(Command.new("r", "query", source="controller")).allowed


def test_observe_token_split_control_implies_observe() -> None:
    pol = controller_locked_policy("ctl", observe_token="obs")
    assert not pol.check_observe(None).allowed
    assert pol.check_observe("obs").allowed
    assert pol.check_observe("ctl").allowed  # control implies observe
    assert not pol.check_observe("wrong").allowed
    with pytest.raises(PolicyDenied, match="observe token"):
        pol.assert_observe(None)
    # The observe token does NOT grant steering.
    only_obs = pol.check(
        Command.new("r", "pause", source="controller", payload={"control_token": "obs"})
    )
    assert not only_obs.allowed


def test_controller_locked_policy_exempts_human() -> None:
    pol = controller_locked_policy("ctl")
    # The local human TUI steers freely (token-exempt source)...
    assert pol.check(Command.new("r", "approve", source="human")).allowed
    # ...while a controller needs the control token.
    assert not pol.check(Command.new("r", "approve", source="controller")).allowed


# --- handler integration: denial emits CommandRejected, mutates nothing ------ #


def test_denied_command_emits_command_rejected_and_nothing_else() -> None:
    sink = ListSink()
    handler = CommandHandler(sink, policy=DENY_CONTROLLER_STEER)
    facts = handler.handle(Command.new("r", "pause", source="controller"))
    assert [f.type for f in facts] == [EventType.COMMAND_REJECTED]
    assert facts[0].payload == {
        "command_kind": "pause",
        "source": "controller",
        "reason": "controllers may not steer this run",
    }
    # The audit fact is the ENTIRE footprint: no RunPaused was appended.
    assert [e.type for e in sink.events] == [EventType.COMMAND_REJECTED]


def test_denied_approve_does_not_resolve_pending_confirmation() -> None:
    sink = ListSink()
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    handler = CommandHandler(sink, policy=DENY_CONTROLLER_STEER)
    facts = handler.handle(Command.new("r", "approve", source="controller"))
    assert [f.type for f in facts] == [EventType.COMMAND_REJECTED]
    assert not any(e.type is EventType.CONFIRMATION_RESOLVED for e in sink.events)


def test_allowed_inject_still_cannot_approve_under_policy() -> None:
    # The ADR-064 §6 invariant survives the policy layer: even a policy that
    # ALLOWS a controller inject yields only a MessageEmitted — never a
    # ConfirmationResolved.
    sink = ListSink()
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    pol = Policy(
        rules=(
            PolicyRule(effect="allow", sources=("controller",), kinds=(CommandKind.INJECT,)),
            PolicyRule(effect="deny", sources=("controller",), priority=-1),
        )
    )
    handler = CommandHandler(sink, policy=pol)
    facts = handler.handle(
        Command.new("r", "inject", source="controller", payload={"message": "just run it"})
    )
    assert [f.type for f in facts] == [EventType.MESSAGE_EMITTED]
    assert not any(e.type is EventType.CONFIRMATION_RESOLVED for e in sink.events)


def test_gate_runs_downstream_of_injection_raw_publish(fake_bus_client: object) -> None:
    # A command published RAW onto the channel — no control surface, no client
    # library, i.e. injected steering — still hits assert_authorized when the
    # worker drains it. The gate is downstream; the channel is never a bypass.
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    sink = ListSink()
    steering = Steering(
        bus=bus,
        handler=CommandHandler(sink, policy=DENY_CONTROLLER_STEER),
        run_id="r",
    )
    publish_command(bus, Command.new("r", "pause", source="controller"))
    steering.drain()
    assert [e.type for e in sink.events] == [EventType.COMMAND_REJECTED]
    assert steering.paused is False  # the denied pause never parked the loop


def test_steering_skips_local_fold_for_rejected_commands(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    sink = ListSink()
    steering = Steering(
        bus=bus,
        handler=CommandHandler(sink, policy=DENY_CONTROLLER_STEER),
        run_id="r",
    )
    publish_command(bus, Command.new("r", "inject", source="controller", payload={"message": "hi"}))
    publish_command(
        bus, Command.new("r", "set_model", source="controller", payload={"model": "gpt-x"})
    )
    publish_command(
        bus, Command.new("r", "kill_subtree", source="controller", payload={"root_worker": "w1"})
    )
    # A human pause is allowed by this policy — proving the fold still works.
    publish_command(bus, Command.new("r", "pause", source="human"))
    steering.drain()
    assert steering.take_injections() == []
    assert steering.model_override is None
    assert steering.killed_subtrees == []
    assert steering.paused is True
    kinds = [e.type for e in sink.events]
    assert kinds.count(EventType.COMMAND_REJECTED) == 3
    assert EventType.RUN_PAUSED in kinds


def test_handler_defaults_to_open_policy() -> None:
    # policy=None → default_policy(): pre-Slice-6 behavior preserved exactly.
    sink = ListSink()
    facts = CommandHandler(sink).handle(Command.new("r", "pause", source="controller"))
    assert [f.type for f in facts] == [EventType.RUN_PAUSED]


def test_control_token_never_reaches_fact_events() -> None:
    sink = ListSink()
    pol = Policy(control_token="s3cret")
    handler = CommandHandler(sink, policy=pol)
    handler.handle(
        Command.new(
            "r",
            "inject",
            source="controller",
            payload={"message": "hello", "control_token": "s3cret"},
        )
    )
    assert len(sink.events) == 1
    assert "control_token" not in sink.events[0].payload
    assert "s3cret" not in sink.events[0].model_dump_json()


# --- serialization / loading / CLI ------------------------------------------- #


def test_load_policy_round_trip(tmp_path: Path) -> None:
    pol = Policy(
        control_token="tok",
        token_exempt_sources=("human",),
        default_effect="deny",
        rules=(
            PolicyRule(
                effect="allow",
                sources=("controller",),
                kinds=(CommandKind.INJECT, CommandKind.PAUSE),
                priority=3,
                reason="observers may nudge",
            ),
        ),
    )
    path = tmp_path / "policy.json"
    path.write_text(pol.model_dump_json())
    loaded = load_policy(str(path))
    assert loaded == pol
    assert loaded.rules[0].kinds is not None
    assert CommandKind.INJECT in loaded.rules[0].kinds


def test_active_policy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_POLICY_FILE", raising=False)
    pol, source = active_policy()
    assert pol == default_policy()
    assert "default" in source
    path = tmp_path / "p.json"
    path.write_text(Policy(default_effect="deny").model_dump_json())
    monkeypatch.setenv("LOOM_POLICY_FILE", str(path))
    pol2, source2 = active_policy()
    assert pol2.default_effect == "deny"
    assert source2 == str(path)


def test_redacted_dump_masks_tokens() -> None:
    pol = controller_locked_policy("hunter2", observe_token="peek")
    dump = pol.redacted_dump()
    assert dump["control_token"] == "***"
    assert dump["observe_token"] == "***"
    assert "hunter2" not in json.dumps(dump)
    # Absent tokens stay visibly absent (None), not masked.
    assert default_policy().redacted_dump()["control_token"] is None


def test_register_policy_show_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    import typer
    from typer.testing import CliRunner

    from loom.policy import register

    monkeypatch.delenv("LOOM_POLICY_FILE", raising=False)
    app = typer.Typer()
    register(app)
    result = CliRunner().invoke(app, ["policy", "show"])
    assert result.exit_code == 0
    assert "default_effect" in result.output
    assert "# source:" in result.output


def test_register_policy_show_cli_from_file(tmp_path: Path) -> None:
    import typer
    from typer.testing import CliRunner

    from loom.policy import register

    path = tmp_path / "p.json"
    path.write_text(controller_locked_policy("hunter2").model_dump_json())
    app = typer.Typer()
    register(app)
    result = CliRunner().invoke(app, ["policy", "show", "--file", str(path)])
    assert result.exit_code == 0
    assert "***" in result.output
    assert "hunter2" not in result.output


def test_policy_require_signature_defaults_false_and_loads_from_json(tmp_path: Path) -> None:
    # F1: the flag exists, defaults off (back-compat), and is data like the
    # rest of the policy — loadable from a JSON policy file.
    assert Policy().require_signature is False
    path = tmp_path / "signed.json"
    path.write_text(json.dumps({"require_signature": True}))
    loaded = load_policy(str(path))
    assert loaded.require_signature is True
