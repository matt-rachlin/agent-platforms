"""Ed25519 command signing — the cryptographic seam of authorized remote control.

The remote control plane (a later transport slice) must be able to tell "this
steering command really came from an authorized operator" apart from "something
that merely reached the command stream". This module supplies exactly that
primitive layer, nothing transport-shaped:

* **Keys** — an operator keypair on disk under ``~/.config/loom/keys/`` (private
  key ``0600``, directory ``0700``). :func:`load_or_create_signer` is the one
  entry point; it never prints or logs key material.
* **Canonical signing payload** — a deterministic serialization of a command's
  *signed fields* (:data:`SIGNED_FIELDS`): sorted-key canonical JSON, the same
  canonicalization discipline as :func:`loom.events.content_hash`. The bytes —
  and therefore the Ed25519 signature, which is deterministic — are stable
  across processes and independent of dict insertion order.
* **Trust store** — authorized signer public keys, one file per signer name,
  under ``~/.config/loom/authorized_signers/``. :meth:`TrustStore.verify` looks
  a signer up and verifies; an unknown signer or a bad signature is ``False``,
  never an exception on the accept path.

Threat model covered here: forgery (only a holder of an authorized private key
can produce a command that verifies) and tamper-evidence (any change to a
signed field after signing invalidates the signature). NOT covered here, by
design: replay protection (no nonce/expiry yet), revocation beyond deleting a
trust-store file, transport security (mTLS/Tailscale is the later piece), and
key encryption at rest (filesystem perms only).
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

if TYPE_CHECKING:
    from loom.commands import Command

#: The Command fields covered by a signature, in canonical (sorted) order.
#: ``signer``/``signature`` themselves are excluded by construction — the
#: signature covers the request, not its own envelope.
SIGNED_FIELDS: tuple[str, ...] = ("id", "kind", "payload", "priority", "run_id", "source", "ts")

#: Signer names double as filenames (keys + trust store); keep them to a safe
#: charset so a name can never traverse out of its directory.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

_PRIVATE_SUFFIX = ".ed25519"
_PUBLIC_SUFFIX = ".ed25519.pub"


def _config_dir() -> Path:
    """Loom's config root — ``$LOOM_CONFIG_DIR`` or ``~/.config/loom``."""
    override = os.environ.get("LOOM_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".config" / "loom"


def default_key_dir() -> Path:
    """Where operator private keys live by default."""
    return _config_dir() / "keys"


def default_trust_dir() -> Path:
    """Where authorized signer public keys live by default."""
    return _config_dir() / "authorized_signers"


def _validate_name(name: str) -> str:
    """Reject signer names that could escape their directory or hide files."""
    if not _NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid signer name {name!r} (allowed: letters, digits, . _ -)")
    return name


def _secure_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and pin it to ``0700``."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


# --------------------------------------------------------------------------- #
# Canonical signing payload
# --------------------------------------------------------------------------- #


def signing_payload(cmd: Command) -> bytes:
    """The canonical bytes a command signature covers (:data:`SIGNED_FIELDS`).

    Sorted-key compact JSON, mirroring :func:`loom.events.content_hash`, so the
    result is deterministic across processes and independent of dict ordering
    (``sort_keys`` sorts nested payload dicts too). ``ts`` is normalized to a
    UTC ISO-8601 string, so the same instant read back from Postgres (which may
    hand it over in the session timezone) or off the wire (pydantic's ``Z``
    suffix) canonicalizes identically. ``kind`` uses the enum's string value.
    """
    doc = {
        "id": cmd.id,
        # str() not .value: CommandKind is a StrEnum so both canonicalize to the
        # same string, and a command carrying a raw-str kind (model_copy skips
        # validation) still canonicalizes instead of raising mid-verify.
        "kind": str(cmd.kind),
        "payload": cmd.payload,
        "priority": cmd.priority,
        "run_id": cmd.run_id,
        "source": cmd.source,
        "ts": cmd.ts.astimezone(UTC).isoformat(),
    }
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str)
    return canonical.encode("utf-8")


# --------------------------------------------------------------------------- #
# Signer — a named handle on an Ed25519 private key
# --------------------------------------------------------------------------- #


@dataclass
class Signer:
    """A named Ed25519 signing handle. Never exposes private bytes in repr."""

    name: str
    _key: ed25519.Ed25519PrivateKey = field(repr=False)

    @property
    def public_key(self) -> ed25519.Ed25519PublicKey:
        return self._key.public_key()

    @property
    def public_key_hex(self) -> str:
        """The raw 32-byte public key, hex-encoded (the trust-store format)."""
        return self.public_key.public_bytes_raw().hex()

    def sign(self, data: bytes) -> bytes:
        return self._key.sign(data)


def load_or_create_signer(name: str = "operator", key_dir: Path | None = None) -> Signer:
    """Load the named keypair from ``key_dir``, generating it on first use.

    The private key is raw 32 bytes at ``<key_dir>/<name>.ed25519``, created
    ``0600`` atomically (``O_CREAT|O_EXCL`` with the mode — no window where it
    is readable by others); the directory is pinned to ``0700``. The public key
    is written alongside as hex (``<name>.ed25519.pub``). Loading refuses a
    private keyfile with group/other permission bits — a loosened key must be
    rotated or explicitly re-tightened by the operator, not silently accepted.
    """
    _validate_name(name)
    directory = _secure_dir(key_dir if key_dir is not None else default_key_dir())
    priv_path = directory / f"{name}{_PRIVATE_SUFFIX}"
    pub_path = directory / f"{name}{_PUBLIC_SUFFIX}"

    if not priv_path.exists():
        key = ed25519.Ed25519PrivateKey.generate()
        try:
            fd = os.open(priv_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # lost a create race — fall through and load the winner's key
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(key.private_bytes_raw())
            pub_path.write_text(key.public_key().public_bytes_raw().hex() + "\n")
            os.chmod(pub_path, 0o644)
            return Signer(name=name, _key=key)

    mode = stat.S_IMODE(priv_path.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(
            f"refusing key {priv_path}: mode {mode:04o} is readable by group/other "
            f"(expected 0600 — chmod it or rotate the key)"
        )
    key = ed25519.Ed25519PrivateKey.from_private_bytes(priv_path.read_bytes())
    if not pub_path.exists():
        pub_path.write_text(key.public_key().public_bytes_raw().hex() + "\n")
        os.chmod(pub_path, 0o644)
    return Signer(name=name, _key=key)


# --------------------------------------------------------------------------- #
# Sign / verify
# --------------------------------------------------------------------------- #


def sign_command(cmd: Command, signer: Signer) -> str:
    """Sign ``cmd``'s canonical payload; returns the base64 Ed25519 signature."""
    return base64.b64encode(signer.sign(signing_payload(cmd))).decode("ascii")


def _as_public_key(public_key: ed25519.Ed25519PublicKey | bytes | str) -> ed25519.Ed25519PublicKey:
    """Accept a key object, raw 32 bytes, or the hex trust-store form."""
    if isinstance(public_key, ed25519.Ed25519PublicKey):
        return public_key
    raw = bytes.fromhex(public_key.strip()) if isinstance(public_key, str) else public_key
    return ed25519.Ed25519PublicKey.from_public_bytes(raw)


def verify_command(
    cmd: Command, signature: str, public_key: ed25519.Ed25519PublicKey | bytes | str
) -> bool:
    """``True`` iff ``signature`` is a valid signature of ``cmd`` by ``public_key``.

    Total on the accept path: a malformed key/signature or any verification
    failure is ``False``, never an exception a caller could mistake for truthy.
    """
    try:
        key = _as_public_key(public_key)
        raw = base64.b64decode(signature, validate=True)
        key.verify(raw, signing_payload(cmd))
    except (InvalidSignature, ValueError, TypeError):
        # binascii.Error (bad base64) subclasses ValueError; covered above.
        return False
    return True


# --------------------------------------------------------------------------- #
# Trust store — the set of signers allowed to steer remotely
# --------------------------------------------------------------------------- #


@dataclass
class TrustStore:
    """Authorized signer public keys: one hex-encoded key file per signer name.

    The directory *is* the authorization list — adding a file authorizes a
    signer, deleting it revokes. Kept ``0700`` so only the owning user can
    grant. All lookups validate the signer name (no path traversal) and all
    verification failures collapse to ``False``.
    """

    path: Path

    @classmethod
    def default(cls) -> TrustStore:
        return cls(path=default_trust_dir())

    def _key_path(self, name: str) -> Path:
        return self.path / _validate_name(name)

    def add(self, name: str, pubkey: ed25519.Ed25519PublicKey | bytes | str) -> Path:
        """Authorize ``name`` with ``pubkey``; returns the trust-store file."""
        key = _as_public_key(pubkey)  # validates before anything is written
        _secure_dir(self.path)
        target = self._key_path(name)
        target.write_text(key.public_bytes_raw().hex() + "\n")
        os.chmod(target, 0o600)
        return target

    def remove(self, name: str) -> bool:
        """Revoke ``name``. Returns whether an authorization was removed."""
        target = self._key_path(name)
        if target.exists():
            target.unlink()
            return True
        return False

    def is_authorized(self, name: str) -> bool:
        """Whether ``name`` has a public key on file (name errors → ``False``)."""
        try:
            return self._key_path(name).is_file()
        except ValueError:
            return False

    def get(self, name: str) -> ed25519.Ed25519PublicKey | None:
        """The signer's public key, or ``None`` if unknown/unreadable."""
        try:
            target = self._key_path(name)
            if not target.is_file():
                return None
            return _as_public_key(target.read_text())
        except (ValueError, OSError):
            return None

    def names(self) -> list[str]:
        """All authorized signer names (sorted)."""
        if not self.path.is_dir():
            return []
        return sorted(p.name for p in self.path.iterdir() if p.is_file())

    def verify(self, cmd: Command, signature: str, signer_name: str) -> bool:
        """Verify ``signature`` on ``cmd`` against ``signer_name``'s stored key.

        Unknown/untrusted signer → ``False`` (never raises to a truthy path).
        """
        key = self.get(signer_name)
        if key is None:
            return False
        return verify_command(cmd, signature, key)
