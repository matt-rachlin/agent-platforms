"""Artifact store — put/get, content-addressing, manifest (ADR-065 §4 / gap #4)."""

from __future__ import annotations

import json
from pathlib import Path

from loom.artifacts import ArtifactRef, ArtifactStore


def test_put_returns_ref_and_writes_named_and_blob(tmp_path: Path) -> None:
    store = ArtifactStore("run-1", root=tmp_path)
    ref = store.put("doc.md", "# hello\n")
    assert isinstance(ref, ArtifactRef)
    assert ref.name == "doc.md"
    assert ref.size == len(b"# hello\n")
    # named copy is human-openable and keeps its extension
    assert Path(ref.path).read_text() == "# hello\n"
    assert Path(ref.path).name == "doc.md"
    # content-addressed blob exists under the run's blobs/ dir
    assert (tmp_path / "run-1" / "blobs" / ref.sha256).exists()


def test_get_roundtrips_bytes_by_ref_and_name(tmp_path: Path) -> None:
    store = ArtifactStore("run-2", root=tmp_path)
    ref = store.put("data.bin", b"\x00\x01\x02")
    assert store.get(ref) == b"\x00\x01\x02"
    assert store.get("data.bin") == b"\x00\x01\x02"


def test_content_addressing_dedupes_identical_bytes(tmp_path: Path) -> None:
    store = ArtifactStore("run-3", root=tmp_path)
    a = store.put("first.txt", "same content")
    b = store.put("second.txt", "same content")
    # identical bytes → identical content address, one blob on disk
    assert a.sha256 == b.sha256
    blobs = list((tmp_path / "run-3" / "blobs").iterdir())
    assert len(blobs) == 1


def test_put_from_path_ingests_file(tmp_path: Path) -> None:
    src = tmp_path / "src.md"
    src.write_text("from a file")
    store = ArtifactStore("run-4", root=tmp_path)
    ref = store.put("copied.md", src)
    assert store.get(ref) == b"from a file"


def test_manifest_catalogs_every_artifact(tmp_path: Path) -> None:
    store = ArtifactStore("run-5", root=tmp_path)
    store.put("a.md", "aaa")
    store.put("b.md", "bbb")
    manifest = json.loads((tmp_path / "run-5" / "manifest.json").read_text())
    assert manifest["run_id"] == "run-5"
    names = {a["name"] for a in manifest["artifacts"]}
    assert names == {"a.md", "b.md"}
    # a fresh store over the same root can reload the manifest
    reloaded = ArtifactStore("run-5", root=tmp_path).load_manifest()
    assert {r.name for r in reloaded} == {"a.md", "b.md"}
