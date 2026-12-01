from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from punty.api.routers.workspace_files import MAX_UPLOAD_BYTES, router
from punty.domain import WorkspaceState
from punty.errors import PuntyError


def _client(state: Any) -> TestClient:
    app = FastAPI()
    app.state.harness = state
    app.include_router(router)

    @app.exception_handler(PuntyError)
    async def harness_error_handler(_request: Request, exc: PuntyError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status_code)

    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    return TestClient(app)


def _workspace(state: Any, root: Path) -> Any:
    root.mkdir(parents=True)
    return state.store.create_workspace("files", str(root))


def test_production_app_registers_workspace_file_routes(harness_env: Path) -> None:
    from punty.api.app import create_app

    paths = create_app().openapi()["paths"]
    assert {
        "/api/v1/workspaces/{workspace_id}/files/upload",
        "/api/v1/workspaces/{workspace_id}/files/download",
        "/api/v1/workspaces/{workspace_id}/archive",
    } <= paths.keys()


def test_persisted_out_of_boundary_workspace_root_is_rejected(state: Any) -> None:
    workspace = state.store.create_workspace("unsafe-legacy-root", "/etc")
    client = _client(state)

    download = client.get(
        f"/api/v1/workspaces/{workspace.id}/files/download",
        params={"path": "passwd"},
    )
    archive = client.get(f"/api/v1/workspaces/{workspace.id}/archive")

    assert download.status_code == 403
    assert archive.status_code == 403
    assert "PUNTY_WORKSPACE_ALLOWED_ROOTS" in download.json()["detail"]


def test_nested_binary_upload_download_and_explicit_overwrite(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    workspace = _workspace(state, root)
    client = _client(state)
    upload_url = f"/api/v1/workspaces/{workspace.id}/files/upload"
    first = b"\x00\x01binary\xffpayload"

    created = client.post(
        upload_url,
        params={"filename": "sample.bin", "target_dir": "nested/data"},
        content=first,
        headers={"content-type": "application/octet-stream"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["path"] == "nested/data/sample.bin"
    assert created.json()["overwritten"] is False
    assert (root / "nested/data/sample.bin").read_bytes() == first
    assert not list((root / "nested/data").glob("*.uploading"))

    refused = client.post(
        upload_url,
        params={"filename": "sample.bin", "target_dir": "nested/data"},
        content=b"replacement",
    )
    assert refused.status_code == 409
    assert (root / "nested/data/sample.bin").read_bytes() == first

    replaced = client.post(
        upload_url,
        params={
            "filename": "sample.bin",
            "target_dir": "nested/data",
            "overwrite": "true",
        },
        content=b"replacement",
    )
    assert replaced.status_code == 201, replaced.text
    assert replaced.json()["overwritten"] is True

    downloaded = client.get(
        f"/api/v1/workspaces/{workspace.id}/files/download",
        params={"path": "nested/data/sample.bin"},
    )
    assert downloaded.status_code == 200
    assert downloaded.content == b"replacement"
    assert downloaded.headers["content-type"] == "application/octet-stream"
    assert "sample.bin" in downloaded.headers["content-disposition"]


def test_upload_and_download_reject_bounds_traversal_and_symlinks(
    state: Any, tmp_path: Path
) -> None:
    root = tmp_path / "workspace"
    workspace = _workspace(state, root)
    client = _client(state)
    upload_url = f"/api/v1/workspaces/{workspace.id}/files/upload"

    oversized = client.post(
        upload_url,
        params={"filename": "huge.bin"},
        content=b"x",
        headers={"content-length": str(MAX_UPLOAD_BYTES + 1)},
    )
    assert oversized.status_code == 413
    assert not (root / "huge.bin").exists()

    traversal = client.post(
        upload_url,
        params={"filename": "escape.txt", "target_dir": "../outside"},
        content=b"no",
    )
    assert traversal.status_code == 403
    assert not (tmp_path / "outside/escape.txt").exists()

    bad_filename = client.post(
        upload_url,
        params={"filename": "../escape.txt"},
        content=b"no",
    )
    assert bad_filename.status_code == 422

    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "linked").symlink_to(outside, target_is_directory=True)
    linked_upload = client.post(
        upload_url,
        params={"filename": "escape.txt", "target_dir": "linked"},
        content=b"no",
    )
    assert linked_upload.status_code == 403
    assert not (outside / "escape.txt").exists()

    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    (root / "secret-link.txt").symlink_to(secret)
    linked_download = client.get(
        f"/api/v1/workspaces/{workspace.id}/files/download",
        params={"path": "secret-link.txt"},
    )
    assert linked_download.status_code == 403
    assert b"secret" not in linked_download.content


def test_archive_has_only_safe_relative_regular_files_and_temp_is_cleaned(
    state: Any, tmp_path: Path
) -> None:
    root = tmp_path / "workspace"
    workspace = _workspace(state, root)
    client = _client(state)
    (root / "nested").mkdir()
    (root / "nested/data.bin").write_bytes(b"\x00\xff")
    (root / "notes.txt").write_text("notes")
    for excluded in (".git", ".venv", "node_modules", "__pycache__"):
        (root / excluded).mkdir()
        (root / excluded / "omitted.txt").write_text("omit")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (root / "outside-link.txt").symlink_to(outside)

    response = client.get(f"/api/v1/workspaces/{workspace.id}/archive")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        assert names == ["notes.txt", "nested/data.bin"]
        assert archive.read("notes.txt") == b"notes"
        assert archive.read("nested/data.bin") == b"\x00\xff"
        assert "outside-link.txt" not in names
        assert not any("omitted.txt" in name for name in names)
        assert all(
            not Path(name).is_absolute() and ".." not in Path(name).parts and "\\" not in name
            for name in names
        )

    export_dir = state.settings.data_dir / "exports"
    assert export_dir.is_dir()
    assert list(export_dir.glob("*.zip")) == []


def test_archived_workspace_is_read_only_but_remains_downloadable_and_exportable(
    state: Any, tmp_path: Path
) -> None:
    root = tmp_path / "workspace"
    workspace = _workspace(state, root)
    (root / "existing.txt").write_text("existing")
    state.store.update_workspace(workspace.id, state=WorkspaceState.ARCHIVED)
    client = _client(state)

    upload = client.post(
        f"/api/v1/workspaces/{workspace.id}/files/upload",
        params={"filename": "new.txt"},
        content=b"new",
    )
    download = client.get(
        f"/api/v1/workspaces/{workspace.id}/files/download",
        params={"path": "existing.txt"},
    )
    archive = client.get(f"/api/v1/workspaces/{workspace.id}/archive")

    assert upload.status_code == 409
    assert download.status_code == archive.status_code == 200
    assert download.content == b"existing"
    with zipfile.ZipFile(io.BytesIO(archive.content)) as exported:
        assert exported.read("existing.txt") == b"existing"
    assert not (root / "new.txt").exists()
