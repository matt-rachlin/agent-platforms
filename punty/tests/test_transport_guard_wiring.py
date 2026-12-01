"""The transport guards, exercised through the real application factory.

``tests/test_transport_guards.py`` builds each middleware by hand around a stub
ASGI app, which tests the classes but proves nothing about ``create_app``: both
``add_middleware`` lines could be deleted and every one of those tests would stay
green. Everything here goes through ``TestClient(create_app())`` so the wiring is
part of what is asserted, and the rate-limit identity is exercised against the
same ``OperatorAuth`` instance the application serves requests with.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def _app(monkeypatch: pytest.MonkeyPatch, **env: str) -> TestClient:
    from punty.api.app import create_app
    from punty.config import get_settings

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    return TestClient(create_app())


# --- rate limiting ------------------------------------------------------------------


def test_the_rate_limiter_actually_refuses_through_the_real_application(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard is wired into create_app, not merely importable."""

    client = _app(
        monkeypatch,
        PUNTY_RATE_LIMIT_RPS="1",
        PUNTY_RATE_LIMIT_BURST="3",
    )
    with client:
        codes = [client.get("/api/v1/health").status_code for _ in range(8)]

    assert codes[:3] == [200, 200, 200]
    assert codes[-1] == 429


def test_a_forged_session_cookie_cannot_mint_unlimited_rate_limit_buckets(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bypass: one fresh cookie value per request used to defeat the limiter.

    Every request presented an identity the limiter had never seen, so every
    request was served from a brand-new full bucket. Nothing in the cookie is
    verified by the transport, so the value has to earn its keying by resolving to
    a session the service issued.
    """

    client = _app(
        monkeypatch,
        PUNTY_RATE_LIMIT_RPS="1",
        PUNTY_RATE_LIMIT_BURST="3",
    )
    with client:
        codes = [
            client.get(
                "/api/v1/health", headers={"Cookie": f"harness_session=forged-{index}"}
            ).status_code
            for index in range(20)
        ]

    assert codes[:3] == [200, 200, 200]
    assert set(codes[3:]) == {429}


def test_a_forged_cookie_flood_cannot_reset_another_callers_bucket(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhausting the bucket map must not hand a throttled caller a fresh burst.

    Under least-recently-used eviction the cap was itself the bypass: flush the map
    and the victim's spent bucket was gone, so its next request started full again.
    """

    client = _app(
        monkeypatch,
        PUNTY_RATE_LIMIT_RPS="0.01",
        PUNTY_RATE_LIMIT_BURST="2",
    )
    with client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/health").status_code == 429

        limiter = _limiter(client)
        limiter.MAX_TRACKED_CLIENTS = 4
        for index in range(50):
            limiter._consume(f"peer:10.0.0.{index}")

        assert client.get("/api/v1/health").status_code == 429


def test_a_real_operator_session_is_keyed_apart_from_the_shared_peer_bucket(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of the contract: a session the service issued is honoured.

    Keying every caller on the peer address would be safe but wrong — two operators
    behind one address would starve each other. A resolved session gets its own
    bucket; the same cookie value with one character changed does not.
    """

    token = "wiring-operator-token-" + "q" * 32
    client = _app(
        monkeypatch,
        PUNTY_AUTH_REQUIRED="true",
        PUNTY_OPERATOR_TOKEN=token,
        PUNTY_RATE_LIMIT_RPS="0.01",
        PUNTY_RATE_LIMIT_BURST="2",
    )
    with client:
        login = client.post("/api/v1/auth/session", json={"token": token})
        assert login.status_code == 200, login.text
        session_id = client.cookies["harness_session"]

        # The login itself spent one token from the peer bucket; spend the rest so
        # the peer identity is demonstrably exhausted.
        client.cookies.clear()
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/health").status_code == 429

        live = {"Cookie": f"harness_session={session_id}"}
        assert client.get("/api/v1/health", headers=live).status_code == 200
        tampered = {"Cookie": f"harness_session={session_id[:-1]}x"}
        assert client.get("/api/v1/health", headers=tampered).status_code == 429


def test_without_a_resolver_no_cookie_value_is_trusted() -> None:
    """The default has to be fail-closed, or a caller with no resolver is unlimited.

    Not routed through create_app because the point is the *absence* of wiring:
    a limiter constructed without a way to check a session must key on the peer,
    not on a string the caller chose.
    """

    from punty.api.guards import RateLimitMiddleware

    async def ok(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    client = TestClient(RateLimitMiddleware(ok, requests_per_second=0.01, burst=1))
    assert client.get("/x", headers={"Cookie": "harness_session=aaa"}).status_code == 200
    assert client.get("/x", headers={"Cookie": "harness_session=bbb"}).status_code == 429


def _limiter(client: TestClient):
    """The live RateLimitMiddleware instance inside the application's stack."""

    from punty.api.guards import RateLimitMiddleware

    node = client.app
    while node is not None:
        if isinstance(node, RateLimitMiddleware):
            return node
        node = getattr(node, "app", None) or getattr(node, "middleware_stack", None)
    raise AssertionError("RateLimitMiddleware is not in the application's stack")


# --- body ceiling -------------------------------------------------------------------


def test_the_body_ceiling_actually_refuses_through_the_real_application(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _app(
        monkeypatch,
        PUNTY_MAX_REQUEST_BYTES="512",
        PUNTY_RATE_LIMIT_RPS="1000",
        PUNTY_RATE_LIMIT_BURST="1000",
    )
    with client:
        response = client.post(
            "/api/v1/workspaces",
            content=b"x" * 5_000,
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 413
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "content_too_large"


def test_an_unrouted_path_ending_in_files_does_not_escape_the_body_ceiling(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exemption belongs to one route, not to any path a caller can spell.

    A suffix match handed the choice to the attacker: append ``/files`` and the
    ceiling did not apply, whether or not the path routed anywhere.
    """

    client = _app(
        monkeypatch,
        PUNTY_MAX_REQUEST_BYTES="512",
        PUNTY_RATE_LIMIT_RPS="1000",
        PUNTY_RATE_LIMIT_BURST="1000",
    )
    with client:
        forged = client.post("/api/v1/anything/at/all/files", content=b"x" * 5_000)
        listing = client.post(
            "/api/v1/workspaces/ws_1/files",
            content=b"x" * 5_000,
            headers={"content-type": "application/json"},
        )

    assert forged.status_code == 413
    assert listing.status_code == 413
