from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from claw.server.auth import verify_api_key

# Lightweight app — no lifespan, no DB/Redis/Ollama needed.
_app = FastAPI()


@_app.get("/protected")
async def protected(_=Depends(verify_api_key)):
    return {"ok": True}


def _client():
    return AsyncClient(transport=ASGITransport(app=_app), base_url="http://test")


@pytest.mark.asyncio
async def test_missing_key_returns_401():
    with patch("claw.server.auth.settings") as s:
        s.api_key = "secret"
        async with _client() as c:
            resp = await c.get("/protected")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_wrong_key_returns_401():
    with patch("claw.server.auth.settings") as s:
        s.api_key = "secret"
        async with _client() as c:
            resp = await c.get("/protected", headers={"X-API-Key": "wrong"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_correct_header_key_passes():
    with patch("claw.server.auth.settings") as s:
        s.api_key = "secret"
        async with _client() as c:
            resp = await c.get("/protected", headers={"X-API-Key": "secret"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_correct_query_param_passes():
    with patch("claw.server.auth.settings") as s:
        s.api_key = "secret"
        async with _client() as c:
            resp = await c.get("/protected", params={"api_key": "secret"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_header_preferred_over_query_param():
    with patch("claw.server.auth.settings") as s:
        s.api_key = "secret"
        async with _client() as c:
            resp = await c.get(
                "/protected",
                headers={"X-API-Key": "secret"},
                params={"api_key": "wrong"},
            )
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_empty_api_key_disables_auth():
    with patch("claw.server.auth.settings") as s:
        s.api_key = ""
        async with _client() as c:
            resp = await c.get("/protected")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_none_api_key_disables_auth():
    with patch("claw.server.auth.settings") as s:
        s.api_key = None
        async with _client() as c:
            resp = await c.get("/protected")
    assert resp.status_code == 200
