"""Control plane — command envelope, channel round-trip, handler policy.

The channel tests use fakeredis (in-process) plus an optional live-Valkey check.
The handler tests run fully offline over ``ListSink`` (which satisfies
``FactStore``), so the confirmation policy runs the same code path it runs
against Postgres.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.bus import Bus, command_stream_key, redis_url
from loom.commands import (
    Command,
    CommandHandler,
    CommandKind,
    Steering,
    drain_commands,
    publish_command,
)
from loom.events import Event, EventType
from loom.policy import Policy
from loom.signing import Signer, TrustStore, load_or_create_signer, sign_command
from loom.worker import ListSink


def test_command_stream_key() -> None:
    assert command_stream_key("r1") == "loom:commands:r1"


def test_command_new_defaults() -> None:
    cmd = Command.new("r1", "pause")
    assert cmd.kind is CommandKind.PAUSE
    assert cmd.source == "human"
    assert cmd.priority == 0
    assert cmd.id
    assert cmd.ts is not None
    # Frozen: a command is an immutable request.
    with pytest.raises(Exception):  # noqa: B017,PT011 - pydantic frozen error
        cmd.kind = CommandKind.RESUME  # type: ignore[misc]


def test_command_round_trip_publish_drain(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    publish_command(bus, Command.new("r1", "pause", source="human"))
    publish_command(bus, Command.new("r1", "inject", payload={"message": "hi"}))
    got = drain_commands(bus, "r1")
    assert [c.kind for _sid, c in got] == [CommandKind.PAUSE, CommandKind.INJECT]
    assert got[1][1].payload["message"] == "hi"


def test_drain_advances_cursor(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    publish_command(bus, Command.new("r1", "pause"))
    first = drain_commands(bus, "r1")
    assert len(first) == 1
    cursor = first[0][0]
    # Nothing new after the cursor yet.
    assert drain_commands(bus, "r1", since=cursor) == []
    publish_command(bus, Command.new("r1", "resume"))
    nxt = drain_commands(bus, "r1", since=cursor)
    assert [c.kind for _sid, c in nxt] == [CommandKind.RESUME]


def test_drain_scoped_per_run(fake_bus_client: object) -> None:
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    publish_command(bus, Command.new("r1", "pause"))
    publish_command(bus, Command.new("r2", "resume"))
    assert [c.kind for _s, c in drain_commands(bus, "r1")] == [CommandKind.PAUSE]
    assert [c.kind for _s, c in drain_commands(bus, "r2")] == [CommandKind.RESUME]


# --- handler: command → fact event ------------------------------------------ #


def test_handler_pause_appends_run_paused() -> None:
    sink = ListSink()
    facts = CommandHandler(sink).handle(Command.new("r", "pause", payload={"reason": "look"}))
    assert [f.type for f in facts] == [EventType.RUN_PAUSED]
    assert facts[0].source == "human"
    assert facts[0].payload["reason"] == "look"


def test_handler_resume_appends_run_resumed() -> None:
    sink = ListSink()
    facts = CommandHandler(sink).handle(Command.new("r", "resume"))
    assert [f.type for f in facts] == [EventType.RUN_RESUMED]


def test_handler_inject_appends_message_attributed_to_source() -> None:
    sink = ListSink()
    facts = CommandHandler(sink).handle(
        Command.new("r", "inject", source="controller", payload={"message": "redirect"})
    )
    assert [f.type for f in facts] == [EventType.MESSAGE_EMITTED]
    assert facts[0].source == "controller"
    assert facts[0].payload == {"role": "user", "text": "redirect"}


def test_handler_interrupt_appends_run_errored() -> None:
    sink = ListSink()
    facts = CommandHandler(sink).handle(Command.new("r", "interrupt"))
    assert [f.type for f in facts] == [EventType.RUN_ERRORED]
    assert facts[0].payload["error"] == "interrupted"


def test_handler_query_appends_nothing() -> None:
    sink = ListSink()
    assert CommandHandler(sink).handle(Command.new("r", "query")) == []
    assert sink.events == []


def test_handler_approve_noop_without_pending_confirmation() -> None:
    # No ConfirmationRequested in the log → approve resolves nothing.
    sink = ListSink()
    assert CommandHandler(sink).handle(Command.new("r", "approve")) == []
    assert sink.events == []


def test_handler_approve_resolves_pending_confirmation() -> None:
    sink = ListSink()
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    facts = CommandHandler(sink).handle(Command.new("r", "approve"))
    assert [f.type for f in facts] == [EventType.CONFIRMATION_RESOLVED]
    assert facts[0].payload["approved"] is True


def test_handler_deny_resolves_pending_confirmation() -> None:
    sink = ListSink()
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    facts = CommandHandler(sink).handle(Command.new("r", "deny"))
    assert facts[0].payload["approved"] is False


def test_handler_approve_noop_after_already_resolved() -> None:
    sink = ListSink()
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    sink.append_event(Event.new("r", EventType.CONFIRMATION_RESOLVED, "human", {"approved": True}))
    # A second approve has nothing pending to resolve.
    assert CommandHandler(sink).handle(Command.new("r", "approve")) == []


# --- Slice-6 steering kinds: edit / set_model / kill_subtree ----------------- #


def test_handler_edit_appends_action_edited() -> None:
    sink = ListSink()
    facts = CommandHandler(sink).handle(
        Command.new(
            "r",
            "edit",
            source="controller",
            payload={"name": "shell_exec", "args": {"command": "echo safe"}},
        )
    )
    assert [f.type for f in facts] == [EventType.ACTION_EDITED]
    assert facts[0].source == "controller"
    assert facts[0].payload == {
        "name": "shell_exec",
        "args": {"command": "echo safe"},
        "source": "controller",
    }


def test_handler_edit_accepts_action_alias_and_requires_name() -> None:
    sink = ListSink()
    handler = CommandHandler(sink)
    # `action` is accepted as an alias for `name`.
    facts = handler.handle(Command.new("r", "edit", payload={"action": "fs_write"}))
    assert facts[0].payload["name"] == "fs_write"
    assert facts[0].payload["args"] == {}
    # An edit with no target action changes nothing — no fact.
    assert handler.handle(Command.new("r", "edit", payload={"args": {"x": 1}})) == []


def test_handler_set_model_appends_model_changed_and_tracks_old_model() -> None:
    sink = ListSink()
    handler = CommandHandler(sink)
    first = handler.handle(Command.new("r", "set_model", payload={"model": "qwen3.5-9b"}))
    assert [f.type for f in first] == [EventType.MODEL_CHANGED]
    # The log doesn't know the spec's initial model → old_model is "".
    assert first[0].payload == {"old_model": "", "new_model": "qwen3.5-9b", "source": "human"}
    second = handler.handle(
        Command.new("r", "set_model", source="controller", payload={"model": "gpt-oss-20b"})
    )
    assert second[0].payload["old_model"] == "qwen3.5-9b"
    assert second[0].payload["new_model"] == "gpt-oss-20b"
    assert second[0].source == "controller"


def test_handler_set_model_requires_model() -> None:
    sink = ListSink()
    assert CommandHandler(sink).handle(Command.new("r", "set_model")) == []
    assert sink.events == []


def test_handler_kill_subtree_appends_subtree_killed() -> None:
    sink = ListSink()
    facts = CommandHandler(sink).handle(
        Command.new("r", "kill_subtree", source="controller", payload={"root_worker": "w1"})
    )
    assert [f.type for f in facts] == [EventType.SUBTREE_KILLED]
    assert facts[0].payload == {"root_worker": "w1", "source": "controller"}


def test_handler_kill_subtree_requires_root() -> None:
    sink = ListSink()
    assert CommandHandler(sink).handle(Command.new("r", "kill_subtree")) == []
    assert sink.events == []


def test_new_kinds_never_resolve_a_pending_confirmation() -> None:
    # The inject-can't-approve invariant extends to every new kind: none of them
    # writes a ConfirmationResolved.
    sink = ListSink()
    sink.append_event(Event.new("r", EventType.CONFIRMATION_REQUESTED, "worker:w", {"prompt": "?"}))
    handler = CommandHandler(sink)
    handler.handle(Command.new("r", "edit", payload={"name": "shell_exec"}))
    handler.handle(Command.new("r", "set_model", payload={"model": "m2"}))
    handler.handle(Command.new("r", "kill_subtree", payload={"root_worker": "w1"}))
    assert not any(e.type is EventType.CONFIRMATION_RESOLVED for e in sink.events)


# --- Steering folds the new kinds into worker-consumable state --------------- #


def _drained_steering(fake_bus_client: object, *cmds: Command) -> Steering:
    from loom.bus import Bus

    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    sink = ListSink()
    steering = Steering(bus=bus, handler=CommandHandler(sink), run_id="r")
    for cmd in cmds:
        publish_command(bus, cmd)
    steering.drain()
    return steering


def test_steering_take_edits(fake_bus_client: object) -> None:
    steering = _drained_steering(
        fake_bus_client,
        Command.new(
            "r", "edit", source="controller", payload={"name": "fs_write", "args": {"path": "x"}}
        ),
    )
    assert steering.take_edits() == [("controller", "fs_write", {"path": "x"})]
    assert steering.take_edits() == []  # drained


def test_steering_model_override(fake_bus_client: object) -> None:
    steering = _drained_steering(
        fake_bus_client,
        Command.new("r", "set_model", payload={"model": "a"}),
        Command.new("r", "set_model", payload={"model": "b"}),
    )
    assert steering.model_override == "b"  # last swap wins


def test_steering_kill_subtree_prefix_match(fake_bus_client: object) -> None:
    steering = _drained_steering(
        fake_bus_client,
        Command.new("r", "kill_subtree", payload={"root_worker": "w1"}),
    )
    assert steering.killed_subtrees == ["w1"]
    assert steering.is_subtree_killed("w1")
    assert steering.is_subtree_killed("w1/child")
    assert not steering.is_subtree_killed("w10")  # no sibling false-positive
    assert not steering.is_subtree_killed("w2")


# --- wave-5 F1: the signature is the trust anchor at the handler ------------- #


def _trusted_pair(tmp_path: Path) -> tuple[Signer, TrustStore]:
    """An operator signer plus a trust store that authorizes it (tmp-dir only)."""
    signer = load_or_create_signer("operator", key_dir=tmp_path / "keys")
    trust = TrustStore(path=tmp_path / "trust")
    trust.add("operator", signer.public_key)
    return signer, trust


def _signed(cmd: Command, signer: Signer) -> Command:
    return cmd.signed(signer.name, sign_command(cmd, signer))


def test_handler_require_signature_rejects_unsigned(tmp_path: Path) -> None:
    _signer, trust = _trusted_pair(tmp_path)
    sink = ListSink()
    handler = CommandHandler(sink, policy=Policy(require_signature=True), trust_store=trust)
    facts = handler.handle(Command.new("r", "pause"))
    assert [f.type for f in facts] == [EventType.COMMAND_REJECTED]
    assert facts[0].payload["reason"] == "signature required: unsigned"
    # The audit fact is the command's ENTIRE footprint: no derived fact landed.
    assert [e.type for e in sink.events] == [EventType.COMMAND_REJECTED]


def test_handler_require_signature_accepts_trusted_signature(tmp_path: Path) -> None:
    signer, trust = _trusted_pair(tmp_path)
    sink = ListSink()
    handler = CommandHandler(sink, policy=Policy(require_signature=True), trust_store=trust)
    cmd = _signed(Command.new("r", "pause", payload={"reason": "signed"}), signer)
    facts = handler.handle(cmd)
    assert [f.type for f in facts] == [EventType.RUN_PAUSED]
    assert facts[0].payload["reason"] == "signed"


def test_handler_require_signature_rejects_unknown_signer(tmp_path: Path) -> None:
    _signer, trust = _trusted_pair(tmp_path)
    stranger = load_or_create_signer("stranger", key_dir=tmp_path / "keys")
    sink = ListSink()
    handler = CommandHandler(sink, policy=Policy(require_signature=True), trust_store=trust)
    facts = handler.handle(_signed(Command.new("r", "pause"), stranger))
    assert [f.type for f in facts] == [EventType.COMMAND_REJECTED]
    assert "unknown signer" in facts[0].payload["reason"]
    assert not any(e.type is EventType.RUN_PAUSED for e in sink.events)


def test_handler_require_signature_rejects_tampered_command(tmp_path: Path) -> None:
    signer, trust = _trusted_pair(tmp_path)
    sink = ListSink()
    handler = CommandHandler(sink, policy=Policy(require_signature=True), trust_store=trust)
    signed = _signed(Command.new("r", "inject", payload={"message": "benign"}), signer)
    tampered = signed.model_copy(update={"payload": {"message": "attacker-modified"}})
    facts = handler.handle(tampered)
    assert [f.type for f in facts] == [EventType.COMMAND_REJECTED]
    assert "bad signature" in facts[0].payload["reason"]


def test_handler_require_signature_without_trust_store_fails_closed() -> None:
    # A signature-required run with no trust store can verify nothing → deny all.
    sink = ListSink()
    handler = CommandHandler(sink, policy=Policy(require_signature=True))
    facts = handler.handle(Command.new("r", "pause"))
    assert [f.type for f in facts] == [EventType.COMMAND_REJECTED]
    assert "no trust store configured" in facts[0].payload["reason"]


def test_handler_default_still_accepts_unsigned_commands() -> None:
    # require_signature defaults False: the historical unsigned loopback flow
    # is byte-for-byte unchanged (no trust store, no signature check).
    sink = ListSink()
    facts = CommandHandler(sink).handle(Command.new("r", "pause"))
    assert [f.type for f in facts] == [EventType.RUN_PAUSED]


def test_steering_for_run_enforces_signature_at_the_drain(
    fake_bus_client: object, tmp_path: Path
) -> None:
    # THE F1 scenario, end to end through the real drain → handler path: an
    # unsigned command dropped straight onto loom:commands:<run_id> (what a raw
    # XADD amounts to) is rejected at the handler and never folds worker-side;
    # a validly signed command through the same channel steers normally.
    signer, trust = _trusted_pair(tmp_path)
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    sink = ListSink()
    steering = Steering.for_run(
        bus, sink, "r", policy=Policy(require_signature=True), trust_store=trust
    )
    publish_command(bus, Command.new("r", "pause"))  # unsigned — the forged XADD
    steering.drain()
    assert steering.paused is False  # no worker-side fold
    assert [e.type for e in sink.events] == [EventType.COMMAND_REJECTED]
    assert sink.events[0].payload["reason"] == "signature required: unsigned"

    publish_command(bus, Command.new("r", "pause"), signer=signer)  # signed + trusted
    steering.drain()
    assert steering.paused is True
    assert sink.events[-1].type is EventType.RUN_PAUSED


# --- live Valkey (skip-if-unavailable) -------------------------------------- #


def _live_bus_or_skip() -> Bus:
    bus = Bus()
    if not bus.enabled:
        pytest.skip(f"live Valkey not reachable at {redis_url()}; skipping live command test")
    return bus


def test_live_valkey_command_round_trip() -> None:
    bus = _live_bus_or_skip()
    from ulid import ULID

    run = f"cmdtest-{ULID()}"
    publish_command(bus, Command.new(run, "pause", source="human"))
    got = drain_commands(bus, run)
    assert [c.kind for _sid, c in got] == [CommandKind.PAUSE]
