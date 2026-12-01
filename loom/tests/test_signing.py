"""Ed25519 command signing — keys, canonicalization, verify, trust store.

Fully offline. All key material lives under pytest tmp dirs — the real
``~/.config/loom`` is never touched (and ``LOOM_CONFIG_DIR`` is pointed away
defensively for anything that resolves defaults).
"""

from __future__ import annotations

import base64
import stat
from pathlib import Path

import pytest

from loom.commands import Command, verify_incoming
from loom.signing import (
    Signer,
    TrustStore,
    load_or_create_signer,
    sign_command,
    signing_payload,
    verify_command,
)


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_CONFIG_DIR", str(tmp_path / "loom-config"))


@pytest.fixture
def key_dir(tmp_path: Path) -> Path:
    return tmp_path / "keys"


@pytest.fixture
def trust(tmp_path: Path) -> TrustStore:
    return TrustStore(path=tmp_path / "authorized_signers")


@pytest.fixture
def signer(key_dir: Path) -> Signer:
    return load_or_create_signer("operator", key_dir=key_dir)


def _cmd(payload: dict[str, object] | None = None) -> Command:
    return Command.new("r-sign", "pause", source="controller", payload=dict(payload or {}))


# --------------------------------------------------------------------------- #
# Key management
# --------------------------------------------------------------------------- #


def test_load_or_create_persists_and_reloads(key_dir: Path) -> None:
    first = load_or_create_signer("operator", key_dir=key_dir)
    again = load_or_create_signer("operator", key_dir=key_dir)
    assert first.public_key_hex == again.public_key_hex
    assert (key_dir / "operator.ed25519").is_file()
    assert (key_dir / "operator.ed25519.pub").read_text().strip() == first.public_key_hex


def test_keyfile_perms_are_0600_and_dir_0700(key_dir: Path) -> None:
    load_or_create_signer("operator", key_dir=key_dir)
    assert stat.S_IMODE((key_dir / "operator.ed25519").stat().st_mode) == 0o600
    assert stat.S_IMODE(key_dir.stat().st_mode) == 0o700


def test_loose_keyfile_perms_refused(key_dir: Path) -> None:
    load_or_create_signer("operator", key_dir=key_dir)
    (key_dir / "operator.ed25519").chmod(0o644)
    with pytest.raises(PermissionError, match="0644"):
        load_or_create_signer("operator", key_dir=key_dir)


def test_distinct_names_get_distinct_keys(key_dir: Path) -> None:
    a = load_or_create_signer("alpha", key_dir=key_dir)
    b = load_or_create_signer("beta", key_dir=key_dir)
    assert a.public_key_hex != b.public_key_hex


def test_signer_name_traversal_rejected(key_dir: Path) -> None:
    for bad in ("../evil", "a/b", "", ".hidden", "..", "a b"):
        with pytest.raises(ValueError, match="invalid signer name"):
            load_or_create_signer(bad, key_dir=key_dir)


def test_signer_repr_hides_key_material(signer: Signer) -> None:
    priv_hex = signer._key.private_bytes_raw().hex()
    assert priv_hex not in repr(signer)
    assert priv_hex not in str(signer)


# --------------------------------------------------------------------------- #
# Sign / verify round trip
# --------------------------------------------------------------------------- #


def test_sign_verify_round_trip(signer: Signer) -> None:
    cmd = _cmd({"reason": "ops"})
    sig = sign_command(cmd, signer)
    assert verify_command(cmd, sig, signer.public_key)
    # hex and raw-bytes public key forms verify identically
    assert verify_command(cmd, sig, signer.public_key_hex)
    assert verify_command(cmd, sig, bytes.fromhex(signer.public_key_hex))


def test_signature_survives_json_wire_round_trip(signer: Signer) -> None:
    # publish → drain serializes via model_dump_json; the reconstructed command
    # must canonicalize to the same bytes or remote verification is impossible.
    cmd = _cmd({"message": "hello", "n": 3})
    sig = sign_command(cmd, signer)
    wired = Command.model_validate_json(cmd.signed(signer.name, sig).model_dump_json())
    assert wired.signature == sig
    assert signing_payload(wired) == signing_payload(cmd)
    assert verify_command(wired, sig, signer.public_key)


def test_tampered_command_fails_verify(signer: Signer) -> None:
    cmd = _cmd({"message": "hi"})
    sig = sign_command(cmd, signer)
    tampered_payload = cmd.model_copy(update={"payload": {"message": "rm -rf /"}})
    tampered_kind = cmd.model_copy(update={"kind": "interrupt"})
    tampered_run = cmd.model_copy(update={"run_id": "other-run"})
    tampered_source = cmd.model_copy(update={"source": "human"})
    tampered_priority = cmd.model_copy(update={"priority": 99})
    for mutated in (
        tampered_payload,
        tampered_kind,
        tampered_run,
        tampered_source,
        tampered_priority,
    ):
        assert not verify_command(mutated, sig, signer.public_key)


def test_wrong_signer_pubkey_fails(key_dir: Path, signer: Signer) -> None:
    other = load_or_create_signer("other", key_dir=key_dir)
    cmd = _cmd()
    sig = sign_command(cmd, signer)
    assert not verify_command(cmd, sig, other.public_key)


def test_malformed_signature_and_key_return_false(signer: Signer) -> None:
    cmd = _cmd()
    assert not verify_command(cmd, "not-base64!!!", signer.public_key)
    assert not verify_command(cmd, base64.b64encode(b"short").decode(), signer.public_key)
    good = sign_command(cmd, signer)
    assert not verify_command(cmd, good, "deadbeef")  # not a 32-byte key


def test_canonicalization_is_payload_order_independent(signer: Signer) -> None:
    base = _cmd()
    a = base.model_copy(update={"payload": {"b": 2, "a": 1, "nested": {"y": 2, "x": 1}}})
    b = base.model_copy(update={"payload": {"nested": {"x": 1, "y": 2}, "a": 1, "b": 2}})
    assert signing_payload(a) == signing_payload(b)
    # Ed25519 is deterministic: identical canonical bytes → identical signature.
    assert sign_command(a, signer) == sign_command(b, signer)


def test_signature_excludes_signer_envelope_fields(signer: Signer) -> None:
    cmd = _cmd({"k": "v"})
    sig = sign_command(cmd, signer)
    # Attaching the signature must not change what the signature covers.
    assert signing_payload(cmd.signed(signer.name, sig)) == signing_payload(cmd)
    assert verify_command(cmd.signed(signer.name, sig), sig, signer.public_key)


# --------------------------------------------------------------------------- #
# Trust store
# --------------------------------------------------------------------------- #


def test_trust_store_add_authorize_verify(trust: TrustStore, signer: Signer) -> None:
    assert not trust.is_authorized("operator")
    trust.add("operator", signer.public_key)
    assert trust.is_authorized("operator")
    assert trust.names() == ["operator"]
    cmd = _cmd()
    sig = sign_command(cmd, signer)
    assert trust.verify(cmd, sig, "operator")


def test_trust_store_unknown_signer_false_never_raises(trust: TrustStore, signer: Signer) -> None:
    cmd = _cmd()
    sig = sign_command(cmd, signer)
    assert trust.verify(cmd, sig, "nobody") is False
    assert trust.verify(cmd, sig, "../../etc/passwd") is False  # traversal → False, not IO
    assert trust.is_authorized("../../etc/passwd") is False
    assert trust.get("nobody") is None


def test_trust_store_wrong_key_on_file_fails(
    trust: TrustStore, key_dir: Path, signer: Signer
) -> None:
    other = load_or_create_signer("other", key_dir=key_dir)
    trust.add("operator", other.public_key)  # operator's slot holds the wrong key
    cmd = _cmd()
    assert not trust.verify(cmd, sign_command(cmd, signer), "operator")


def test_trust_store_remove_revokes(trust: TrustStore, signer: Signer) -> None:
    trust.add("operator", signer.public_key)
    assert trust.remove("operator") is True
    assert not trust.is_authorized("operator")
    assert trust.remove("operator") is False


# --------------------------------------------------------------------------- #
# Command integration — signed(), publish path, verify_incoming gate
# --------------------------------------------------------------------------- #


def test_command_signed_copy_and_defaults(signer: Signer) -> None:
    cmd = _cmd()
    assert cmd.signer is None
    assert cmd.signature is None
    sig = sign_command(cmd, signer)
    signed = cmd.signed(signer.name, sig)
    assert (signed.signer, signed.signature) == ("operator", sig)
    assert cmd.signer is None  # original untouched (frozen model, copy semantics)


def test_verify_incoming_gate(trust: TrustStore, key_dir: Path, signer: Signer) -> None:
    trust.add("operator", signer.public_key)
    cmd = _cmd({"message": "steer"})

    ok, reason = verify_incoming(cmd, trust)
    assert (ok, reason) == (False, "unsigned")

    signed = cmd.signed(signer.name, sign_command(cmd, signer))
    assert verify_incoming(signed, trust) == (True, "verified")

    stranger = load_or_create_signer("stranger", key_dir=key_dir)
    from_stranger = cmd.signed("stranger", sign_command(cmd, stranger))
    ok, reason = verify_incoming(from_stranger, trust)
    assert ok is False
    assert "unknown signer" in reason

    forged = cmd.signed("operator", sign_command(cmd, stranger))
    ok, reason = verify_incoming(forged, trust)
    assert ok is False
    assert "bad signature" in reason


def test_publish_command_optional_signing(
    fake_bus_client: object, trust: TrustStore, signer: Signer
) -> None:
    from loom.bus import Bus
    from loom.commands import drain_commands, publish_command

    trust.add("operator", signer.public_key)
    bus = Bus(client=fake_bus_client)  # type: ignore[arg-type]
    publish_command(bus, Command.new("r-pub", "pause"))  # unsigned: today's path
    publish_command(bus, Command.new("r-pub", "resume"), signer=signer)
    (_, plain), (_, signed) = drain_commands(bus, "r-pub")
    assert (plain.signer, plain.signature) == (None, None)
    assert verify_incoming(plain, trust) == (False, "unsigned")
    assert signed.signer == "operator"
    assert verify_incoming(signed, trust) == (True, "verified")
