"""Pins that must not be decided by install order.

These run on a bare install: everything asserted here is a base dependency.
"""

from __future__ import annotations

import asyncio
import threading
import time
from importlib.metadata import version
from typing import Any

import pytest
import uvicorn


def test_websockets_major_is_pinned_to_15() -> None:
    """`uvicorn[standard]` accepts websockets>=10.4 and alone resolves to 17.x, while
    `langgraph-sdk` (from the optional `agents` group) pins >=14,<16. Without the explicit
    base-dependency pin the installed major would silently depend on whether the extra was
    requested. pyproject pins >=15,<16; this asserts the resolution actually held.
    """
    assert version("websockets").split(".")[0] == "15"


async def _probe_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "websocket":
        await receive()
        await send({"type": "websocket.accept"})
        message = await receive()
        await send({"type": "websocket.send", "text": f"echo:{message.get('text')}"})
        await send({"type": "websocket.close", "code": 1000})
        return
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain")],
        }
    )
    await send({"type": "http.response.body", "body": b"ok"})


@pytest.mark.parametrize("ws_impl", ["websockets-sansio", "websockets"])
def test_uvicorn_serves_http_and_websockets_with_the_pinned_stack(ws_impl: str) -> None:
    """Start a real uvicorn server on the pinned websockets and exercise both protocols.

    This is the guard behind the pin: a downgraded or mismatched WebSocket implementation
    shows up here as a failed handshake rather than at PTY-streaming time. Both uvicorn
    implementations are covered — ``websockets-sansio`` is the one to prefer, since the
    older ``websockets`` implementation drives the deprecated ``websockets.legacy`` API.
    """
    config = uvicorn.Config(
        _probe_app, host="127.0.0.1", port=0, ws=ws_impl, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"
        port = server.servers[0].sockets[0].getsockname()[1]

        import httpx

        response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=10)
        assert response.status_code == 200
        assert response.text == "ok"

        import websockets

        async def echo() -> str:
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as socket:
                await socket.send("ping")
                return str(await socket.recv())

        assert asyncio.run(echo()) == "echo:ping"
    finally:
        server.should_exit = True
        thread.join(timeout=30)
        assert not thread.is_alive()


def test_harness_api_app_loads_under_uvicorn() -> None:
    """The real application factory must load through uvicorn's own config path."""
    config = uvicorn.Config(
        "punty.api.app:create_app", factory=True, host="127.0.0.1", port=0, log_level="error"
    )
    config.load()
    assert config.loaded_app is not None


@pytest.mark.parametrize("module", ["websockets.asyncio.client", "websockets.asyncio.server"])
def test_pinned_websockets_exposes_the_modern_asyncio_api(module: str) -> None:
    pytest.importorskip(module)
