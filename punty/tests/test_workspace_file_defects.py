"""Regression tests for live-verified workspace file and listing defects.

Covers the operator file surface end to end through the production application:
backslash names (write refusal plus resilient export), listing truncation metadata,
canonical ``file.changed`` emission, and the typed problem responses.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from punty.errors import PolicyDenied
from punty.workspace.manager import WorkspaceManager


def _client(harness_env: Path) -> TestClient:
    from punty.api.app import create_app

    return TestClient(create_app())


def _workspace(client: TestClient, name: str) -> dict[str, Any]:
    created = client.post("/api/v1/workspaces", json={"name": name})
    assert created.status_code == 201, created.text
    return dict(created.json())


def _file_events(client: TestClient, workspace_id: str) -> list[dict[str, Any]]:
    snapshot = client.get(f"/api/v1/workspaces/{workspace_id}/events/snapshot")
    assert snapshot.status_code == 200, snapshot.text
    return [event for event in snapshot.json() if event["event_kind"] == "file.changed"]


# F3 -- one backslash name must never brick the workspace ---------------------------


def test_backslash_names_are_refused_at_write_and_upload(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "backslash-writes")
        root = Path(workspace["root_path"])

        written = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "a\\b.txt", "content": "poison\n"},
        )
        assert written.status_code == 403
        assert written.headers["content-type"].startswith("application/problem+json")
        assert "backslash" in written.json()["detail"]
        assert not any("\\" in item.name for item in root.iterdir())

        uploaded = client.post(
            f"/api/v1/workspaces/{workspace['id']}/files/upload",
            params={"filename": "a\\b.txt"},
            content=b"poison",
        )
        assert uploaded.status_code == 403
        assert "backslash" in uploaded.json()["detail"]

        nested = client.post(
            f"/api/v1/workspaces/{workspace['id']}/files/upload",
            params={"filename": "ok.txt", "target_dir": "a\\b"},
            content=b"poison",
        )
        assert nested.status_code == 403


def test_manager_write_paths_refuse_backslash_but_reads_and_deletes_still_work(
    state: Any, tmp_path: Path
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()

    with pytest.raises(PolicyDenied, match="backslash"):
        state.workspace.write_text(root, "a\\b.txt", "poison\n")
    assert not any(root.iterdir())

    # A name that arrives from outside the API stays fully manageable: it can be
    # listed, read, and deleted so an operator can clean it up.
    (root / "a\\b.txt").write_text("from a checkout\n", encoding="utf-8")
    listed = {entry["path"] for entry in state.workspace.list_files(root)}
    assert "a\\b.txt" in listed
    assert state.workspace.read_text(root, "a\\b.txt") == "from a checkout\n"
    assert state.workspace.delete_file(root, "a\\b.txt")["deleted"] is True


def test_archive_skips_one_unsafe_name_instead_of_refusing_the_export(
    harness_env: Path,
) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "backslash-export")
        root = Path(workspace["root_path"])
        client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "keep.txt", "content": "keep me"},
        )
        # Introduced out of band, exactly as a checkout or an agent tool could.
        (root / "a\\b.txt").write_bytes(b"poison\n")

        archive = client.get(f"/api/v1/workspaces/{workspace['id']}/archive")

        assert archive.status_code == 200, archive.text
        assert archive.headers["x-punty-archive-skipped-count"] == "1"
        with zipfile.ZipFile(io.BytesIO(archive.content)) as exported:
            assert "keep.txt" in exported.namelist()
            assert not any("\\" in name for name in exported.namelist())
            manifest = json.loads(exported.comment.decode("utf-8"))
        assert manifest["skipped"][0]["path"] == "a\\b.txt"
        assert manifest["file_count"] == 1
        assert ".git" in manifest["excluded_directory_names"]


def test_archive_publishes_its_exclusion_manifest(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "archive-manifest")
        root = Path(workspace["root_path"])
        client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "kept.txt", "content": "kept"},
        )
        for excluded in (".venv", "node_modules", "__pycache__"):
            (root / excluded).mkdir()
            (root / excluded / "omitted.txt").write_text("omit")

        archive = client.get(f"/api/v1/workspaces/{workspace['id']}/archive")

        assert archive.status_code == 200, archive.text
        assert archive.headers["x-punty-archive-file-count"] == "1"
        assert set(archive.headers["x-punty-archive-excluded-directories"].split(",")) == {
            ".git",
            ".venv",
            "node_modules",
            "__pycache__",
        }
        with zipfile.ZipFile(io.BytesIO(archive.content)) as exported:
            manifest = json.loads(exported.comment.decode("utf-8"))
        assert manifest["file_count"] == 1
        assert manifest["skipped"] == []


def test_case_variant_metadata_directory_does_not_abort_listing_or_export(
    harness_env: Path,
) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "casefold-metadata")
        root = Path(workspace["root_path"])
        client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "visible.txt", "content": "visible"},
        )
        (root / ".GIT").mkdir()
        (root / ".GIT" / "config").write_text("[core]\n")

        listed = client.get(f"/api/v1/workspaces/{workspace['id']}/files")
        archive = client.get(f"/api/v1/workspaces/{workspace['id']}/archive")

        assert listed.status_code == 200
        assert not any(entry["path"].casefold().startswith(".git") for entry in listed.json())
        assert archive.status_code == 200, archive.text
        with zipfile.ZipFile(io.BytesIO(archive.content)) as exported:
            assert exported.namelist() == ["visible.txt"]


# F5 -- listing truncation is explicit, paginated, and deterministic ----------------


def test_listing_is_paginated_deterministic_and_declares_truncation(
    harness_env: Path,
) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "large-listing")
        root = Path(workspace["root_path"])
        expected = [f"file-{index:04d}.txt" for index in range(600)]
        for name in expected:
            (root / name).write_text(name, encoding="utf-8")

        first = client.get(f"/api/v1/workspaces/{workspace['id']}/files")
        assert first.status_code == 200
        assert len(first.json()) == 500
        assert first.headers["x-punty-file-listing-truncated"] == "true"
        assert first.headers["x-punty-file-listing-next-offset"] == "500"
        assert first.headers["x-punty-file-listing-count"] == "500"

        second = client.get(f"/api/v1/workspaces/{workspace['id']}/files", params={"offset": 500})
        assert second.status_code == 200
        assert len(second.json()) == 100
        assert second.headers["x-punty-file-listing-truncated"] == "false"
        assert "x-punty-file-listing-next-offset" not in second.headers

        walked = [entry["path"] for entry in first.json() + second.json()]
        assert walked == expected  # deterministic name order, nothing invisible

        # Re-listing the same page is stable, not an arbitrary sample.
        assert [entry["path"] for entry in first.json()] == [
            entry["path"]
            for entry in client.get(f"/api/v1/workspaces/{workspace['id']}/files").json()
        ]

        page = client.get(
            f"/api/v1/workspaces/{workspace['id']}/files/page",
            params={"limit": 10, "offset": 20},
        )
        assert page.status_code == 200
        body = page.json()
        assert body["truncated"] is True
        assert body["limit"] == 10
        assert body["offset"] == 20
        assert body["next_offset"] == 30
        assert [entry["path"] for entry in body["entries"]] == expected[20:30]

        rejected = client.get(f"/api/v1/workspaces/{workspace['id']}/files", params={"limit": 0})
        assert rejected.status_code == 422


def test_listing_walks_nested_directories_in_stable_pre_order(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    (root / "b").mkdir(parents=True)
    (root / "a").mkdir()
    (root / "b" / "inner.txt").write_text("inner")
    (root / "a" / "leaf.txt").write_text("leaf")
    (root / "top.txt").write_text("top")

    page = state.workspace.list_page(root)

    assert [entry["path"] for entry in page.entries] == [
        "a",
        "a/leaf.txt",
        "b",
        "b/inner.txt",
        "top.txt",
    ]
    assert page.truncated is False
    assert page.next_offset is None


def test_listing_limit_is_bounded_by_the_manager_contract(state: Any, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()

    with pytest.raises(ValueError, match="limit must be between"):
        state.workspace.list_page(root, limit=0)
    with pytest.raises(ValueError, match="limit must be between"):
        state.workspace.list_page(root, limit=WorkspaceManager.MAX_TEXT_WRITE_BYTES)
    with pytest.raises(ValueError, match="offset"):
        state.workspace.list_page(root, offset=-1)


# F6 -- every operator file mutation emits a correlated canonical event ------------


def test_file_mutations_emit_correlated_file_changed_events(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "file-events")

        created = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "notes/todo.md", "content": "first"},
        )
        assert created.status_code == 200, created.text
        updated = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "notes/todo.md", "content": "second"},
        )
        assert updated.status_code == 200
        uploaded = client.post(
            f"/api/v1/workspaces/{workspace['id']}/files/upload",
            params={"filename": "blob.bin", "target_dir": "data"},
            content=b"\x00\x01",
        )
        assert uploaded.status_code == 201, uploaded.text
        deleted = client.delete(
            f"/api/v1/workspaces/{workspace['id']}/file",
            params={"path": "notes/todo.md"},
        )
        assert deleted.status_code == 200

        events = _file_events(client, workspace["id"])

        assert [event["payload"]["operation"] for event in events] == [
            "created",
            "updated",
            "created",
            "deleted",
        ]
        assert [event["payload"]["path"] for event in events] == [
            "notes/todo.md",
            "notes/todo.md",
            "data/blob.bin",
            "notes/todo.md",
        ]
        assert events[1]["payload"]["sha256"] == updated.json()["sha256"]
        assert events[2]["payload"]["size_bytes"] == 2
        assert events[2]["payload"]["source"] == "operator_file_upload"
        for event in events:
            assert event["aggregate"] == {"type": "file", "id": event["payload"]["path"]}
            assert event["actor"] == {"type": "operator", "id": "user_local"}
            assert event["correlation_id"]
            assert event["event_hash"]


def test_refused_file_mutations_emit_no_event(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "refused-file-events")

        refused = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "a\\b.txt", "content": "poison"},
        )
        missing = client.delete(
            f"/api/v1/workspaces/{workspace['id']}/file",
            params={"path": "never-existed.txt"},
        )

        assert refused.status_code == 403
        assert missing.status_code == 404
        assert _file_events(client, workspace["id"]) == []


# M1/M3 -- typed problem responses on the file surface ------------------------------


def test_oversized_text_write_answers_problem_json(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "oversized-write")

        response = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "too-large.txt", "content": "x" * 2_000_001},
        )

        assert response.status_code == 413
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "content_too_large"
        assert response.json()["status"] == 413


def test_oversized_upload_answers_problem_json(harness_env: Path) -> None:
    from punty.api.routers.workspace_files import MAX_UPLOAD_BYTES

    with _client(harness_env) as client:
        workspace = _workspace(client, "oversized-upload")

        response = client.post(
            f"/api/v1/workspaces/{workspace['id']}/files/upload",
            params={"filename": "huge.bin"},
            content=b"x",
            headers={"content-length": str(MAX_UPLOAD_BYTES + 1)},
        )

        assert response.status_code == 413
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "content_too_large"


def test_text_read_of_a_binary_file_names_the_download_route(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = _workspace(client, "binary-read")
        upload = client.post(
            f"/api/v1/workspaces/{workspace['id']}/files/upload",
            params={"filename": "image.bin"},
            content=b"\x89PNG\r\n\x1a\n\xff\xfe",
        )
        assert upload.status_code == 201, upload.text

        response = client.get(
            f"/api/v1/workspaces/{workspace['id']}/file", params={"path": "image.bin"}
        )

        assert response.status_code == 415
        assert response.headers["content-type"].startswith("application/problem+json")
        problem = response.json()
        assert problem["code"] == "file_not_text"
        assert "files/download" in problem["detail"]
        assert "codec" not in problem["detail"]


def test_unauthenticated_requests_answer_problem_json(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from punty.api.app import create_app
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "true")
    monkeypatch.setenv("PUNTY_OPERATOR_TOKEN", "problem-json-operator-" + "z" * 32)
    get_settings.cache_clear()

    with TestClient(create_app()) as client:
        response = client.get("/api/v1/workspaces/ws_missing/files")

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers["www-authenticate"] == "Bearer"
    problem = response.json()
    assert problem["code"] == "unauthenticated"
    assert problem["status"] == 401
    assert problem["detail"] == "operator authentication required"
    assert problem["instance"] == "/api/v1/workspaces/ws_missing/files"
