"""Transport guards: request body ceiling and inbound rate limiting.

The application previously had exactly one middleware (CORS). Nothing bounded a
request body, so any endpoint would buffer whatever a client sent, and nothing
rate limited anything — while ``_PROBLEM_CODES`` mapped ``429: rate_limited``, a
status the service could never actually produce. The only 429 handling in the
codebase was *outbound* provider backpressure.

Both guards are implemented as raw ASGI rather than ``BaseHTTPMiddleware`` so an
oversized body is refused *before* it is read into memory, which is the entire
point of having a ceiling.

Neither guard applies to WebSocket scopes: an interactive shell is one long-lived
connection whose framing is bounded by the PTY session limits, not by HTTP body
size, and charging it a token per frame would be meaningless.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Requests that stream a bounded body themselves and must not be second-guessed by a
#: global ceiling. ``workspace_files`` enforces MAX_UPLOAD_BYTES *during* the stream,
#: which is a stronger guarantee than a Content-Length check.
#:
#: Anchored on the whole path and paired with a method, not matched as a suffix. A
#: suffix match let the *caller* choose whether the ceiling applied: ``POST
#: /anything/at/all/files`` ended in an exempt suffix, routed to nothing, and carried
#: an unbounded body past the guard. Only one route in the application streams its own
#: bounded upload, so only that one route is named here.
STREAMING_UPLOAD_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"/api/v1/workspaces/[^/]+/files/upload/?")),
)


def _problem(
    status: int,
    code: str,
    detail: str,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[bytes, list[tuple[bytes, bytes]]]:
    body = (
        b'{"type":"about:blank","title":"'
        + code.replace("_", " ").title().encode()
        + b'","status":'
        + str(status).encode()
        + b',"detail":"'
        + detail.encode()
        + b'","code":"'
        + code.encode()
        + b'"}'
    )
    return body, [
        (b"content-type", b"application/problem+json"),
        (b"content-length", str(len(body)).encode()),
        *(headers or []),
    ]


class BodySizeLimitMiddleware:
    """Refuse request bodies above ``max_bytes``.

    Enforced twice on purpose: ``Content-Length`` is checked first so an honest
    client is rejected without transferring anything, and the streamed bytes are
    counted as they arrive so a chunked or lying client cannot bypass the ceiling.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        exempt_routes: Iterable[tuple[str, re.Pattern[str]]] = STREAMING_UPLOAD_ROUTES,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.exempt_routes = tuple(exempt_routes)

    def _exempt(self, scope: Scope) -> bool:
        path = scope.get("path", "")
        method = str(scope.get("method", "")).upper()
        return any(
            method == exempt_method and pattern.fullmatch(path)
            for exempt_method, pattern in self.exempt_routes
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._exempt(scope):
            await self.app(scope, receive, send)
            return

        declared = _header(scope, b"content-length")
        if declared is not None:
            try:
                if int(declared) > self.max_bytes:
                    await _refuse(
                        send,
                        413,
                        "content_too_large",
                        f"Request body exceeds the {self.max_bytes} byte limit.",
                    )
                    return
            except ValueError:
                await _refuse(send, 400, "invalid_request", "Malformed Content-Length.")
                return

        observed = 0
        refused = False

        async def counting_receive() -> Message:
            nonlocal observed, refused
            message = await receive()
            if message["type"] == "http.request":
                observed += len(message.get("body", b""))
                if observed > self.max_bytes:
                    refused = True
                    # Starve the application of further body rather than feeding it a
                    # truncated one; the refusal below is what the client sees.
                    return {"type": "http.disconnect"}
            return message

        sent_response = False

        async def guarded_send(message: Message) -> None:
            nonlocal sent_response
            if refused and not sent_response:
                sent_response = True
                await _refuse(
                    send,
                    413,
                    "content_too_large",
                    f"Request body exceeds the {self.max_bytes} byte limit.",
                )
                return
            if refused:
                return
            sent_response = True
            await send(message)

        await self.app(scope, counting_receive, guarded_send)
        if refused and not sent_response:
            await _refuse(
                send,
                413,
                "content_too_large",
                f"Request body exceeds the {self.max_bytes} byte limit.",
            )


class RateLimitMiddleware:
    """Token bucket per caller.

    Identity is the operator session cookie *only when that cookie names a live
    session*, and the peer address otherwise. The distinction is the whole guard:
    keying on the raw cookie value meant any unauthenticated client minted a fresh
    full-burst bucket per request simply by incrementing a counter in a header, so
    the limiter refused nothing — including on ``POST /auth/session``, where it is
    the only brute-force defence. A session id is unguessable and is issued only
    after the operator token is presented, so requiring it to resolve restores the
    property the identity was supposed to have.

    Two memory properties follow, and both matter because the map is keyed by
    caller-influenced input:

    * The number of ``session:`` keys is bounded by the live session table, not by
      the number of distinct cookie values an attacker can invent.
    * Overflow *never* deletes a spent bucket. Least-recently-used eviction made
      the cap itself a rate-limit reset primitive: flush the map and the victim's
      next request was served from a fresh full bucket. Only fully refilled buckets
      are reclaimed (dropping one grants nothing, since a full bucket and an unseen
      one are the same state), and anything that still cannot be tracked is charged
      to a single shared bucket rather than waved through.
    """

    MAX_TRACKED_CLIENTS = 8_192

    #: Shared bucket for callers that arrive once the map is full. Not a valid
    #: ``session:``/``peer:`` key, so no caller can address it directly.
    OVERFLOW_IDENTITY = "overflow"

    def __init__(
        self,
        app: ASGIApp,
        *,
        requests_per_second: float,
        burst: int,
        clock: Callable[[], float] = time.monotonic,
        session_lookup: Callable[[str], bool] | None = None,
    ) -> None:
        self.app = app
        self.rate = max(0.0, requests_per_second)
        self.burst = max(1, burst)
        self.clock = clock
        # Absent a resolver there is no way to tell a real session from a forged
        # one, so no cookie is trusted. Fail closed: the cost is that operators
        # behind one address share a bucket, not that the limiter stops working.
        self._session_lookup = session_lookup
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        # A bucket needs burst/rate seconds to refill, so scanning for refilled ones
        # more often than that finds nothing. Without the throttle a full map turns
        # every subsequent request into an O(MAX_TRACKED_CLIENTS) scan, which would
        # make this guard an amplifier for the flood it exists to absorb.
        self._reclaim_interval = max(1.0, self.burst / self.rate) if self.rate > 0 else 1.0
        self._next_reclaim = float("-inf")

    def _identity(self, scope: Scope) -> str:
        session = self._live_session(scope)
        if session is not None:
            # Hashed and fixed width: the raw session id is a bearer credential and
            # does not belong in a long-lived in-process map, and a key derived from
            # a header must not be able to carry an attacker-chosen length.
            digest = hashlib.blake2s(session.encode("utf-8", "replace"), digest_size=16)
            return f"session:{digest.hexdigest()}"
        client = scope.get("client")
        if not client:
            return "peer:unknown"
        return f"peer:{str(client[0])[:64]}"

    def _live_session(self, scope: Scope) -> str | None:
        """The session cookie, but only when it resolves to a session that exists."""

        if self._session_lookup is None:
            return None
        cookie = _header(scope, b"cookie") or ""
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            # Length-capped before it reaches the resolver: an id longer than any
            # this service issues cannot be genuine and need not be looked up.
            if name == "harness_session" and value and len(value) <= 256:
                try:
                    if self._session_lookup(value):
                        return value
                except Exception:  # noqa: BLE001 - the limiter must not become a 500
                    return None
                return None
        return None

    def _consume(self, identity: str) -> float | None:
        """Take a token. Returns None when allowed, else seconds until one frees."""

        now = self.clock()
        if identity not in self._buckets and len(self._buckets) >= self.MAX_TRACKED_CLIENTS - 1:
            self._reclaim(now)
            if len(self._buckets) >= self.MAX_TRACKED_CLIENTS - 1:
                identity = self.OVERFLOW_IDENTITY
        tokens, updated = self._buckets.pop(identity, (float(self.burst), now))
        tokens = min(float(self.burst), tokens + (now - updated) * self.rate)
        if tokens < 1.0:
            self._buckets[identity] = (tokens, now)
            return (1.0 - tokens) / self.rate if self.rate > 0 else 60.0
        self._buckets[identity] = (tokens - 1.0, now)
        return None

    def _reclaim(self, now: float) -> None:
        """Drop only buckets that have already refilled to full.

        A full bucket is indistinguishable from a never-seen one, so removing it
        hands its owner nothing. Removing a *partly spent* bucket would, which is
        why this is not plain LRU eviction: under LRU any throttled client could be
        un-throttled on demand by flooding the map with unrelated identities. One
        slot is left free for :attr:`OVERFLOW_IDENTITY`, so the map still holds at
        most ``MAX_TRACKED_CLIENTS`` entries in total.
        """

        if now < self._next_reclaim:
            return
        self._next_reclaim = now + self._reclaim_interval
        full = float(self.burst)
        for key, (tokens, updated) in list(self._buckets.items()):
            if key == self.OVERFLOW_IDENTITY:
                continue
            if min(full, tokens + (now - updated) * self.rate) >= full:
                del self._buckets[key]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.rate <= 0:
            await self.app(scope, receive, send)
            return
        retry_after = self._consume(self._identity(scope))
        if retry_after is None:
            await self.app(scope, receive, send)
            return
        await _refuse(
            send,
            429,
            "rate_limited",
            "Too many requests; retry after the interval in the Retry-After header.",
            headers=[(b"retry-after", str(max(1, int(retry_after + 0.999))).encode())],
        )


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == name:
            decoded: str = bytes(value).decode("latin-1")
            return decoded
    return None


async def _refuse(
    send: Send,
    status: int,
    code: str,
    detail: str,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body, response_headers = _problem(status, code, detail, headers)
    await send({"type": "http.response.start", "status": status, "headers": response_headers})
    await send({"type": "http.response.body", "body": body})


__all__ = [
    "BodySizeLimitMiddleware",
    "RateLimitMiddleware",
    "STREAMING_UPLOAD_ROUTES",
]
