"""Artifact store — a pipeline emits documents/files, not just a stdout blob.

A Mode-B pipeline (ADR-065) produces *artifacts* — the context-package ``.md``
documents, per-subdomain notes, anything a job wants to hand back beyond the
small structured result on stdout. This module is the content-addressed store
for them (design gap #4): a per-run directory under ``~/outputs/loom/<run_id>/``
(configurable via ``LOOM_ARTIFACT_ROOT``) holding

- a content-addressed ``blobs/<sha256>`` copy of every artifact (identical bytes
  are stored once — the same reproducibility/dedup property the event backbone
  gives LLM/tool requests, applied to files), and
- a human-openable named copy at ``<run_id>/<name>`` (so a ``.md`` keeps its
  extension and can be opened directly), and
- a ``manifest.json`` cataloguing every :class:`ArtifactRef`.

An :class:`ArtifactRef` (``name``, ``sha256``, ``path``, ``size``) is referenced
from :class:`loom.pipeline.PipelineResult` — the stdout result points at the
files on disk, it does not inline them.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict

DEFAULT_ARTIFACT_ROOT = "~/outputs/loom"


def default_artifact_root() -> Path:
    """Resolve the artifact root from ``LOOM_ARTIFACT_ROOT`` (default ~/outputs/loom)."""
    return Path(os.environ.get("LOOM_ARTIFACT_ROOT", DEFAULT_ARTIFACT_ROOT)).expanduser()


class ArtifactRef(BaseModel):
    """An immutable handle to a stored artifact (content-addressed).

    ``sha256`` is the content address (dedup key + integrity check); ``path`` is
    the human-openable named copy on the filesystem; ``size`` is the byte length.
    Frozen so a result can carry it as a stable record.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    sha256: str
    path: str
    size: int


class ArtifactStore:
    """Content-addressed per-run artifact store on the local filesystem.

    All artifacts for one pipeline run live under ``<root>/<run_id>/``. Each
    :meth:`put` writes a content-addressed ``blobs/<sha256>`` copy (written once
    per distinct content) plus a named copy, records an :class:`ArtifactRef`, and
    rewrites ``manifest.json``. :meth:`get` reads bytes back by ref or name.
    """

    def __init__(self, run_id: str, root: Path | str | None = None) -> None:
        self.run_id = run_id
        self.root = Path(root).expanduser() if root is not None else default_artifact_root()
        self.run_dir = self.root / run_id
        self.blob_dir = self.run_dir / "blobs"
        self._refs: dict[str, ArtifactRef] = {}

    @property
    def manifest_path(self) -> Path:
        return self.run_dir / "manifest.json"

    def _coerce(self, content: bytes | str | Path) -> bytes:
        """Normalize ``put`` input to bytes (Path → read file; str → utf-8)."""
        if isinstance(content, Path):
            return content.read_bytes()
        if isinstance(content, str):
            return content.encode("utf-8")
        return content

    def put(self, name: str, content: bytes | str | Path) -> ArtifactRef:
        """Store ``content`` under ``name`` and return its :class:`ArtifactRef`.

        ``content`` is literal bytes/str, or a :class:`~pathlib.Path` to ingest.
        The blob is written once per distinct sha256; the named copy is always
        (re)written so the latest ``name → content`` mapping is on disk. Writing
        identical bytes under the same name is idempotent (same ref).
        """
        data = self._coerce(content)
        digest = hashlib.sha256(data).hexdigest()
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        blob = self.blob_dir / digest
        if not blob.exists():
            blob.write_bytes(data)
        named = self.run_dir / name
        named.parent.mkdir(parents=True, exist_ok=True)
        named.write_bytes(data)
        ref = ArtifactRef(name=name, sha256=digest, path=str(named), size=len(data))
        self._refs[name] = ref
        self.write_manifest()
        return ref

    def get(self, ref: ArtifactRef | str) -> bytes:
        """Read an artifact's bytes back, by :class:`ArtifactRef` or by name.

        Retrieval prefers the content-addressed blob (integrity-checked address);
        it falls back to the named copy if the blob is missing.
        """
        if isinstance(ref, ArtifactRef):
            blob = self.blob_dir / ref.sha256
            if blob.exists():
                return blob.read_bytes()
            return Path(ref.path).read_bytes()
        resolved = self._refs.get(ref)
        if resolved is None:
            raise KeyError(f"unknown artifact {ref!r}; known: {', '.join(sorted(self._refs))}")
        return self.get(resolved)

    def refs(self) -> list[ArtifactRef]:
        """All artifacts stored so far, in insertion order."""
        return list(self._refs.values())

    def write_manifest(self) -> Path:
        """(Re)write ``manifest.json`` cataloguing every stored artifact."""
        self.run_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "run_id": self.run_id,
            "artifacts": [r.model_dump() for r in self._refs.values()],
        }
        self.manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return self.manifest_path

    def load_manifest(self) -> list[ArtifactRef]:
        """Load a previously written manifest back into :class:`ArtifactRef` list."""
        if not self.manifest_path.exists():
            return []
        data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        refs = [ArtifactRef.model_validate(r) for r in data.get("artifacts", [])]
        self._refs = {r.name: r for r in refs}
        return refs
