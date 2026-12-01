"""Remote transport for authorized control — mTLS + identity + replay defense.

:mod:`loom.signing` (wave 5A) supplies authenticity: only a holder of an
authorized Ed25519 key can produce a steering command that verifies. This
module supplies everything *around* that signature so the control plane can be
reached from another machine without widening who may steer. The layers, outer
to inner (each one fails closed independently of the others):

1. **Transport** — mutual TLS (:func:`server_ssl_context`,
   ``verify_mode=CERT_REQUIRED``): a peer without a client certificate signed
   by the operator's CA never completes the handshake, so nothing downstream
   even sees its bytes.
2. **Identity → role** — the verified client-cert CN maps to ``observe`` or
   ``control`` via :class:`ClientRegistry`; an unknown CN is denied. Observe
   may read; only control may steer.
3. **Authenticity** — the steering request body must be a full *signed*
   :class:`~loom.commands.Command`; :func:`loom.commands.verify_incoming`
   checks it against the :class:`~loom.signing.TrustStore`.
4. **Freshness** — :class:`ReplayGuard` rejects a captured signed command:
   stale/future ``ts`` and any already-seen command id are refused.
5. **Authorization** — the command still rides the ordinary
   ``loom:commands:<run_id>`` channel into the worker-side
   :class:`~loom.commands.CommandHandler` policy gate (ADR-064 §6). The
   transport grants no write path the loopback dashboard doesn't have.
6. **Audit** — every remote steer is journaled
   (:mod:`loom.command_journal`) *before* it is published.

Bind safety is a hard rail: :func:`resolve_bind_host` returns the Tailscale
interface IP (the CGNAT ``100.64.0.0/10`` address) or an explicitly chosen
host — it never returns, defaults to, or accepts the unspecified address
(``0.0.0.0`` / ``::``). No tailnet and no explicit host means *refuse to
serve*, not "listen everywhere".

Operator bootstrap (one-time, on the serving box)
-------------------------------------------------

1. Mint the dev PKI (CA + server cert + one cert per client machine)::

       uv run python -c "
       from pathlib import Path
       from loom.remote import generate_ca, generate_cert
       pki = Path.home() / '.config/loom/remote/pki'
       ca = generate_ca(pki)
       generate_cert(ca, 'm-box', is_client=False)   # the server's own cert
       generate_cert(ca, 'laptop')                    # one per client machine
       "

2. Copy ``laptop.crt`` + ``laptop.key`` + ``ca.crt`` to the client machine
   (private channel; the ``.key`` is the client's credential).

3. Map the client CN to a role (the identity layer)::

       uv run python -c "
       from loom.remote import ClientRegistry
       ClientRegistry.default().authorize('laptop', 'control')  # or 'observe'
       "

4. Authorize the *command signer* (the authenticity layer — independent of
   the cert): generate a keypair on the client with
   :func:`loom.signing.load_or_create_signer` and add its public key to the
   server's trust store (``TrustStore.default().add(name, pubkey_hex)``).

5. Serve — binds the tailnet IP, never 0.0.0.0::

       loom web --remote \
           --server-cert ~/.config/loom/remote/pki/m-box.crt \
           --server-key  ~/.config/loom/remote/pki/m-box.key \
           --client-ca   ~/.config/loom/remote/pki/ca.crt

Residual gaps (documented, not silently accepted): no CRL/OCSP — revocation is
"delete the ``.role`` file / the trust-store key and rotate the CA"; leaf
certs expire after ~1 year and rotation is manual; the role is checked once
per request, so an already-open SSE stream outlives a revocation.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

if TYPE_CHECKING:
    from loom.commands import Command
    from loom.signing import TrustStore

#: A remote client is either read-only or allowed to steer. Nothing else.
ClientRole = Literal["observe", "control"]

_ROLES: frozenset[str] = frozenset({"observe", "control"})

#: Client CNs double as registry filenames — same safe charset as signer names
#: (:mod:`loom.signing`), so a hostile CN can never traverse out of its dir.
_CN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: The Tailscale CGNAT range — the only network we auto-bind on.
_TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")

#: Dev-PKI validity horizons. Leaf rotation is manual (a documented gap).
_CA_VALIDITY = timedelta(days=5 * 365)
_LEAF_VALIDITY = timedelta(days=365)


def _config_dir() -> Path:
    """Loom's config root — ``$LOOM_CONFIG_DIR`` or ``~/.config/loom``."""
    override = os.environ.get("LOOM_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".config" / "loom"


def _secure_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and pin it to ``0700``."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


# --------------------------------------------------------------------------- #
# Dev PKI — mint a CA + client/server certs (operator bootstrap + tests)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PKIPaths:
    """Where a generated certificate + its private key landed on disk."""

    cert: Path
    key: Path


def _validate_cn(common_name: str) -> str:
    if not _CN_RE.fullmatch(common_name) or ".." in common_name:
        raise ValueError(f"invalid common name {common_name!r} (allowed: letters, digits, . _ -)")
    return common_name


def _write_key(path: Path, key: ed25519.Ed25519PrivateKey) -> None:
    """Write a private key PEM atomically at ``0600`` — refuses to clobber."""
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)


def _write_cert(path: Path, cert: x509.Certificate) -> None:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chmod(path, 0o644)


def generate_ca(out_dir: Path, *, common_name: str = "loom-remote-ca") -> PKIPaths:
    """Mint a self-signed Ed25519 CA at ``<out_dir>/ca.{crt,key}``.

    This CA is the mTLS trust anchor: the server trusts client certs it signed
    (``--client-ca``), and clients pin it to authenticate the server. The key
    file is created ``0600`` and never overwritten — delete it explicitly to
    rotate (which revokes every cert it signed, the bluntest revocation there
    is).
    """
    _validate_cn(common_name)
    _secure_dir(out_dir)
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + _CA_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, algorithm=None)  # Ed25519: the algorithm is intrinsic
    )
    paths = PKIPaths(cert=out_dir / "ca.crt", key=out_dir / "ca.key")
    _write_key(paths.key, key)
    _write_cert(paths.cert, cert)
    return paths


def generate_cert(
    ca: PKIPaths, common_name: str, *, is_client: bool = True, out_dir: Path | None = None
) -> PKIPaths:
    """Mint an Ed25519 leaf cert signed by ``ca`` at ``<dir>/<cn>.{crt,key}``.

    ``is_client=True`` (a controller machine) gets the *clientAuth* EKU;
    ``is_client=False`` (the serving box) gets *serverAuth* plus a SAN for its
    CN so a strict client could hostname-verify. ``out_dir`` defaults to the
    CA's own directory. The CN is the client's *identity* — it is what
    :class:`ClientRegistry` maps to a role.
    """
    _validate_cn(common_name)
    directory = _secure_dir(out_dir if out_dir is not None else ca.cert.parent)
    ca_key = serialization.load_pem_private_key(ca.key.read_bytes(), password=None)
    if not isinstance(ca_key, ed25519.Ed25519PrivateKey):
        raise TypeError(f"CA key at {ca.key} is not an Ed25519 private key")
    ca_cert = x509.load_pem_x509_certificate(ca.cert.read_bytes())
    key = ed25519.Ed25519PrivateKey.generate()
    now = datetime.now(UTC)
    eku = ExtendedKeyUsageOID.CLIENT_AUTH if is_client else ExtendedKeyUsageOID.SERVER_AUTH
    san: x509.GeneralName
    try:
        san = x509.IPAddress(ipaddress.ip_address(common_name))
    except ValueError:
        san = x509.DNSName(common_name)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + _LEAF_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([eku]), critical=False)
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .sign(ca_key, algorithm=None)
    )
    paths = PKIPaths(cert=directory / f"{common_name}.crt", key=directory / f"{common_name}.key")
    _write_key(paths.key, key)
    _write_cert(paths.cert, cert)
    return paths


# --------------------------------------------------------------------------- #
# mTLS contexts — client-cert auth, not server-name auth
# --------------------------------------------------------------------------- #


def server_ssl_context(server_cert: Path, server_key: Path, client_ca: Path) -> ssl.SSLContext:
    """The server-side mTLS context: a client cert from ``client_ca`` is REQUIRED.

    ``verify_mode=CERT_REQUIRED`` makes the handshake itself the outermost
    gate — an uncertified peer is dropped before a single HTTP byte is parsed.
    ``check_hostname`` stays ``False``: authentication is *who signed your
    cert* (the CA) + *what your CN maps to* (:class:`ClientRegistry`), not
    what name you connected to. TLS 1.3 minimum.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_cert_chain(certfile=server_cert, keyfile=server_key)
    ctx.load_verify_locations(cafile=client_ca)
    return ctx


def client_ssl_context(
    client_cert: Path | None, client_key: Path | None, server_ca: Path
) -> ssl.SSLContext:
    """The client-side counterpart (tests + operator tooling).

    Pins ``server_ca`` as the only trusted issuer for the server's cert
    (chain-verified, ``CERT_REQUIRED``) while skipping hostname matching —
    the tailnet IP is not in the cert's name and doesn't need to be.
    ``client_cert=None`` builds a cert-less context, useful only to prove the
    server refuses it.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=server_ca)
    if client_cert is not None and client_key is not None:
        ctx.load_cert_chain(certfile=client_cert, keyfile=client_key)
    return ctx


def peer_cn(sock: ssl.SSLSocket) -> str | None:
    """The verified peer certificate's CN, or ``None`` when absent.

    Only meaningful on a handshaken server-side socket built from a
    ``CERT_REQUIRED`` context — there, ``getpeercert()`` is non-empty exactly
    because OpenSSL already chain-verified the client cert. Defensive on every
    lookup path: no cert, no subject, no CN all collapse to ``None`` (denied).
    """
    try:
        cert = sock.getpeercert()
    except (ssl.SSLError, ValueError, OSError):
        return None
    if not cert:
        return None
    subject = cast("tuple[tuple[tuple[str, str], ...], ...]", cert.get("subject", ()))
    for rdn in subject:
        for key, value in rdn:
            if key == "commonName":
                return str(value)
    return None


def peer_has_client_auth(sock: ssl.SSLSocket) -> bool:
    """Whether the verified peer certificate carries the *clientAuth* EKU (F3).

    ``CERT_REQUIRED`` proves the peer's cert was CA-signed, but the CA also
    signs *serverAuth* leaves (the serving box's own cert) — without this check
    a stolen server cert doubles as a client credential. Strict-by-absence:
    no cert, an unreadable cert, or a missing/clientAuth-less ExtendedKeyUsage
    extension all return ``False`` (denied). Never raises on the deny path.
    """
    try:
        der = sock.getpeercert(binary_form=True)
    except (ssl.SSLError, ValueError, OSError):
        return False
    if not der:
        return False
    try:
        cert = x509.load_der_x509_certificate(der)
        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except (x509.ExtensionNotFound, ValueError):
        return False
    return ExtendedKeyUsageOID.CLIENT_AUTH in eku


# --------------------------------------------------------------------------- #
# Identity → role — the CN registry (dir-is-the-authorization-list, like
# signing.TrustStore)
# --------------------------------------------------------------------------- #


@dataclass
class ClientRegistry:
    """Maps a verified client-cert CN to its role: ``observe`` or ``control``.

    One ``<cn>.role`` file per authorized client under ``path``; the file body
    is the role name. Adding a file authorizes, deleting revokes — the same
    dir-is-the-list discipline as :class:`loom.signing.TrustStore`. Unknown
    CN, invalid CN charset, unreadable file, or an unrecognized role all
    return ``None`` → denied. Never raises on the deny path.
    """

    path: Path

    @classmethod
    def default(cls) -> ClientRegistry:
        return cls(path=_config_dir() / "remote" / "clients")

    def _role_path(self, common_name: str) -> Path:
        return self.path / f"{_validate_cn(common_name)}.role"

    def authorize(self, common_name: str, role: ClientRole) -> Path:
        """Grant ``common_name`` the given role; returns the registry file."""
        if role not in _ROLES:
            raise ValueError(f"unknown role {role!r} (expected one of {sorted(_ROLES)})")
        _secure_dir(self.path)
        target = self._role_path(common_name)
        target.write_text(role + "\n")
        os.chmod(target, 0o600)
        return target

    def revoke(self, common_name: str) -> bool:
        """Remove ``common_name``'s authorization. Returns whether one existed."""
        try:
            target = self._role_path(common_name)
        except ValueError:
            return False
        if target.exists():
            target.unlink()
            return True
        return False

    def role_for(self, common_name: str) -> ClientRole | None:
        """The role for ``common_name``, or ``None`` (→ denied)."""
        try:
            target = self._role_path(common_name)
            if not target.is_file():
                return None
            role = target.read_text().strip()
        except (ValueError, OSError):
            return None
        if role in _ROLES:
            return cast("ClientRole", role)
        return None

    def names(self) -> list[str]:
        """All authorized CNs (sorted)."""
        if not self.path.is_dir():
            return []
        return sorted(p.stem for p in self.path.iterdir() if p.suffix == ".role" and p.is_file())


# --------------------------------------------------------------------------- #
# Bind safety — tailnet IP or an explicit host; NEVER the unspecified address
# --------------------------------------------------------------------------- #


def _cmd_output(argv: tuple[str, ...]) -> str:
    """stdout of ``argv`` (empty on any failure). Binary resolved absolutely."""
    exe = shutil.which(argv[0])
    if exe is None:
        return ""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed operator-side argv, no model/user input
            (exe, *argv[1:]), capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _tailnet_ip() -> str | None:
    """The box's Tailscale IPv4 (CGNAT ``100.64.0.0/10``), or ``None``.

    Prefers ``tailscale ip -4``; falls back to scanning ``ip -4 -o addr show``
    for a CGNAT-range address. Anything outside the CGNAT range is ignored —
    a lying/broken tool cannot talk us into a public bind.
    """
    for line in _cmd_output(("tailscale", "ip", "-4")).splitlines():
        candidate = line.strip()
        with contextlib.suppress(ValueError):
            if ipaddress.ip_address(candidate) in _TAILNET_NET:
                return candidate
    for match in re.finditer(
        r"inet (\d+\.\d+\.\d+\.\d+)/", _cmd_output(("ip", "-4", "-o", "addr", "show"))
    ):
        with contextlib.suppress(ValueError):
            if ipaddress.ip_address(match.group(1)) in _TAILNET_NET:
                return match.group(1)
    return None


def resolve_bind_host(explicit: str | None = None) -> str:
    """The address the remote server binds — the hard no-``0.0.0.0`` rail.

    ``explicit`` (when given) wins, but the unspecified address is refused in
    every spelling (``0.0.0.0``, ``::``, ``0.0.0.0/…`` variants ``ipaddress``
    recognizes, and the empty string, which the socket API treats as
    all-interfaces). With no explicit host, the Tailscale interface IP is
    detected; **no tailnet and no explicit host raises** — this function never
    falls back to listening on everything.
    """
    if explicit is not None:
        host = explicit.strip()
        if not host:
            raise ValueError("empty bind host would mean all interfaces — refused")
        addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        with contextlib.suppress(ValueError):  # non-IP hostnames pass through
            addr = ipaddress.ip_address(host)
        if addr is not None and addr.is_unspecified:
            raise ValueError(
                f"refusing to bind the unspecified address {explicit!r} — "
                "the remote control plane never listens on all interfaces"
            )
        return host
    ip = _tailnet_ip()
    if ip is None:
        raise RuntimeError(
            "no Tailscale interface IP found and no explicit --host given — "
            "refusing to guess a bind address (and never defaulting to 0.0.0.0). "
            "Bring the tailnet up or pass --host <addr> explicitly."
        )
    return ip


# --------------------------------------------------------------------------- #
# Replay defense — closes the 5A documented gap (no nonce/expiry)
# --------------------------------------------------------------------------- #


class ReplayGuard:
    """Reject captured signed commands: stale/future ``ts`` + seen command ids.

    A valid Ed25519 signature proves *who authored* a command, not *when it
    was captured*: an attacker replaying yesterday's signed ``approve`` would
    otherwise re-execute it. Two independent checks, both required:

    - **Freshness**: ``cmd.ts`` older than ``freshness_s`` or more than
      ``max_skew_s`` in the future is rejected (``ts`` is a signed field —
      the sender can't backdate/forward-date without invalidating the
      signature).
    - **Uniqueness**: a command id already accepted is rejected. The id cache
      is a bounded LRU; size it so it comfortably holds every command a
      freshness window can contain (the default 4096 ids per 120 s is ~34
      commands/second of sustained steering — far beyond real use). Within
      that sizing, the pair is airtight: an id old enough to be evicted is
      already stale by the freshness check.

    Thread-safe (the web server handles requests on many threads); check +
    insert are atomic, so of two racing copies exactly one is accepted.

    :meth:`check` *reserves* the id; a caller whose downstream step then fails
    (journal write, ``publish_command``) MUST call :meth:`release` so the id is
    not burned — an honest retry of the same signed envelope after a transient
    503 must pass. Only an envelope whose publish actually succeeded stays
    committed in the cache.
    """

    def __init__(
        self, freshness_s: float = 120.0, *, max_skew_s: float = 30.0, cache_size: int = 4096
    ) -> None:
        if freshness_s <= 0 or max_skew_s < 0 or cache_size <= 0:
            raise ValueError("freshness_s/cache_size must be positive, max_skew_s non-negative")
        self.freshness_s = freshness_s
        self.max_skew_s = max_skew_s
        self.cache_size = cache_size
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, cmd: Command) -> tuple[bool, str]:
        """``(True, "fresh")`` iff ``cmd`` is timely and its id is unseen.

        A rejected command is NOT cached (a stale flood can't evict live ids);
        an accepted id is remembered until ``cache_size`` newer ones displace
        it.
        """
        ts = cmd.ts if cmd.ts.tzinfo is not None else cmd.ts.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - ts).total_seconds()
        if age > self.freshness_s:
            return (False, f"stale command: ts is {age:.0f}s old (max {self.freshness_s:.0f}s)")
        if age < -self.max_skew_s:
            return (
                False,
                f"command ts is {-age:.0f}s in the future (max skew {self.max_skew_s:.0f}s)",
            )
        with self._lock:
            if cmd.id in self._seen:
                return (False, f"replayed command id: {cmd.id}")
            self._seen[cmd.id] = time.monotonic()
            while len(self._seen) > self.cache_size:
                self._seen.popitem(last=False)
        return (True, "fresh")

    def release(self, cmd: Command) -> None:
        """Un-reserve ``cmd.id`` after a downstream failure (audit F2).

        :meth:`check` atomically reserves the id (of two racing identical
        envelopes exactly one wins). If the winner's subsequent journal write
        or publish fails, the id would otherwise be spent — a transient 503
        would permanently 409 the honest retry of the same signed envelope.
        Call this on that failure path only; a successful publish leaves the
        id committed. Releasing an id that was never reserved (or already
        displaced by the LRU) is a no-op. Thread-safe.
        """
        with self._lock:
            self._seen.pop(cmd.id, None)


# --------------------------------------------------------------------------- #
# The bundle a remote-enabled server carries (transport config stays separate)
# --------------------------------------------------------------------------- #


@dataclass
class RemoteAuth:
    """Everything above the TLS layer a remote-enabled server enforces.

    ``registry`` is the identity layer (CN → role), ``trust_store`` the
    authenticity layer (authorized command signers), ``replay_guard`` the
    freshness layer. One instance per server so the replay cache is shared
    across all of its handler threads.
    """

    registry: ClientRegistry
    trust_store: TrustStore
    replay_guard: ReplayGuard = field(default_factory=ReplayGuard)

    @classmethod
    def default(cls) -> RemoteAuth:
        from loom.signing import TrustStore

        return cls(registry=ClientRegistry.default(), trust_store=TrustStore.default())
