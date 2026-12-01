"""Local operator authentication and CSRF protection.

The harness is a single-operator application, but loopback is not an authentication
boundary: another local process can reach it, and a browser can be induced to send
simple cross-origin requests.  A high-entropy operator token is therefore exchanged
for an in-memory, HttpOnly session.  Cookie-authenticated mutations additionally need
the session's CSRF token in a custom header.  CLI clients may use the operator token as
a Bearer credential and never receive a cookie.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, HTTPException, Request, Response, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

SESSION_COOKIE = "harness_session"
CSRF_HEADER = "X-Punty-CSRF"
MIN_OPERATOR_TOKEN_LENGTH = 32
MAX_SESSIONS = 256
operator_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="OperatorBearer",
    description="Use the token printed by `make operator-token` for CLI automation.",
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionCreate(StrictModel):
    token: str = Field(min_length=MIN_OPERATOR_TOKEN_LENGTH, max_length=4096)


class SessionView(StrictModel):
    authenticated: bool
    auth_required: bool
    csrf_token: str | None = None
    expires_at: str | None = None


class AuthConfigView(StrictModel):
    auth_required: bool
    token_source: Literal["environment", "generated_file", "disabled"]
    token_hint: str | None = None


@dataclass(frozen=True, slots=True)
class OperatorSession:
    id: str
    csrf_token: str
    expires_at: float


def _instant(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat().replace("+00:00", "Z")


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip().lower().strip("[]")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _write_private_token(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        os.write(descriptor, f"{token}\n".encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return token


def _read_private_token(path: Path) -> str:
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"Operator token path must be a regular file: {path}")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise RuntimeError(f"Operator token file must have mode 0600: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        token = os.read(descriptor, 8193).decode().strip()
    finally:
        os.close(descriptor)
    if len(token) < MIN_OPERATOR_TOKEN_LENGTH:
        raise RuntimeError("Operator token file is empty or too short")
    return token


class OperatorAuth:
    """Own the operator-token digest and bounded in-memory browser sessions."""

    def __init__(
        self,
        *,
        enabled: bool,
        token: str | None,
        token_source: Literal["environment", "generated_file", "disabled"],
        secure_cookie: bool,
        session_ttl_seconds: int,
        allowed_origins: set[str],
    ) -> None:
        if enabled and (token is None or len(token) < MIN_OPERATOR_TOKEN_LENGTH):
            raise RuntimeError(
                f"Operator authentication requires at least {MIN_OPERATOR_TOKEN_LENGTH} characters"
            )
        if session_ttl_seconds < 300 or session_ttl_seconds > 604_800:
            raise RuntimeError("Operator session TTL must be between 300 and 604800 seconds")
        self.enabled = enabled
        self.token_source = token_source
        self.secure_cookie = secure_cookie
        self.session_ttl_seconds = session_ttl_seconds
        self.allowed_origins = allowed_origins
        self._token_digest = hashlib.sha256((token or "").encode()).digest()
        self._sessions: dict[str, OperatorSession] = {}
        self._lock = threading.Lock()

    @classmethod
    def build(
        cls,
        *,
        enabled: bool,
        host: str,
        public_base_url: str,
        data_dir: Path,
        configured_token: str | None,
        session_ttl_seconds: int,
        cors_origins: tuple[str, ...],
    ) -> OperatorAuth:
        loopback = _is_loopback_host(host)
        public = urlsplit(public_base_url)
        public_loopback = bool(public.hostname and _is_loopback_host(public.hostname))
        if not enabled and not loopback:
            raise RuntimeError("Operator authentication may be disabled only on a loopback bind")
        if not loopback and configured_token is None:
            raise RuntimeError("A non-loopback bind requires an explicit PUNTY_OPERATOR_TOKEN")
        if not loopback and not public_loopback and public.scheme != "https":
            raise RuntimeError("A non-loopback bind requires an HTTPS PUNTY_PUBLIC_BASE_URL")
        if not enabled:
            return cls(
                enabled=False,
                token=None,
                token_source="disabled",
                secure_cookie=False,
                session_ttl_seconds=session_ttl_seconds,
                allowed_origins=set(cors_origins),
            )
        if configured_token is not None:
            token = configured_token.strip()
            source: Literal["environment", "generated_file"] = "environment"
        else:
            token_path = data_dir / "operator-token"
            try:
                token = _read_private_token(token_path)
            except FileNotFoundError:
                try:
                    token = _write_private_token(token_path)
                except FileExistsError:
                    token = _read_private_token(token_path)
            source = "generated_file"
        origins = {item.rstrip("/") for item in cors_origins}
        if public.scheme and public.netloc:
            origins.add(f"{public.scheme}://{public.netloc}")
        return cls(
            enabled=True,
            token=token,
            token_source=source,
            secure_cookie=public.scheme == "https",
            session_ttl_seconds=session_ttl_seconds,
            allowed_origins=origins,
        )

    def authenticate_token(self, token: str) -> bool:
        candidate = hashlib.sha256(token.encode()).digest()
        return self.enabled and secrets.compare_digest(candidate, self._token_digest)

    def create_session(self, token: str) -> OperatorSession:
        if not self.authenticate_token(token):
            raise PermissionError("invalid operator credential")
        now = time.time()
        session = OperatorSession(
            id=secrets.token_urlsafe(32),
            csrf_token=secrets.token_urlsafe(32),
            expires_at=now + self.session_ttl_seconds,
        )
        with self._lock:
            self._purge_locked(now)
            if len(self._sessions) >= MAX_SESSIONS:
                oldest = min(self._sessions.values(), key=lambda item: item.expires_at)
                self._sessions.pop(oldest.id, None)
            self._sessions[session.id] = session
        return session

    def get_session(self, session_id: str | None) -> OperatorSession | None:
        if not session_id:
            return None
        now = time.time()
        with self._lock:
            self._purge_locked(now)
            return self._sessions.get(session_id)

    def revoke_session(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def validate_origin(self, request: Request) -> None:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") not in self.allowed_origins:
            raise HTTPException(status_code=403, detail="request origin is not allowed")

    def _purge_locked(self, now: float) -> None:
        for session_id, session in list(self._sessions.items()):
            if session.expires_at <= now:
                self._sessions.pop(session_id, None)


def _auth(request: Request) -> OperatorAuth:
    value = getattr(request.app.state, "operator_auth", None)
    if not isinstance(value, OperatorAuth):
        raise RuntimeError("operator authentication is not initialized")
    return value


async def require_operator(
    request: Request,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
    bearer: Annotated[
        HTTPAuthorizationCredentials | None,
        Security(operator_bearer),
    ] = None,
) -> None:
    """FastAPI dependency for every non-auth API router."""

    auth = _auth(request)
    if not auth.enabled or request.method == "OPTIONS":
        return
    if request.method == "GET" and request.url.path == "/api/v1/health":
        return
    if bearer is not None and auth.authenticate_token(bearer.credentials):
        return
    session = auth.get_session(request.cookies.get(SESSION_COOKIE))
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="operator authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    auth.validate_origin(request)
    if request.method not in {"GET", "HEAD"} and not (
        csrf_token and secrets.compare_digest(csrf_token, session.csrf_token)
    ):
        raise HTTPException(status_code=403, detail=f"missing or invalid {CSRF_HEADER} header")


router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])


@router.get("/config", response_model=AuthConfigView)
def auth_config(request: Request) -> AuthConfigView:
    auth = _auth(request)
    return AuthConfigView(
        auth_required=auth.enabled,
        token_source=auth.token_source,
        token_hint=(
            "Run `make operator-token` to display PUNTY_DATA_DIR/operator-token."
            if auth.token_source == "generated_file"
            else "Use PUNTY_OPERATOR_TOKEN."
            if auth.token_source == "environment"
            else None
        ),
    )


@router.post("/session", response_model=SessionView)
def create_session(request: Request, response: Response, body: SessionCreate) -> SessionView:
    auth = _auth(request)
    if not auth.enabled:
        return SessionView(authenticated=True, auth_required=False)
    try:
        session = auth.create_session(body.token)
    except PermissionError:
        raise HTTPException(status_code=401, detail="invalid operator credential") from None
    response.set_cookie(
        SESSION_COOKIE,
        session.id,
        max_age=auth.session_ttl_seconds,
        httponly=True,
        secure=auth.secure_cookie,
        samesite="strict",
        path="/",
    )
    return SessionView(
        authenticated=True,
        auth_required=True,
        csrf_token=session.csrf_token,
        expires_at=_instant(session.expires_at),
    )


@router.get("/session", response_model=SessionView)
def get_session(request: Request) -> SessionView:
    auth = _auth(request)
    if not auth.enabled:
        return SessionView(authenticated=True, auth_required=False)
    session = auth.get_session(request.cookies.get(SESSION_COOKIE))
    if session is None:
        raise HTTPException(status_code=401, detail="operator authentication required")
    return SessionView(
        authenticated=True,
        auth_required=True,
        csrf_token=session.csrf_token,
        expires_at=_instant(session.expires_at),
    )


@router.delete("/session", status_code=204)
def delete_session(
    request: Request,
    response: Response,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
) -> Response:
    auth = _auth(request)
    session_id = request.cookies.get(SESSION_COOKIE)
    if auth.enabled:
        session = auth.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=401, detail="operator authentication required")
        auth.validate_origin(request)
        if not csrf_token or not secrets.compare_digest(csrf_token, session.csrf_token):
            raise HTTPException(status_code=403, detail=f"missing or invalid {CSRF_HEADER} header")
        auth.revoke_session(session_id)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.status_code = 204
    return response


__all__ = [
    "CSRF_HEADER",
    "OperatorAuth",
    "SESSION_COOKIE",
    "require_operator",
    "router",
]
