"""Inbound body ceiling and rate limiting.

The application shipped with exactly one middleware (CORS). Nothing bounded a
request body, and nothing rate limited anything — while the error map already
promised a ``429: rate_limited`` the service could never produce.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from punty.api.guards import BodySizeLimitMiddleware, RateLimitMiddleware


class _Clock:
    """Deterministic monotonic clock, so refill is tested rather than slept through."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _ok_app(scope, receive, send) -> None:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        if not message.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _client(app) -> TestClient:
    return TestClient(app)


# --- body ceiling ------------------------------------------------------------------


def test_an_oversized_declared_body_is_refused_before_transfer() -> None:
    client = _client(BodySizeLimitMiddleware(_ok_app, max_bytes=1_000))
    response = client.post("/anything", content=b"x" * 5_000)
    assert response.status_code == 413
    assert response.json()["code"] == "content_too_large"
    assert response.headers["content-type"] == "application/problem+json"


def test_a_body_within_the_ceiling_passes_through() -> None:
    client = _client(BodySizeLimitMiddleware(_ok_app, max_bytes=1_000))
    assert client.post("/anything", content=b"x" * 900).status_code == 200


def test_a_lying_content_length_cannot_bypass_the_ceiling() -> None:
    """A chunked or mis-declared body is caught while streaming, not on its header."""

    def chunks():
        for _ in range(10):
            yield b"x" * 500

    client = _client(BodySizeLimitMiddleware(_ok_app, max_bytes=1_000))
    response = client.post("/anything", content=chunks())
    assert response.status_code == 413


def test_a_malformed_content_length_is_refused() -> None:
    client = _client(BodySizeLimitMiddleware(_ok_app, max_bytes=1_000))
    response = client.post("/anything", content=b"x", headers={"content-length": "abc"})
    assert response.status_code in {400, 413}


def test_streaming_upload_routes_keep_their_own_larger_bound() -> None:
    """workspace_files enforces MAX_UPLOAD_BYTES during the stream, which is stronger.

    The exemption is granted to one method and one anchored path, not to a suffix:
    a suffix match let the caller opt out of the ceiling by inventing a path that
    ended in ``/files`` and routed nowhere.
    """

    client = _client(BodySizeLimitMiddleware(_ok_app, max_bytes=10))
    upload = client.post("/api/v1/workspaces/ws_1/files/upload", content=b"x" * 5_000)
    assert upload.status_code == 200
    assert client.post("/api/v1/other", content=b"x" * 5_000).status_code == 413
    # Not the upload route, however closely it is spelled.
    assert client.post("/api/v1/workspaces/ws_1/files", content=b"x" * 5_000).status_code == 413
    assert client.post("/anything/at/all/files/upload", content=b"x" * 5_000).status_code == 413
    assert (
        client.put("/api/v1/workspaces/ws_1/files/upload", content=b"x" * 5_000).status_code == 413
    )


# --- rate limiting -----------------------------------------------------------------


def test_the_burst_is_allowed_then_further_requests_are_refused() -> None:
    clock = _Clock()
    app = RateLimitMiddleware(_ok_app, requests_per_second=1, burst=3, clock=clock)
    client = _client(app)

    assert [client.get("/x").status_code for _ in range(3)] == [200, 200, 200]
    refused = client.get("/x")
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"
    assert int(refused.headers["retry-after"]) >= 1


def test_tokens_refill_over_time() -> None:
    clock = _Clock()
    client = _client(RateLimitMiddleware(_ok_app, requests_per_second=2, burst=1, clock=clock))

    assert client.get("/x").status_code == 200
    assert client.get("/x").status_code == 429
    clock.advance(0.5)  # exactly one token at 2/s
    assert client.get("/x").status_code == 200


def test_a_limit_of_zero_disables_the_guard() -> None:
    client = _client(RateLimitMiddleware(_ok_app, requests_per_second=0, burst=1))
    assert all(client.get("/x").status_code == 200 for _ in range(25))


def test_distinct_sessions_get_distinct_buckets() -> None:
    """One operator must not be able to starve another sharing an address.

    Only sessions the service actually issued get their own bucket; the resolver is
    what tells the two apart. Without one, a cookie value is just a string the
    caller chose, and honouring it hands out unlimited buckets.
    """

    clock = _Clock()
    app = RateLimitMiddleware(
        _ok_app,
        requests_per_second=1,
        burst=1,
        clock=clock,
        session_lookup={"aaa", "bbb"}.__contains__,
    )
    client = _client(app)

    first = {"Cookie": "harness_session=aaa"}
    second = {"Cookie": "harness_session=bbb"}
    assert client.get("/x", headers=first).status_code == 200
    assert client.get("/x", headers=first).status_code == 429
    assert client.get("/x", headers=second).status_code == 200


def test_the_bucket_map_is_bounded() -> None:
    """It is keyed by attacker-supplied input; unbounded growth would be the bug."""

    app = RateLimitMiddleware(_ok_app, requests_per_second=1000, burst=1000)
    app.MAX_TRACKED_CLIENTS = 16
    for index in range(500):
        app._consume(f"session:{index}")
    assert len(app._buckets) <= 16


@pytest.mark.parametrize("scope_type", ["websocket", "lifespan"])
def test_non_http_scopes_are_passed_through(scope_type: str) -> None:
    """An interactive shell is one long-lived connection, not a stream of requests."""

    seen: list[str] = []

    async def recorder(scope, receive, send) -> None:
        seen.append(scope["type"])

    import asyncio

    limiter = RateLimitMiddleware(recorder, requests_per_second=0.0001, burst=1)
    body = BodySizeLimitMiddleware(recorder, max_bytes=1)

    async def drive() -> None:
        for app in (limiter, body):
            await app({"type": scope_type, "headers": []}, None, None)

    asyncio.run(drive())
    assert seen == [scope_type, scope_type]
