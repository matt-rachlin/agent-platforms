"""Transport evidence for the interactive-shell WebSocket.

The auth matrix runs everywhere. The end-to-end tests drive a real uvicorn server, a
real WebSocket client, and a real rootless Podman container, and skip cleanly when the
worker image is absent.

The property that matters most here is negative: the WebSocket route is the one route in
the application mounted without the ``Depends(require_operator)`` list, because FastAPI
cannot inject a ``Request`` into a WebSocket scope. These tests assert that the route
authenticates anyway, and that the exemption cannot quietly grow into an unauthenticated
REST surface.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.routing import APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from punty.api.routers.pty import CSRF_SUBPROTOCOL_PREFIX, websocket_router
from punty.execution.pty import PTY_PROTOCOL
from tests.sandbox_helpers import pinned_image_reference

PODMAN = shutil.which("podman")
IMAGE = os.getenv("PUNTY_PODMAN_TEST_IMAGE", "localhost/punty-worker:dev")
OPERATOR_TOKEN = "pty-operator-token-" + "z" * 32
ORIGIN = "http://127.0.0.1:5180"


def _image_present() -> bool:
    if PODMAN is None:
        return False
    try:
        return (
            subprocess.run(
                [PODMAN, "image", "exists", IMAGE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


IMAGE_PRESENT = _image_present()
requires_podman = pytest.mark.skipif(
    not IMAGE_PRESENT, reason=f"rootless podman with {IMAGE} is required"
)


def ah_containers() -> set[str]:
    if PODMAN is None:
        return set()
    out = subprocess.run(
        [PODMAN, "ps", "-a", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return {line.strip() for line in out.splitlines() if line.strip().startswith("ah-")}


def container_exists(name: str) -> bool:
    if PODMAN is None:
        return False
    return (
        subprocess.run(
            [PODMAN, "container", "exists", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


@pytest.fixture(scope="module", autouse=True)
def preexisting_ah_containers() -> set[str]:
    return ah_containers()


@pytest.fixture()
def secured_env(harness_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "true")
    monkeypatch.setenv("PUNTY_OPERATOR_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setenv("PUNTY_CORS_ORIGINS", ORIGIN)
    monkeypatch.setenv("PUNTY_PODMAN_EXECUTOR_ENABLED", "true" if IMAGE_PRESENT else "false")
    # The preflight requires an immutable reference; resolve the tag rather than
    # weakening the check. See tests/conftest.py::pinned_image_reference.
    monkeypatch.setenv("PUNTY_PODMAN_IMAGE", pinned_image_reference(IMAGE))
    from punty.config import get_settings

    get_settings.cache_clear()
    yield harness_env
    get_settings.cache_clear()


@pytest.fixture()
def client(secured_env: Path) -> Iterator[TestClient]:
    from punty.api.app import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def bearer() -> dict[str, str]:
    return {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


def make_workspace(client: TestClient) -> str:
    response = client.post("/api/v1/workspaces", json={"name": "pty-transport"}, headers=bearer())
    assert response.status_code in (200, 201), response.text
    return str(response.json()["id"])


# --------------------------------------------------------------------- route shape


def test_the_websocket_router_carries_websocket_routes_only() -> None:
    """The auth exemption must never become an unauthenticated REST surface."""

    assert websocket_router.routes, "the websocket router lost its route"
    for route in websocket_router.routes:
        assert isinstance(route, APIWebSocketRoute), (
            f"{route} is not a WebSocket route; it would be mounted without "
            "Depends(require_operator)"
        )


def flatten_routes(routes: Any) -> list[Any]:
    """FastAPI 0.139 keeps included routers nested behind ``_IncludedRouter`` wrappers
    rather than copying their routes onto the application, so route inspection has to
    descend through ``original_router`` as well as any plain ``routes`` attribute."""

    found: list[Any] = []
    for route in routes:
        included = getattr(route, "original_router", None)
        nested = getattr(included, "routes", None) or getattr(route, "routes", None)
        if nested:
            found.extend(flatten_routes(nested))
        else:
            found.append(route)
    return found


def test_only_the_pty_socket_is_mounted_without_the_operator_dependency(
    secured_env: Path,
) -> None:
    from starlette.routing import WebSocketRoute

    from punty.api.app import create_app

    app = create_app()
    websocket_paths = {
        route.path
        for route in flatten_routes(app.routes)
        if isinstance(route, APIWebSocketRoute | WebSocketRoute)
    }
    assert websocket_paths == {"/api/v1/workspaces/{workspace_id}/pty"}


# ------------------------------------------------------------------------- auth


def expect_handshake_refused(client: TestClient, **kwargs: Any) -> None:
    """A refusal happens *before* ``accept``, which the client sees as a failed upgrade."""

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/api/v1/workspaces/ws_missing/pty", **kwargs),
    ):
        pass


def test_websocket_is_refused_without_any_credential(client: TestClient) -> None:
    expect_handshake_refused(client)


def test_websocket_is_refused_with_a_wrong_bearer_token(client: TestClient) -> None:
    expect_handshake_refused(client, headers={"Authorization": "Bearer " + "w" * 48})


def test_cookie_session_without_csrf_is_refused(client: TestClient) -> None:
    session = client.post("/api/v1/auth/session", json={"token": OPERATOR_TOKEN})
    assert session.status_code == 200

    expect_handshake_refused(client, headers={"Origin": ORIGIN})


def test_cookie_session_from_a_foreign_origin_is_refused(client: TestClient) -> None:
    session = client.post("/api/v1/auth/session", json={"token": OPERATOR_TOKEN}).json()

    expect_handshake_refused(
        client,
        headers={"Origin": "https://evil.example"},
        subprotocols=[PTY_PROTOCOL, CSRF_SUBPROTOCOL_PREFIX + session["csrf_token"]],
    )


def test_cookie_session_with_a_forged_csrf_token_is_refused(client: TestClient) -> None:
    client.post("/api/v1/auth/session", json={"token": OPERATOR_TOKEN})

    expect_handshake_refused(
        client,
        headers={"Origin": ORIGIN},
        subprotocols=[PTY_PROTOCOL, CSRF_SUBPROTOCOL_PREFIX + "forged"],
    )


def test_rest_session_routes_require_the_operator(client: TestClient) -> None:
    for method, path in (
        ("get", "/api/v1/workspaces/ws_missing/pty/sessions"),
        ("delete", "/api/v1/workspaces/ws_missing/pty/sessions/pty_1"),
        ("get", "/api/v1/system/pty/health"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 401, (method, path, response.text)


def test_rest_health_reports_the_posture_to_an_authenticated_operator(
    client: TestClient,
) -> None:
    response = client.get("/api/v1/system/pty/health", headers=bearer())
    assert response.status_code == 200
    health = response.json()["health"]
    assert health["content_persisted"] is False
    assert health["limits"]["protocol"] == PTY_PROTOCOL
    assert set(health["limits"]["shells"]) == {"bash", "sh"}
    assert health["backend"]["network_profiles"] == ["deny"]


def test_an_authenticated_socket_still_fails_a_nonexistent_workspace(
    client: TestClient,
) -> None:
    """Authentication is not authorization: the workspace boundary still applies."""

    expect_handshake_refused(client, headers=bearer())


# ------------------------------------------------------------------ real transport


class LiveServer:
    """A real uvicorn instance, so client disconnects are real socket drops."""

    def __init__(self, app: Any) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        self.config = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="error", ws="websockets-sansio"
        )
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> LiveServer:
        self.thread.start()
        deadline = time.monotonic() + 60
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert self.server.started, "uvicorn did not start"
        return self

    def __exit__(self, *_: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=60)

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


async def read_until(socket_client: Any, predicate: Any, timeout: float = 60.0) -> list[dict]:
    frames: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(socket_client.recv(), timeout=deadline - time.monotonic())
        message = json.loads(raw)
        frames.append(message)
        if predicate(message, frames):
            return frames
    raise AssertionError(f"condition never met; frames={frames}")


def decoded_output(frames: list[dict]) -> str:
    return "".join(
        base64.b64decode(frame["data"]).decode("utf-8", "replace")
        for frame in frames
        if frame.get("type") == "output"
    )


@requires_podman
def test_end_to_end_echo_resize_and_clean_exit_over_a_real_socket(
    secured_env: Path,
) -> None:
    import httpx
    import websockets

    from punty.api.app import create_app

    with LiveServer(create_app()) as server:
        workspace = httpx.post(
            f"{server.http_url}/api/v1/workspaces",
            json={"name": "pty-e2e"},
            headers=bearer(),
            timeout=30,
        ).json()["id"]

        async def scenario() -> tuple[list[dict], str]:
            url = f"{server.ws_url}/api/v1/workspaces/{workspace}/pty?cols=80&rows=24"
            async with websockets.connect(
                url,
                additional_headers=bearer(),
                subprotocols=[PTY_PROTOCOL],
                max_size=2 * 1024 * 1024,
            ) as connection:
                assert connection.subprotocol == PTY_PROTOCOL
                frames = await read_until(
                    connection, lambda message, _: message["type"] == "opened"
                )
                opened = frames[0]
                assert opened["protocol"] == PTY_PROTOCOL
                assert opened["access"] == "rw"
                container = opened["container"]
                assert container.startswith("ah-")

                await read_until(connection, lambda _, all_: "$" in decoded_output(all_))

                await connection.send(
                    json.dumps(
                        {
                            "type": "input",
                            "data": base64.b64encode(b"echo HELLO_OVER_WS_$((6*7))\n").decode(),
                        }
                    )
                )
                await read_until(
                    connection,
                    lambda _, all_: "HELLO_OVER_WS_42" in decoded_output(all_),
                )

                await connection.send(json.dumps({"type": "resize", "cols": 132, "rows": 40}))
                await read_until(connection, lambda message, _: message["type"] == "resized")
                await connection.send(
                    json.dumps(
                        {
                            "type": "input",
                            "data": base64.b64encode(b"stty size\n").decode(),
                        }
                    )
                )
                await read_until(connection, lambda _, all_: "40 132" in decoded_output(all_))

                await connection.send(
                    json.dumps({"type": "input", "data": base64.b64encode(b"exit\n").decode()})
                )
                final = await read_until(connection, lambda message, _: message["type"] == "exit")
                return final, container

        frames, container = asyncio.run(scenario())

    exit_frame = frames[-1]
    assert exit_frame["reason"] == "exited"
    assert exit_frame["exit_code"] == 0
    assert exit_frame["resizes"] == 1
    assert exit_frame["bytes_out"] > 0
    assert not container_exists(container)


@requires_podman
def test_a_dropped_client_socket_tears_the_container_down(secured_env: Path) -> None:
    """A real socket drop mid-command must not leave a container running."""

    import httpx
    import websockets

    from punty.api.app import create_app

    with LiveServer(create_app()) as server:
        workspace = httpx.post(
            f"{server.http_url}/api/v1/workspaces",
            json={"name": "pty-drop"},
            headers=bearer(),
            timeout=30,
        ).json()["id"]

        async def scenario() -> str:
            url = f"{server.ws_url}/api/v1/workspaces/{workspace}/pty"
            connection = await websockets.connect(
                url, additional_headers=bearer(), subprotocols=[PTY_PROTOCOL]
            )
            frames = await read_until(connection, lambda message, _: message["type"] == "opened")
            container = frames[0]["container"]
            await read_until(connection, lambda _, all_: "$" in decoded_output(all_))
            await connection.send(
                json.dumps({"type": "input", "data": base64.b64encode(b"sleep 600\n").decode()})
            )
            await asyncio.sleep(1.0)
            assert container_exists(container)
            # Drop the transport without any protocol-level goodbye.
            await connection.close(code=1001)
            return container

        container = asyncio.run(scenario())

        deadline = time.monotonic() + 60
        while container_exists(container) and time.monotonic() < deadline:
            time.sleep(0.25)

    assert not container_exists(container), "a dropped client leaked its container"


@requires_podman
def test_oversized_and_malformed_frames_are_refused_without_killing_the_shell(
    secured_env: Path,
) -> None:
    import httpx
    import websockets

    from punty.api.app import create_app

    with LiveServer(create_app()) as server:
        workspace = httpx.post(
            f"{server.http_url}/api/v1/workspaces",
            json={"name": "pty-frames"},
            headers=bearer(),
            timeout=30,
        ).json()["id"]

        async def scenario() -> tuple[list[dict], str]:
            url = f"{server.ws_url}/api/v1/workspaces/{workspace}/pty"
            async with websockets.connect(
                url, additional_headers=bearer(), subprotocols=[PTY_PROTOCOL]
            ) as connection:
                frames = await read_until(
                    connection, lambda message, _: message["type"] == "opened"
                )
                container = frames[0]["container"]
                await read_until(connection, lambda _, all_: "$" in decoded_output(all_))

                await connection.send("this is not json")
                errors = await read_until(
                    connection,
                    lambda message, _: message.get("code") == "invalid_json",
                )

                await connection.send(json.dumps({"type": "input", "data": "!!not base64!!"}))
                errors += await read_until(
                    connection,
                    lambda message, _: message.get("code") == "invalid_base64",
                )

                await connection.send(json.dumps({"type": "resize", "cols": 99999, "rows": 1}))
                errors += await read_until(
                    connection,
                    lambda message, _: message.get("code") == "invalid_resize",
                )

                await connection.send(json.dumps({"type": "wat"}))
                errors += await read_until(
                    connection,
                    lambda message, _: message.get("code") == "unknown_message",
                )

                # The shell survived every one of them.
                await connection.send(
                    json.dumps(
                        {
                            "type": "input",
                            "data": base64.b64encode(b"echo STILL_ALIVE_$((2+3))\n").decode(),
                        }
                    )
                )
                alive = await read_until(
                    connection, lambda _, all_: "STILL_ALIVE_5" in decoded_output(all_)
                )
                assert alive
                await connection.send(json.dumps({"type": "close"}))
                await read_until(connection, lambda message, _: message["type"] == "exit")
                return errors, container

        errors, container = asyncio.run(scenario())

    codes = {frame.get("code") for frame in errors if frame.get("type") == "error"}
    assert {"invalid_json", "invalid_base64", "invalid_resize", "unknown_message"} <= codes
    assert not container_exists(container)


def test_no_leftover_ah_containers(preexisting_ah_containers: set[str]) -> None:
    leaked = ah_containers() - preexisting_ah_containers
    assert leaked == set(), f"the transport leaked containers: {sorted(leaked)}"
