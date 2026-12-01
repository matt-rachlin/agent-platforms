from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from claw.server.routes.workspace import router


def _make_app(workspaces_dir: Path) -> FastAPI:
    app = FastAPI()
    with patch("claw.server.routes.workspace.settings") as s:
        s.workspaces_dir = workspaces_dir
        app.include_router(router)
    return app, workspaces_dir


@pytest.fixture
def workspaces(tmp_path):
    ws = tmp_path / "ada"
    ws.mkdir()
    (ws / "notes.txt").write_text("hello world")
    (ws / "data.json").write_text('{"key": "value"}')
    sub = ws / "sub"
    sub.mkdir()
    (sub / "nested.py").write_text("x = 1\n")
    return tmp_path


@pytest.fixture
def app_and_workspaces(workspaces):
    app = FastAPI()
    app.include_router(router)
    return app, workspaces


@pytest.fixture
def patched_settings(workspaces):
    with patch("claw.server.routes.workspace.settings") as s:
        s.workspaces_dir = workspaces
        yield s


@pytest.mark.asyncio
async def test_list_files(app_and_workspaces, patched_settings):
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/files")
    assert resp.status_code == 200
    data = resp.json()
    paths = {e["path"] for e in data}
    assert "notes.txt" in paths
    assert "data.json" in paths
    assert str(Path("sub") / "nested.py") in paths
    for e in data:
        assert "size" in e
        assert "mtime" in e
        assert "mime_type" in e


@pytest.mark.asyncio
async def test_list_files_mime_types(app_and_workspaces, patched_settings):
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/files")
    data = resp.json()
    by_path = {e["path"]: e for e in data}
    assert by_path["notes.txt"]["mime_type"] == "text/plain"
    assert by_path["data.json"]["mime_type"] == "application/json"


@pytest.mark.asyncio
async def test_list_files_missing_workspace(app_and_workspaces, patched_settings):
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/nonexistent/files")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_get_file(app_and_workspaces, patched_settings):
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/file", params={"path": "notes.txt"})
    assert resp.status_code == 200
    assert resp.text == "hello world"
    assert "text/plain" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_get_file_nested(app_and_workspaces, patched_settings):
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/file", params={"path": "sub/nested.py"})
    assert resp.status_code == 200
    assert "x = 1" in resp.text


@pytest.mark.asyncio
async def test_get_file_not_found(app_and_workspaces, patched_settings):
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/file", params={"path": "missing.txt"})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_sandbox_escape_via_path(app_and_workspaces, patched_settings, workspaces):
    """Path traversal in the file path parameter must be rejected."""
    # Create a file outside the workspace to target
    secret = workspaces.parent / "secret.txt"
    secret.write_text("secret")

    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/file", params={"path": "../../secret.txt"})
    assert resp.status_code == 400
    assert "traversal" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_sandbox_escape_via_agent_id(app_and_workspaces, patched_settings, workspaces):
    """Path traversal in agent_id must be rejected."""
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/../secret/files")
    # FastAPI normalises the URL, so we may get 404 on the route or 400 on the sandbox check.
    assert resp.status_code in (400, 404)


@pytest.mark.asyncio
async def test_list_files_returns_only_files(app_and_workspaces, patched_settings):
    """Directories must not appear in the file listing."""
    app, _ = app_and_workspaces
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/workspace/ada/files")
    data = resp.json()
    paths = {e["path"] for e in data}
    assert "sub" not in paths
