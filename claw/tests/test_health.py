import pytest
from httpx import ASGITransport, AsyncClient

from claw.server.app import app


@pytest.mark.asyncio
async def test_health_endpoint():
    transport = ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert "status" in data
        assert "db" in data
        assert "redis" in data
        assert "ollama" in data
        assert data["db"] is True
        assert data["redis"] is True
        assert data["ollama"] is True
        assert data["status"] == "ok"
