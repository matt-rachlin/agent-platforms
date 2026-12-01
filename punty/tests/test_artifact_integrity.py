"""Artifacts are immutable and hashed: prove the hash is actually checked.

Every one of these tests starts from a real, stored artifact and then tampers with the
content-addressed blob on disk, which is exactly the live-verification scenario that
found the defect (a mutated blob served as authentic under the original digest).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from punty.artifacts.store import ArtifactIntegrityError


def _client(harness_env: Path) -> TestClient:
    from punty.api.app import create_app

    return TestClient(create_app())


def _artifact(client: TestClient, workspace_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "evidence.txt",
        "media_type": "text/plain",
        "content": "authentic evidence\n",
    }
    body.update(overrides)
    created = client.post(f"/api/v1/workspaces/{workspace_id}/artifacts", json=body)
    assert created.status_code == 201, created.text
    return dict(created.json())


def test_stored_artifact_bytes_are_written_atomically(state: Any) -> None:
    workspace = state.store.create_workspace(
        "atomic-artifacts", str(state.settings.workspace_root / "atomic-artifacts")
    )
    content = b"atomic blob\n"

    artifact = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=None,
        name="atomic.txt",
        media_type="text/plain",
        content=content,
    )

    blob = Path(artifact.storage_path)
    assert blob.read_bytes() == content
    # No partially written temporary survives beside the content-addressed blob.
    assert [item.name for item in blob.parent.iterdir()] == [blob.name]
    assert state.artifacts.read_bytes(artifact) == content


def test_tampered_blob_is_refused_on_read_and_on_dedup(state: Any) -> None:
    workspace = state.store.create_workspace(
        "tampered", str(state.settings.workspace_root / "tampered")
    )
    content = b"authentic evidence\n"
    artifact = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=None,
        name="evidence.txt",
        media_type="text/plain",
        content=content,
    )
    # Same byte length as the original, so only the digest can reject it.
    Path(artifact.storage_path).write_bytes(b"tampered evidence!\n")

    with pytest.raises(ArtifactIntegrityError) as read_failure:
        state.artifacts.read_bytes(artifact)
    assert "not authentic" in read_failure.value.detail

    with pytest.raises(ArtifactIntegrityError) as verify_failure:
        state.artifacts.verify(artifact)
    assert verify_failure.value.status_code == 500
    assert verify_failure.value.code == "artifact_integrity_failed"

    # Submitting the ORIGINAL content must not silently adopt the corrupt blob.
    with pytest.raises(ArtifactIntegrityError) as dedup_failure:
        state.artifacts.put_bytes(
            workspace_id=workspace.id,
            run_id=None,
            name="evidence.txt",
            media_type="text/plain",
            content=content,
        )
    assert "deduplicate" in dedup_failure.value.detail
    assert len(state.store.list_artifacts(workspace.id, None)) == 1


def test_truncated_blob_is_refused_before_any_byte_is_streamed(state: Any) -> None:
    workspace = state.store.create_workspace(
        "truncated", str(state.settings.workspace_root / "truncated")
    )
    artifact = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=None,
        name="partial.txt",
        media_type="text/plain",
        content=b"a complete record\n",
    )
    Path(artifact.storage_path).write_bytes(b"a compl")

    with pytest.raises(ArtifactIntegrityError) as failure:
        state.artifacts.stream(artifact)
    assert "bytes were recorded at creation" in failure.value.detail


def test_missing_blob_is_a_typed_integrity_failure(state: Any) -> None:
    workspace = state.store.create_workspace(
        "missing-blob", str(state.settings.workspace_root / "missing-blob")
    )
    artifact = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=None,
        name="gone.txt",
        media_type="text/plain",
        content=b"here today\n",
    )
    Path(artifact.storage_path).unlink()

    with pytest.raises(ArtifactIntegrityError):
        state.artifacts.read_bytes(artifact)
    with pytest.raises(ArtifactIntegrityError):
        state.artifacts.stream(artifact)


def test_large_blob_streams_and_is_verified_incrementally(
    state: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from punty.artifacts import store as artifact_store

    workspace = state.store.create_workspace(
        "streamed", str(state.settings.workspace_root / "streamed")
    )
    content = b"streamed payload\n" * 64
    artifact = state.artifacts.put_bytes(
        workspace_id=workspace.id,
        run_id=None,
        name="stream.txt",
        media_type="text/plain",
        content=content,
    )
    # Force the streaming path that only learns the digest at EOF.
    monkeypatch.setattr(artifact_store, "EAGER_VERIFY_MAX_BYTES", 1)

    assert b"".join(state.artifacts.stream(artifact, chunk_bytes=64)) == content

    # Same length, different bytes: only the incremental digest can catch this.
    Path(artifact.storage_path).write_bytes(b"x" * len(content))
    with pytest.raises(ArtifactIntegrityError):
        b"".join(state.artifacts.stream(artifact, chunk_bytes=64))


def test_download_and_preview_refuse_a_tampered_blob(harness_env: Path, state: Any) -> None:
    with _client(harness_env) as client:
        created = client.post("/api/v1/workspaces", json={"name": "artifact-serving"})
        workspace = created.json()
        artifact = _artifact(client, workspace["id"])
        download = client.get(f"/api/v1/artifacts/{artifact['id']}/download")
        assert download.status_code == 200
        assert download.content == b"authentic evidence\n"
        assert download.headers["x-punty-artifact-sha256"] == artifact["sha256"]

        blob = Path(client.app.state.harness.store.get_artifact(artifact["id"]).storage_path)
        blob.write_bytes(b"tampered evidence!\n")

        tampered = client.get(
            f"/api/v1/artifacts/{artifact['id']}/download",
        )
        preview = client.get(f"/api/v1/artifacts/{artifact['id']}/preview")

        assert tampered.status_code == 500
        assert tampered.headers["content-type"].startswith("application/problem+json")
        assert tampered.json()["code"] == "artifact_integrity_failed"
        assert tampered.json()["extra"]["artifact_id"] == artifact["id"]
        assert b"tampered" not in tampered.content
        assert preview.status_code == 500
        assert b"tampered" not in preview.content


def test_creating_the_original_content_over_a_corrupt_blob_is_refused(
    harness_env: Path,
) -> None:
    with _client(harness_env) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "artifact-dedup"}).json()
        artifact = _artifact(client, workspace["id"])
        blob = Path(client.app.state.harness.store.get_artifact(artifact["id"]).storage_path)
        blob.write_bytes(b"tampered evidence!\n")

        recreated = client.post(
            f"/api/v1/workspaces/{workspace['id']}/artifacts",
            json={
                "name": "evidence.txt",
                "media_type": "text/plain",
                "content": "authentic evidence\n",
            },
        )

        assert recreated.status_code == 500
        assert recreated.json()["code"] == "artifact_integrity_failed"
        listed = client.get(f"/api/v1/workspaces/{workspace['id']}/artifacts").json()
        assert len(listed) == 1


def test_html_preview_of_a_tampered_document_is_refused(harness_env: Path) -> None:
    with _client(harness_env) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "artifact-html"}).json()
        artifact = _artifact(
            client,
            workspace["id"],
            name="report.html",
            media_type="text/html",
            content="<h1>authentic</h1>",
        )
        blob = Path(client.app.state.harness.store.get_artifact(artifact["id"]).storage_path)
        blob.write_bytes(b"<h1>injected</h1>")

        preview = client.get(f"/api/v1/artifacts/{artifact['id']}/preview")

        assert preview.status_code == 500
        assert b"injected" not in preview.content


def test_artifact_metadata_is_addressable_without_listing_the_workspace(
    harness_env: Path,
) -> None:
    with _client(harness_env) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "artifact-metadata"}).json()
        artifact = _artifact(client, workspace["id"])

        response = client.get(f"/api/v1/artifacts/{artifact['id']}")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] == artifact["id"]
        assert body["sha256"] == hashlib.sha256(b"authentic evidence\n").hexdigest()
        assert body["size_bytes"] == len(b"authentic evidence\n")
        assert "storage_path" not in body
        assert client.get("/api/v1/artifacts/art_missing").status_code == 404
