"""Operator transport for interactive managed shells.

Two routers are exported on purpose.

``router`` carries the ordinary REST surface and is mounted with the application's
``Depends(require_operator)`` list like every other router.

``websocket_router`` carries the single WebSocket route and is mounted *without* that
dependency, because ``require_operator`` declares a ``Request`` parameter which FastAPI
cannot inject into a WebSocket scope — the dependency would raise ``TypeError`` instead
of authenticating. It therefore authenticates explicitly in :func:`_authenticate_socket`,
against the same :class:`~punty.api.auth.OperatorAuth` object, before the
handshake is accepted. ``tests/test_pty_api.py`` asserts that an unauthenticated
handshake is refused and that this router exposes nothing but WebSocket routes, so the
exemption cannot silently grow into an unauthenticated REST hole.

Browsers cannot set an ``Authorization`` header on a WebSocket handshake, so a
cookie-authenticated client proves intent the same way a mutating REST call does: a
strict ``Origin`` check plus the session CSRF token, carried as a WebSocket subprotocol
because that is the only client-controlled handshake header available to a browser.

No terminal byte is logged, journalled, or persisted anywhere in this module.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import secrets
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from punty.api.auth import CSRF_HEADER, SESSION_COOKIE, OperatorAuth
from punty.domain import StrictModel
from punty.errors import PuntyError
from punty.execution.pty import (
    DEFAULT_SHELL,
    PTY_PROTOCOL,
    PtyError,
    PtySession,
    PtySessionManager,
)

router = APIRouter(prefix="/api/v1", tags=["interactive-sessions"])
websocket_router = APIRouter(prefix="/api/v1")

#: A client offering the CSRF token as a subprotocol uses this prefix.
CSRF_SUBPROTOCOL_PREFIX = "harness.csrf."

#: Ceiling on one inbound WebSocket frame, in decoded characters. Terminal input is
#: keystrokes; anything larger is either a paste that must be split or an attempt to make
#: the server buffer. The authoritative payload bound is ``PtyLimits.max_input_frame_bytes``
#: applied to the decoded bytes; this is the cheap outer guard. Bounding what the ASGI
#: server will read into memory in the first place is the server's ``ws_max_size``.
MAX_FRAME_BYTES = 16 * 1024

#: Close codes. 1000 normal, 1008 policy violation, 1011 internal.
CLOSE_NORMAL = 1000
CLOSE_POLICY = 1008
CLOSE_INTERNAL = 1011


class PtySessionsView(StrictModel):
    sessions: list[dict[str, Any]]
    limits: dict[str, Any]


class PtyHealthView(StrictModel):
    health: dict[str, Any]


def _manager(scope: Request | WebSocket) -> PtySessionManager:
    """Resolve the session manager the application lifespan installed.

    It lives on ``app.state`` rather than on :class:`AppState` so that this feature adds
    no field to the shared application-state dataclass.
    """

    manager = getattr(scope.app.state, "pty", None)
    if not isinstance(manager, PtySessionManager):
        raise HTTPException(
            status_code=503, detail="interactive sandbox sessions are not initialized"
        )
    return manager


# --------------------------------------------------------------------------- REST


@router.get("/workspaces/{workspace_id}/pty/sessions", response_model=PtySessionsView)
async def list_sessions(workspace_id: str, request: Request) -> PtySessionsView:
    manager = _manager(request)
    return PtySessionsView(
        sessions=[view.as_dict() for view in manager.list(workspace_id)],
        limits=manager.limits_view(),
    )


@router.delete("/workspaces/{workspace_id}/pty/sessions/{session_id}", status_code=204)
async def close_session(workspace_id: str, session_id: str, request: Request) -> None:
    manager = _manager(request)
    session = manager.get(session_id)
    if session is None or session.workspace_id != workspace_id:
        raise HTTPException(status_code=404, detail="interactive session not found")
    await manager.close(session_id, "operator_closed")


@router.get("/system/pty/health", response_model=PtyHealthView)
async def pty_health(request: Request) -> PtyHealthView:
    manager = _manager(request)
    return PtyHealthView(health=await manager.health())


# ----------------------------------------------------------------------- transport


def _operator_auth(websocket: WebSocket) -> OperatorAuth:
    value = getattr(websocket.app.state, "operator_auth", None)
    if not isinstance(value, OperatorAuth):
        raise RuntimeError("operator authentication is not initialized")
    return value


def _offered_protocols(websocket: WebSocket) -> list[str]:
    raw = websocket.headers.get("sec-websocket-protocol", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _authenticate_socket(websocket: WebSocket) -> None:
    """Apply the operator boundary to a handshake, or raise :class:`PtyError`.

    Mirrors :func:`punty.api.auth.require_operator` for a scope FastAPI cannot
    hand that dependency, and is deliberately *stricter*: a WebSocket is a long-lived
    mutating channel, so the cookie path always requires both an allowed ``Origin`` and
    the session CSRF token, with no read-only exemption.
    """

    auth = _operator_auth(websocket)
    if not auth.enabled:
        return
    header = websocket.headers.get("authorization", "")
    scheme, _, credential = header.partition(" ")
    if scheme.lower() == "bearer" and credential and auth.authenticate_token(credential.strip()):
        return
    session = auth.get_session(websocket.cookies.get(SESSION_COOKIE))
    if session is None:
        raise PtyError("unauthenticated", "operator authentication required")
    origin = websocket.headers.get("origin")
    if origin is not None and origin.rstrip("/") not in auth.allowed_origins:
        raise PtyError("forbidden_origin", "request origin is not allowed")
    offered = _offered_protocols(websocket)
    supplied = next(
        (
            item.removeprefix(CSRF_SUBPROTOCOL_PREFIX)
            for item in offered
            if item.startswith(CSRF_SUBPROTOCOL_PREFIX)
        ),
        None,
    ) or websocket.headers.get(CSRF_HEADER.lower())
    if not supplied or not secrets.compare_digest(supplied, session.csrf_token):
        raise PtyError(
            "missing_csrf",
            f"a cookie-authenticated socket must offer the {CSRF_SUBPROTOCOL_PREFIX}<token> "
            f"subprotocol or the {CSRF_HEADER} header",
        )


async def _refuse(websocket: WebSocket, error: PtyError) -> None:
    """Refuse before ``accept``, which Starlette renders as an HTTP 403 handshake denial."""

    with contextlib.suppress(RuntimeError):
        await websocket.close(code=CLOSE_POLICY, reason=error.code[:100])


async def _send(websocket: WebSocket, message: dict[str, Any]) -> None:
    if websocket.client_state is not WebSocketState.CONNECTED:
        raise WebSocketDisconnect(CLOSE_NORMAL)
    await websocket.send_text(json.dumps(message, ensure_ascii=False, separators=(",", ":")))


async def _pump_output(websocket: WebSocket, session: PtySession) -> None:
    async for chunk in session.output():
        await _send(
            websocket,
            {"type": "output", "data": base64.b64encode(chunk).decode("ascii")},
        )


async def _pump_input(websocket: WebSocket, session: PtySession) -> str:
    """Consume client frames until the client leaves. Returns the termination reason."""

    while True:
        raw = await websocket.receive_text()
        if len(raw) > MAX_FRAME_BYTES:
            await _send(
                websocket,
                {
                    "type": "error",
                    "code": "frame_too_large",
                    "detail": f"a client frame may carry at most {MAX_FRAME_BYTES} characters",
                },
            )
            return "operator_closed"
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            await _send(
                websocket,
                {"type": "error", "code": "invalid_json", "detail": "frame is not JSON"},
            )
            continue
        if not isinstance(message, dict):
            await _send(
                websocket,
                {
                    "type": "error",
                    "code": "invalid_message",
                    "detail": "frame must be a JSON object",
                },
            )
            continue
        kind = message.get("type")
        try:
            if kind == "input":
                data = message.get("data")
                if not isinstance(data, str):
                    raise PtyError("invalid_message", "input.data must be base64 text")
                try:
                    decoded = base64.b64decode(data, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise PtyError("invalid_base64", "input.data is not valid base64") from exc
                await session.write(decoded)
            elif kind == "resize":
                cols = message.get("cols")
                rows = message.get("rows")
                # `bool` is an `int` in Python: without this, {"cols": true} would resize
                # the terminal to one column rather than being rejected.
                if (
                    not isinstance(cols, int)
                    or not isinstance(rows, int)
                    or isinstance(cols, bool)
                    or isinstance(rows, bool)
                ):
                    raise PtyError(
                        "invalid_message", "resize.cols and resize.rows must be integers"
                    )
                await session.resize(cols, rows)
                await _send(websocket, {"type": "resized", "cols": cols, "rows": rows})
            elif kind == "ping":
                await _send(websocket, {"type": "pong"})
            elif kind == "close":
                return "operator_closed"
            else:
                raise PtyError("unknown_message", f"unsupported message type {kind!r}")
        except PtyError as error:
            await _send(
                websocket,
                {"type": "error", "code": error.code, "detail": error.detail},
            )
            if error.code in {"session_closed", "input_limit_exceeded", "input_stalled"}:
                return error.code


@websocket_router.websocket("/workspaces/{workspace_id}/pty")
async def pty_socket(
    websocket: WebSocket,
    workspace_id: str,
    run_id: Annotated[str | None, Query()] = None,
    agent_instance_id: Annotated[str | None, Query()] = None,
    shell: Annotated[str, Query(max_length=32)] = DEFAULT_SHELL,
    cols: Annotated[int, Query(ge=1, le=500)] = 80,
    rows: Annotated[int, Query(ge=1, le=200)] = 24,
    read_only: Annotated[bool, Query()] = False,
) -> None:
    try:
        _authenticate_socket(websocket)
    except PtyError as error:
        await _refuse(websocket, error)
        return

    try:
        manager = _manager(websocket)
    except HTTPException as error:
        await _refuse(websocket, PtyError("unavailable", str(error.detail)))
        return

    # Admission — trust, authority and every limit — is decided before the handshake is
    # accepted, so a refused session never reaches a state where it could emit output.
    try:
        session = await manager.open(
            workspace_id=workspace_id,
            run_id=run_id,
            agent_instance_id=agent_instance_id,
            shell=shell,
            cols=cols,
            rows=rows,
            read_only=read_only,
        )
    except PtyError as error:
        await _refuse(websocket, error)
        return
    except PuntyError as error:
        await _refuse(websocket, PtyError(error.code, error.detail))
        return

    subprotocol = PTY_PROTOCOL if PTY_PROTOCOL in _offered_protocols(websocket) else None
    try:
        await websocket.accept(subprotocol=subprotocol)
    except BaseException:
        await manager.close(session.session_id, "client_disconnect")
        raise

    reason = "client_disconnect"
    try:
        view = session.view()
        await _send(
            websocket,
            {
                "type": "opened",
                "session_id": view.session_id,
                "execution_id": view.execution_id,
                "workspace_id": view.workspace_id,
                "container": view.container,
                "image": view.image,
                "image_id": view.image_id,
                "shell": view.shell,
                "access": view.access,
                "cols": view.cols,
                "rows": view.rows,
                "protocol": PTY_PROTOCOL,
                "limits": manager.limits_view(),
            },
        )
        outbound: asyncio.Task[None] = asyncio.create_task(_pump_output(websocket, session))
        inbound: asyncio.Task[str] = asyncio.create_task(_pump_input(websocket, session))
        done, pending = await asyncio.wait({outbound, inbound}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if outbound in done:
            # The PTY reached EOF or the session was already torn down, so the session's
            # own reason is authoritative for the exit frame.
            reason = session.reason or "exited"
            with contextlib.suppress(WebSocketDisconnect, asyncio.CancelledError):
                outbound.result()
        elif inbound in done:
            try:
                reason = inbound.result()
            except (WebSocketDisconnect, asyncio.CancelledError):
                reason = "client_disconnect"
    except WebSocketDisconnect:
        reason = "client_disconnect"
    finally:
        # Unconditional: a dropped client must never outlive its container. ``shield``
        # keeps teardown running even when this handler itself is being cancelled.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(manager.close(session.session_id, reason))

    final = session.view()
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        await _send(
            websocket,
            {
                "type": "exit",
                "session_id": final.session_id,
                "reason": final.reason,
                "exit_code": final.exit_code,
                "bytes_in": final.bytes_in,
                "bytes_out": final.bytes_out,
                "output_frames": final.output_frames,
                "resizes": final.resizes,
            },
        )
    with contextlib.suppress(RuntimeError):
        await websocket.close(code=CLOSE_NORMAL)


__all__ = ["CSRF_SUBPROTOCOL_PREFIX", "router", "websocket_router"]
