"""The remote transport — mTLS + identity + replay + journaled signed steering.

Everything runs on **127.0.0.1 with throwaway certs minted into pytest tmp
dirs** — no real interface is ever bound, no tailnet server is started. The
mTLS tests drive a real remote-mode :class:`~loom.web.DashboardServer` over
httpx with real client certificates, exercising every layer of the chain:

- transport: no cert / wrong-CA cert never completes the handshake;
- identity: unknown CN → 403; observe role reads but cannot steer (403);
- authenticity: unsigned / tampered / unknown-signer commands → 401;
- freshness: replayed command id and stale/future ``ts`` → 409;
- audit: the journal row lands BEFORE publish, and denials are journaled too;
- authorization is untouched: the accepted command is a plain publish on
  ``loom:commands:<run_id>`` — no event is ever written by the server.

Bind safety (`resolve_bind_host`) is pure logic — tested with the tailnet
probe monkeypatched, asserting the hard rail: never ``0.0.0.0``, raise when
no tailnet and no explicit host. Postgres-backed pieces ride the shared
``store`` fixture (skip cleanly when the local ``loom`` db is unreachable).
"""

from __future__ import annotations

import ssl
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

import loom.remote as remote_mod
from loom.bus import Bus, command_stream_key
from loom.command_journal import ensure_schema, journal
from loom.commands import Command
from loom.control_server import ControlSurface
from loom.remote import (
    ClientRegistry,
    PKIPaths,
    RemoteAuth,
    ReplayGuard,
    client_ssl_context,
    generate_ca,
    generate_cert,
    resolve_bind_host,
    server_ssl_context,
)
from loom.signing import Signer, TrustStore, load_or_create_signer, sign_command
from loom.store import EventStore
from loom.web import DashboardServer

#: A DSN nothing listens on — used to prove fail-closed paths without Postgres.
_DEAD_DSN = "postgresql://127.0.0.1:1/loom"


@pytest.fixture
def bus(fake_bus_client: object) -> Bus:
    return Bus(client=fake_bus_client)  # type: ignore[arg-type]


@pytest.fixture
def signer(tmp_path: Path) -> Signer:
    return load_or_create_signer("operator", key_dir=tmp_path / "keys")


@pytest.fixture
def trust(tmp_path: Path, signer: Signer) -> TrustStore:
    ts = TrustStore(path=tmp_path / "trust")
    ts.add("operator", signer.public_key)
    return ts


@dataclass
class _PKI:
    """One CA and the leaf certs the mTLS tests need, all under tmp."""

    ca: PKIPaths
    server: PKIPaths  # CN 127.0.0.1 (serverAuth)
    control: PKIPaths  # CN alice → role control
    observe: PKIPaths  # CN bob → role observe
    stranger: PKIPaths  # CN mallory — valid CA, but NOT in the registry


@pytest.fixture
def pki(tmp_path: Path) -> _PKI:
    ca = generate_ca(tmp_path / "pki")
    return _PKI(
        ca=ca,
        server=generate_cert(ca, "127.0.0.1", is_client=False),
        control=generate_cert(ca, "alice"),
        observe=generate_cert(ca, "bob"),
        stranger=generate_cert(ca, "mallory"),
    )


@pytest.fixture
def remote_auth(tmp_path: Path, trust: TrustStore) -> RemoteAuth:
    registry = ClientRegistry(path=tmp_path / "clients")
    registry.authorize("alice", "control")
    registry.authorize("bob", "observe")
    return RemoteAuth(registry=registry, trust_store=trust, replay_guard=ReplayGuard())


@pytest.fixture
def remote_server(
    store: EventStore, bus: Bus, pki: _PKI, remote_auth: RemoteAuth
) -> Iterator[DashboardServer]:
    """A serving remote-mode DashboardServer on 127.0.0.1 with tmp certs."""
    ensure_schema(dsn=store.dsn)
    wired = EventStore(dsn=store.dsn, bus=bus)
    srv = DashboardServer(
        host="127.0.0.1",
        port=0,
        store=wired,
        bus=bus,
        ssl_context=server_ssl_context(pki.server.cert, pki.server.key, pki.ca.cert),
        remote=remote_auth,
    )
    srv.start_background()
    try:
        yield srv
    finally:
        srv.shutdown()
        with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM command_journal WHERE run_id LIKE 'test-%'")
            cur.execute("DELETE FROM events WHERE run_id LIKE 'test-%'")


def _https(srv: DashboardServer, leaf: PKIPaths | None, ca_cert: Path) -> httpx.Client:
    """An httpx client presenting ``leaf`` (or no cert) and pinning ``ca_cert``."""
    if leaf is None:
        ctx = client_ssl_context(None, None, ca_cert)
    else:
        ctx = client_ssl_context(leaf.cert, leaf.key, ca_cert)
    host, port = srv.address
    return httpx.Client(verify=ctx, base_url=f"https://{host}:{port}", timeout=10.0)


def _signed_body(run_id: str, signer: Signer, kind: str = "pause") -> dict[str, Any]:
    """A full signed Command envelope, as a remote controller would POST it."""
    cmd = Command.new(run_id, kind, source="controller", payload={"reason": "remote"})
    signed = cmd.signed(signer.name, sign_command(cmd, signer))
    return signed.model_dump(mode="json")


def _bus_commands(bus: Bus, run_id: str) -> list[Command]:
    return [
        Command.model_validate_json(raw)
        for _sid, raw in bus.read_raw_since(command_stream_key(run_id))
    ]


# --------------------------------------------------------------------------- #
# Dev PKI
# --------------------------------------------------------------------------- #


def test_generate_ca_and_cert_produce_usable_pems(tmp_path: Path) -> None:
    ca = generate_ca(tmp_path / "pki")
    assert ca.cert.is_file()
    assert ca.key.is_file()
    assert stat.S_IMODE(ca.key.stat().st_mode) == 0o600
    ca_cert = x509.load_pem_x509_certificate(ca.cert.read_bytes())
    bc = ca_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert bc.ca is True

    client = generate_cert(ca, "alice")
    client_cert = x509.load_pem_x509_certificate(client.cert.read_bytes())
    cn = client_cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert cn == "alice"
    eku = client_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.CLIENT_AUTH in eku
    assert stat.S_IMODE(client.key.stat().st_mode) == 0o600

    server = generate_cert(ca, "127.0.0.1", is_client=False)
    server_cert = x509.load_pem_x509_certificate(server.cert.read_bytes())
    eku_s = server_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku_s
    # A leaf is chain-verifiable against its CA (what OpenSSL does in the handshake).
    server_cert.verify_directly_issued_by(ca_cert)


def test_generate_refuses_to_clobber_keys_and_bad_cns(tmp_path: Path) -> None:
    ca = generate_ca(tmp_path / "pki")
    with pytest.raises(FileExistsError):
        generate_ca(tmp_path / "pki")
    generate_cert(ca, "alice")
    with pytest.raises(FileExistsError):
        generate_cert(ca, "alice")
    with pytest.raises(ValueError, match="invalid common name"):
        generate_cert(ca, "../etc/passwd")


def test_server_ssl_context_requires_client_certs(pki: _PKI) -> None:
    ctx = server_ssl_context(pki.server.cert, pki.server.key, pki.ca.cert)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is False
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3


# --------------------------------------------------------------------------- #
# ClientRegistry — identity → role
# --------------------------------------------------------------------------- #


def test_client_registry_round_trip_and_denials(tmp_path: Path) -> None:
    reg = ClientRegistry(path=tmp_path / "clients")
    assert reg.role_for("alice") is None  # empty registry: everyone denied
    reg.authorize("alice", "control")
    reg.authorize("bob", "observe")
    assert reg.role_for("alice") == "control"
    assert reg.role_for("bob") == "observe"
    assert reg.names() == ["alice", "bob"]
    assert reg.revoke("alice") is True
    assert reg.role_for("alice") is None
    assert reg.revoke("alice") is False


def test_client_registry_rejects_bad_roles_and_hostile_cns(tmp_path: Path) -> None:
    reg = ClientRegistry(path=tmp_path / "clients")
    with pytest.raises(ValueError, match="unknown role"):
        reg.authorize("alice", "root")  # type: ignore[arg-type]
    # A hostile CN can never traverse out of the registry dir — denied, no raise.
    assert reg.role_for("../../etc/passwd") is None
    assert reg.role_for("") is None
    # A garbage role file body is denied, not trusted.
    reg.authorize("carol", "observe")
    (tmp_path / "clients" / "carol.role").write_text("superuser\n")
    assert reg.role_for("carol") is None


# --------------------------------------------------------------------------- #
# Bind safety — the no-0.0.0.0 hard rail
# --------------------------------------------------------------------------- #


def test_resolve_bind_host_explicit_passthrough() -> None:
    assert resolve_bind_host("127.0.0.1") == "127.0.0.1"
    assert resolve_bind_host("100.99.1.2") == "100.99.1.2"


@pytest.mark.parametrize("bad", ["0.0.0.0", "::", "0:0:0:0:0:0:0:0", "", "   "])
def test_resolve_bind_host_refuses_unspecified(bad: str) -> None:
    with pytest.raises(ValueError, match=r"refus|empty"):
        resolve_bind_host(bad)


def test_resolve_bind_host_uses_tailnet_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_mod, "_tailnet_ip", lambda: "100.64.0.7")
    assert resolve_bind_host() == "100.64.0.7"


def test_resolve_bind_host_raises_without_tailnet(monkeypatch: pytest.MonkeyPatch) -> None:
    # THE rail: no tailnet + no explicit host = refuse to serve, never 0.0.0.0.
    monkeypatch.setattr(remote_mod, "_tailnet_ip", lambda: None)
    with pytest.raises(RuntimeError, match=r"never defaulting to 0\.0\.0\.0"):
        resolve_bind_host()
    with pytest.raises(RuntimeError):
        resolve_bind_host(None)


def test_tailnet_ip_validates_cgnat_range(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs: dict[tuple[str, ...], str] = {("tailscale", "ip", "-4"): "100.99.1.2\n"}
    monkeypatch.setattr(remote_mod, "_cmd_output", lambda argv: outputs.get(argv, ""))
    assert remote_mod._tailnet_ip() == "100.99.1.2"

    # A lying tool answering a public IP is ignored; the `ip addr` fallback
    # only accepts CGNAT-range addresses too.
    outputs = {
        ("tailscale", "ip", "-4"): "8.8.8.8\n",
        ("ip", "-4", "-o", "addr", "show"): (
            "1: lo    inet 127.0.0.1/8 scope host lo\n"
            "3: tailscale0    inet 100.72.3.4/32 scope global tailscale0\n"
        ),
    }
    assert remote_mod._tailnet_ip() == "100.72.3.4"

    outputs = {("ip", "-4", "-o", "addr", "show"): "1: lo    inet 127.0.0.1/8 scope host lo\n"}
    assert remote_mod._tailnet_ip() is None


# --------------------------------------------------------------------------- #
# ReplayGuard — freshness + uniqueness
# --------------------------------------------------------------------------- #


def _cmd_at(run_id: str, *, offset_s: float = 0.0) -> Command:
    cmd = Command.new(run_id, "pause", source="controller")
    if offset_s:
        return cmd.model_copy(update={"ts": datetime.now(UTC) + timedelta(seconds=offset_s)})
    return cmd


def test_replay_guard_accepts_fresh_and_rejects_duplicates() -> None:
    guard = ReplayGuard(freshness_s=120.0)
    cmd = _cmd_at("r1")
    assert guard.check(cmd) == (True, "fresh")
    ok, reason = guard.check(cmd)
    assert ok is False
    assert "replayed command id" in reason
    # A different command is unaffected.
    assert guard.check(_cmd_at("r1"))[0] is True


def test_replay_guard_rejects_stale_and_future_ts() -> None:
    guard = ReplayGuard(freshness_s=120.0, max_skew_s=30.0)
    ok, reason = guard.check(_cmd_at("r2", offset_s=-300.0))
    assert ok is False
    assert "stale" in reason
    ok, reason = guard.check(_cmd_at("r2", offset_s=300.0))
    assert ok is False
    assert "future" in reason
    # Small clock skew within the allowance is tolerated.
    assert guard.check(_cmd_at("r2", offset_s=10.0))[0] is True
    # A rejected command is NOT cached: the same id retried inside the window
    # (e.g. after clock correction) isn't poisoned by its stale attempt.
    stale = _cmd_at("r2", offset_s=-300.0)
    guard.check(stale)
    fresh_again = stale.model_copy(update={"ts": datetime.now(UTC)})
    assert guard.check(fresh_again)[0] is True


def test_replay_guard_cache_is_bounded_lru() -> None:
    guard = ReplayGuard(freshness_s=120.0, cache_size=2)
    a, b, c = _cmd_at("r3"), _cmd_at("r3"), _cmd_at("r3")
    assert guard.check(a)[0] is True
    assert guard.check(b)[0] is True
    assert guard.check(c)[0] is True  # evicts a
    assert guard.check(a)[0] is True  # documented bound: size the cache ≥ window volume
    assert guard.check(c)[0] is False  # still cached


def test_replay_guard_rejects_bad_parameters() -> None:
    with pytest.raises(ValueError, match="positive"):
        ReplayGuard(freshness_s=0)
    with pytest.raises(ValueError, match="positive"):
        ReplayGuard(cache_size=0)


def test_replay_guard_release_unburns_a_reserved_id() -> None:
    # F2: check() reserves; release() un-burns after a downstream failure so
    # an honest retry of the same envelope passes. Without release, the id
    # stays committed and the replay is rejected.
    guard = ReplayGuard(freshness_s=120.0)
    cmd = _cmd_at("r4")
    assert guard.check(cmd) == (True, "fresh")
    guard.release(cmd)  # the publish failed — un-burn
    assert guard.check(cmd) == (True, "fresh")  # the retry is legitimate
    ok, reason = guard.check(cmd)  # no failure this time → committed
    assert ok is False
    assert "replayed command id" in reason
    guard.release(_cmd_at("r4"))  # releasing a never-reserved id is a no-op
    assert guard.check(cmd)[0] is False  # ... and does not un-burn others


# --------------------------------------------------------------------------- #
# mTLS end-to-end over the web control plane (127.0.0.1, tmp certs only)
# --------------------------------------------------------------------------- #


def test_control_cert_signed_steer_is_accepted_journaled_and_published(
    remote_server: DashboardServer,
    bus: Bus,
    store: EventStore,
    run_id: str,
    signer: Signer,
    pki: _PKI,
) -> None:
    body = _signed_body(run_id, signer)
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        resp = client.post(f"/api/runs/{run_id}/steer", json=body)
    assert resp.status_code == 202, resp.text
    receipt = resp.json()
    assert receipt["ok"] is True
    assert receipt["signer"] == "operator"
    assert receipt["command_id"] == body["id"]

    # The command landed on the ordinary channel, signature intact.
    (cmd,) = _bus_commands(bus, run_id)
    assert cmd.id == body["id"]
    assert cmd.signer == "operator"
    assert cmd.signature == body["signature"]
    # Audit: journaled (before publish), pending until the handler rules.
    (entry,) = journal(run_id=run_id, dsn=store.dsn)
    assert entry.command_id == body["id"]
    assert entry.verdict == "pending"
    assert entry.signer == "operator"
    # Gate, not bypass: the server wrote NO event.
    assert store.replay(run_id) == []


def test_observe_cert_reads_but_gets_403_on_steer(
    remote_server: DashboardServer, bus: Bus, run_id: str, signer: Signer, pki: _PKI
) -> None:
    with _https(remote_server, pki.observe, pki.ca.cert) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/runs").status_code == 200
        resp = client.post(f"/api/runs/{run_id}/steer", json=_signed_body(run_id, signer))
    assert resp.status_code == 403
    assert "may observe but not steer" in resp.json()["error"]
    assert _bus_commands(bus, run_id) == []


def test_control_cert_can_read_too(remote_server: DashboardServer, pki: _PKI) -> None:
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        assert client.get("/api/runs").status_code == 200


def test_unregistered_cn_is_403_everywhere(
    remote_server: DashboardServer, run_id: str, signer: Signer, pki: _PKI
) -> None:
    # mallory's cert is from the RIGHT CA — the handshake passes — but her CN
    # has no role, so the identity layer denies reads and writes alike.
    with _https(remote_server, pki.stranger, pki.ca.cert) as client:
        get = client.get("/api/runs")
        post = client.post(f"/api/runs/{run_id}/steer", json=_signed_body(run_id, signer))
    assert get.status_code == 403
    assert post.status_code == 403


def test_no_client_cert_fails_the_handshake(remote_server: DashboardServer, pki: _PKI) -> None:
    with _https(remote_server, None, pki.ca.cert) as client, pytest.raises(httpx.TransportError):
        client.get("/healthz")


def test_wrong_ca_client_cert_fails_the_handshake(
    remote_server: DashboardServer, tmp_path: Path, pki: _PKI
) -> None:
    evil_ca = generate_ca(tmp_path / "evil-pki")
    evil_alice = generate_cert(evil_ca, "alice")  # right CN, wrong trust anchor
    with (
        _https(remote_server, evil_alice, pki.ca.cert) as client,
        pytest.raises(httpx.TransportError),
    ):
        client.get("/healthz")


def test_unsigned_command_is_401(
    remote_server: DashboardServer, bus: Bus, run_id: str, pki: _PKI
) -> None:
    unsigned = Command.new(run_id, "pause", source="controller").model_dump(mode="json")
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        resp = client.post(f"/api/runs/{run_id}/steer", json=unsigned)
    assert resp.status_code == 401
    assert "unsigned" in resp.json()["error"]
    assert _bus_commands(bus, run_id) == []


def test_tampered_payload_is_401(
    remote_server: DashboardServer,
    bus: Bus,
    store: EventStore,
    run_id: str,
    signer: Signer,
    pki: _PKI,
) -> None:
    body = _signed_body(run_id, signer, kind="inject")
    body["payload"] = {"message": "attacker-modified"}  # breaks the signature
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        resp = client.post(f"/api/runs/{run_id}/steer", json=body)
    assert resp.status_code == 401
    assert "bad signature" in resp.json()["error"]
    assert _bus_commands(bus, run_id) == []
    # The denied attempt is journaled for audit.
    (entry,) = journal(run_id=run_id, dsn=store.dsn)
    assert entry.verdict == "rejected"
    assert entry.reason is not None
    assert "signature" in entry.reason


def test_unknown_signer_is_401(
    remote_server: DashboardServer, bus: Bus, run_id: str, tmp_path: Path, pki: _PKI
) -> None:
    stranger = load_or_create_signer("stranger", key_dir=tmp_path / "keys")
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        resp = client.post(f"/api/runs/{run_id}/steer", json=_signed_body(run_id, stranger))
    assert resp.status_code == 401
    assert "unknown signer" in resp.json()["error"]
    assert _bus_commands(bus, run_id) == []


def test_replayed_command_is_409(
    remote_server: DashboardServer,
    bus: Bus,
    store: EventStore,
    run_id: str,
    signer: Signer,
    pki: _PKI,
) -> None:
    body = _signed_body(run_id, signer)
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        first = client.post(f"/api/runs/{run_id}/steer", json=body)
        replay = client.post(f"/api/runs/{run_id}/steer", json=body)
    assert first.status_code == 202
    assert replay.status_code == 409
    assert "replayed command id" in replay.json()["error"]
    # Exactly one execution: a captured signed command must not re-execute.
    assert len(_bus_commands(bus, run_id)) == 1
    verdicts = {(e.verdict, e.reason is None) for e in journal(run_id=run_id, dsn=store.dsn)}
    assert ("pending", True) in verdicts  # the accepted publish
    assert any(v == "rejected" for v, _ in verdicts)  # the audited replay


def test_stale_and_future_ts_are_409(
    remote_server: DashboardServer, bus: Bus, run_id: str, signer: Signer, pki: _PKI
) -> None:
    def _shifted(offset_s: float) -> dict[str, Any]:
        cmd = Command.new(run_id, "pause", source="controller").model_copy(
            update={"ts": datetime.now(UTC) + timedelta(seconds=offset_s)}
        )
        return cmd.signed(signer.name, sign_command(cmd, signer)).model_dump(mode="json")

    with _https(remote_server, pki.control, pki.ca.cert) as client:
        stale = client.post(f"/api/runs/{run_id}/steer", json=_shifted(-600.0))
        future = client.post(f"/api/runs/{run_id}/steer", json=_shifted(600.0))
    assert stale.status_code == 409
    assert "stale" in stale.json()["error"]
    assert future.status_code == 409
    assert "future" in future.json()["error"]
    assert _bus_commands(bus, run_id) == []


def test_run_id_splice_and_disallowed_kind_are_400(
    remote_server: DashboardServer, bus: Bus, run_id: str, signer: Signer, pki: _PKI
) -> None:
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        # A signed command for another run can't be spliced onto this URL.
        splice = client.post(
            f"/api/runs/{run_id}/steer", json=_signed_body("test-other-run", signer)
        )
        # `query` is signed and fresh but not a steerable verb.
        query = client.post(f"/api/runs/{run_id}/steer", json=_signed_body(run_id, signer, "query"))
        # The legacy loopback body shape is not a signed envelope.
        legacy = client.post(f"/api/runs/{run_id}/steer", json={"kind": "pause"})
    assert splice.status_code == 400
    assert "does not match" in splice.json()["error"]
    assert query.status_code == 400
    assert legacy.status_code == 400
    assert "signed Command envelope" in legacy.json()["error"]
    assert _bus_commands(bus, run_id) == []
    assert _bus_commands(bus, "test-other-run") == []


def test_serverauth_only_client_cert_is_rejected(
    remote_server: DashboardServer,
    remote_auth: RemoteAuth,
    bus: Bus,
    run_id: str,
    pki: _PKI,
) -> None:
    # F3: eve presents a CA-signed leaf that carries only the serverAuth EKU
    # (i.e. a copy of a server certificate) — and her CN even has a control
    # role. A server cert must not double as a client credential. Two layers
    # can refuse it: OpenSSL's handshake purpose check (this stack does —
    # "unsupported certificate" alert) or, on a permissive TLS stack, the
    # explicit app-layer EKU gate answering 403. Either way: rejected.
    eve = generate_cert(pki.ca, "eve", is_client=False)
    remote_auth.registry.authorize("eve", "control")
    try:
        with _https(remote_server, eve, pki.ca.cert) as client:
            resp = client.get("/api/runs")
    except httpx.TransportError:
        pass  # rejected at the handshake — nothing downstream saw a byte
    else:
        assert resp.status_code == 403
        assert "clientAuth" in resp.json()["error"]
    assert _bus_commands(bus, run_id) == []


class _FakeTLSSocket:
    """Just enough of ``ssl.SSLSocket`` to drive ``peer_has_client_auth``."""

    def __init__(self, der: bytes | None) -> None:
        self._der = der

    def getpeercert(self, binary_form: bool = False) -> bytes | None:
        assert binary_form is True
        return self._der


def test_peer_has_client_auth_requires_the_clientauth_eku(pki: _PKI) -> None:
    # F3, the app-layer gate in isolation (it must hold even if the TLS stack
    # is permissive about peer EKUs): clientAuth leaf → True; serverAuth-only
    # leaf, absent cert, and garbage DER all → False, never a raise.
    from cryptography.hazmat.primitives import serialization as _ser

    from loom.remote import peer_has_client_auth

    def _der(paths: PKIPaths) -> bytes:
        pem = x509.load_pem_x509_certificate(paths.cert.read_bytes())
        return pem.public_bytes(_ser.Encoding.DER)

    def _sock(der: bytes | None) -> Any:
        return _FakeTLSSocket(der)

    assert peer_has_client_auth(_sock(_der(pki.control))) is True
    assert peer_has_client_auth(_sock(_der(pki.server))) is False  # serverAuth only
    assert peer_has_client_auth(_sock(None)) is False
    assert peer_has_client_auth(_sock(b"not a certificate")) is False


def test_remote_signed_human_source_is_400(
    remote_server: DashboardServer, bus: Bus, run_id: str, signer: Signer, pki: _PKI
) -> None:
    # F5: a remote controller must not sign as "human" to dodge a source-keyed
    # policy — the remote plane only accepts source="controller".
    cmd = Command.new(run_id, "pause", source="human")
    body = cmd.signed(signer.name, sign_command(cmd, signer)).model_dump(mode="json")
    with _https(remote_server, pki.control, pki.ca.cert) as client:
        resp = client.post(f"/api/runs/{run_id}/steer", json=body)
    assert resp.status_code == 400
    assert "source='controller'" in resp.json()["error"]
    assert _bus_commands(bus, run_id) == []


def test_remote_steer_failed_publish_does_not_burn_the_command_id(
    store: EventStore,
    bus: Bus,
    run_id: str,
    signer: Signer,
    pki: _PKI,
    remote_auth: RemoteAuth,
) -> None:
    # F2 end-to-end on the web plane: the journal accepts but the publish 503s
    # (bus down) → the id is released, so the honest retry of the SAME signed
    # envelope on a healthy server (same replay guard) is 202 — and only then
    # is the id committed (the third attempt is a true replay: 409).
    ensure_schema(dsn=store.dsn)
    ctx = server_ssl_context(pki.server.cert, pki.server.key, pki.ca.cert)
    down = Bus.__new__(Bus)
    down._enabled = False
    down._r = None
    body = _signed_body(run_id, signer)
    srv_down = DashboardServer(
        host="127.0.0.1",
        port=0,
        store=EventStore(dsn=store.dsn, bus=down),
        bus=down,
        ssl_context=ctx,
        remote=remote_auth,
    )
    srv_down.start_background()
    try:
        with _https(srv_down, pki.control, pki.ca.cert) as client:
            failed = client.post(f"/api/runs/{run_id}/steer", json=body)
        assert failed.status_code == 503
        assert "bus unavailable" in failed.json()["error"]
    finally:
        srv_down.shutdown()
    srv_up = DashboardServer(
        host="127.0.0.1",
        port=0,
        store=EventStore(dsn=store.dsn, bus=bus),
        bus=bus,
        ssl_context=ctx,
        remote=remote_auth,
    )
    srv_up.start_background()
    try:
        with _https(srv_up, pki.control, pki.ca.cert) as client:
            retry = client.post(f"/api/runs/{run_id}/steer", json=body)
            replay = client.post(f"/api/runs/{run_id}/steer", json=body)
        assert retry.status_code == 202  # the retry is honest, not a replay
        assert replay.status_code == 409  # success committed the id
        assert len(_bus_commands(bus, run_id)) == 1  # exactly one execution
    finally:
        srv_up.shutdown()
        with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM command_journal WHERE run_id LIKE 'test-%'")
            cur.execute("DELETE FROM events WHERE run_id LIKE 'test-%'")


# --------------------------------------------------------------------------- #
# Control-surface signed path (transport-agnostic command-layer hardening)
# --------------------------------------------------------------------------- #


@pytest.fixture
def sink() -> Any:
    from loom.worker import ListSink

    return ListSink()


@pytest.fixture
def surface(sink: Any, bus: Bus, trust: TrustStore, store: EventStore) -> Iterator[ControlSurface]:
    ensure_schema(dsn=store.dsn)
    yield ControlSurface(store=sink, bus=bus, trust_store=trust, journal_dsn=store.dsn)
    with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM command_journal WHERE run_id LIKE 'test-%'")


def test_surface_signed_steer_verifies_journals_and_publishes(
    surface: ControlSurface, bus: Bus, store: EventStore, run_id: str, signer: Signer
) -> None:
    receipt = surface.steer(run_id, "pause", signed_command=_signed_body(run_id, signer))
    assert receipt["published"] is True
    assert receipt["verified"] is True
    assert receipt["signer"] == "operator"
    (cmd,) = _bus_commands(bus, run_id)
    assert cmd.signature is not None
    (entry,) = journal(run_id=run_id, dsn=store.dsn)
    assert entry.verdict == "pending"
    assert entry.command_id == receipt["command_id"]


def test_surface_unsigned_envelope_is_denied_not_published(
    surface: ControlSurface, bus: Bus, run_id: str
) -> None:
    unsigned = Command.new(run_id, "pause", source="controller").model_dump(mode="json")
    receipt = surface.steer(run_id, "pause", signed_command=unsigned)
    assert receipt["published"] is False
    assert receipt["verified"] is False
    assert "unsigned" in receipt["denied"]
    assert _bus_commands(bus, run_id) == []


def test_surface_replayed_signed_command_is_denied(
    surface: ControlSurface, bus: Bus, run_id: str, signer: Signer
) -> None:
    body = _signed_body(run_id, signer)
    assert surface.steer(run_id, "pause", signed_command=body)["published"] is True
    replay = surface.steer(run_id, "pause", signed_command=body)
    assert replay["published"] is False
    assert "replayed command id" in replay["denied"]
    assert len(_bus_commands(bus, run_id)) == 1


def test_surface_signed_path_rejects_bad_envelopes(
    surface: ControlSurface, run_id: str, signer: Signer
) -> None:
    with pytest.raises(ValueError, match="malformed signed command envelope"):
        surface.steer(run_id, "pause", signed_command={"not": "a command"})
    with pytest.raises(ValueError, match="not permitted"):
        surface.steer(run_id, "query", signed_command=_signed_body(run_id, signer, "query"))
    with pytest.raises(ValueError, match="does not match steer target"):
        surface.steer(run_id, "pause", signed_command=_signed_body("test-other", signer))


def test_surface_signed_steer_fails_closed_when_journal_is_down(
    sink: Any, bus: Bus, trust: TrustStore, run_id: str, signer: Signer
) -> None:
    # Audit-before-publish is mandatory: journal unreachable → NOTHING publishes.
    surface = ControlSurface(store=sink, bus=bus, trust_store=trust, journal_dsn=_DEAD_DSN)
    receipt = surface.steer(run_id, "pause", signed_command=_signed_body(run_id, signer))
    assert receipt["published"] is False
    assert "journal unavailable" in receipt["denied"]
    assert _bus_commands(bus, run_id) == []


def test_surface_unsigned_loopback_steer_is_unchanged(sink: Any, bus: Bus, run_id: str) -> None:
    # The historical local path: no trust store consulted, no journal touched.
    surface = ControlSurface(store=sink, bus=bus, journal_dsn=_DEAD_DSN)
    receipt = surface.steer(run_id, "pause")
    assert receipt["published"] is True
    (cmd,) = _bus_commands(bus, run_id)
    assert cmd.signer is None
    assert cmd.signature is None


def test_surface_signed_human_source_is_rejected(
    surface: ControlSurface, bus: Bus, run_id: str, signer: Signer
) -> None:
    # F5 on the MCP surface: a signed envelope claiming source="human" is a
    # caller bug/dodge — refused before verification, nothing published.
    cmd = Command.new(run_id, "pause", source="human")
    body = cmd.signed(signer.name, sign_command(cmd, signer)).model_dump(mode="json")
    with pytest.raises(ValueError, match="source='controller'"):
        surface.steer(run_id, "pause", signed_command=body)
    assert _bus_commands(bus, run_id) == []


def test_surface_journal_failure_does_not_burn_the_id(
    sink: Any, bus: Bus, trust: TrustStore, store: EventStore, run_id: str, signer: Signer
) -> None:
    # F2 on the MCP surface, journal leg: the journal write fails after the
    # replay reservation → the id is released; the retry against a healthy
    # journal (same guard) publishes, and only then does a replay get denied.
    ensure_schema(dsn=store.dsn)
    guard = ReplayGuard()
    body = _signed_body(run_id, signer)
    broken = ControlSurface(
        store=sink, bus=bus, trust_store=trust, journal_dsn=_DEAD_DSN, replay_guard=guard
    )
    denied = broken.steer(run_id, "pause", signed_command=body)
    assert denied["published"] is False
    assert "journal unavailable" in denied["denied"]
    healthy = ControlSurface(
        store=sink, bus=bus, trust_store=trust, journal_dsn=store.dsn, replay_guard=guard
    )
    try:
        retry = healthy.steer(run_id, "pause", signed_command=body)
        assert retry["published"] is True
        replay = healthy.steer(run_id, "pause", signed_command=body)
        assert replay["published"] is False
        assert "replayed command id" in replay["denied"]
        assert len(_bus_commands(bus, run_id)) == 1
    finally:
        with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM command_journal WHERE run_id LIKE 'test-%'")


def test_surface_bus_down_publish_does_not_burn_the_id(
    sink: Any, bus: Bus, trust: TrustStore, store: EventStore, run_id: str, signer: Signer
) -> None:
    # F2 on the MCP surface, publish leg: journal accepts, publish fails (bus
    # down) → the id is released; the retry over a live bus succeeds.
    ensure_schema(dsn=store.dsn)
    guard = ReplayGuard()
    down = Bus.__new__(Bus)
    down._enabled = False
    down._r = None
    body = _signed_body(run_id, signer)
    offline = ControlSurface(
        store=sink, bus=down, trust_store=trust, journal_dsn=store.dsn, replay_guard=guard
    )
    online = ControlSurface(
        store=sink, bus=bus, trust_store=trust, journal_dsn=store.dsn, replay_guard=guard
    )
    try:
        failed = offline.steer(run_id, "pause", signed_command=body)
        assert failed["published"] is False
        assert failed["verified"] is True  # it failed downstream, not at auth
        retry = online.steer(run_id, "pause", signed_command=body)
        assert retry["published"] is True
        assert len(_bus_commands(bus, run_id)) == 1
    finally:
        with psycopg.connect(store.dsn) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM command_journal WHERE run_id LIKE 'test-%'")
