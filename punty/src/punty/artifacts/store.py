from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from punty.domain import ArtifactView
from punty.errors import PuntyError
from punty.store.base import SqlStore

#: Blobs at or below this size are hashed in full before a single byte is served, so a
#: tampered artifact is refused with a typed error instead of a broken transfer. Larger
#: blobs are verified incrementally while streaming (see ``stream``); the response is
#: aborted mid-flight on mismatch because the digest is only known at EOF. The ceiling
#: is well above every artifact the API itself can create (2 MB) and keeps the eager
#: path bounded in memory and latency.
EAGER_VERIFY_MAX_BYTES = 64 * 1024 * 1024
CHUNK_BYTES = 256 * 1024


class ArtifactIntegrityError(PuntyError):
    """Stored bytes did not match the artifact digest recorded at creation.

    This is fail-closed by construction: the harness would rather serve nothing than
    serve unauthenticated bytes under an authentic ``sha256``. It is a 500 because the
    request is well formed and the fault is in server-side storage (tampering, a lost
    partial write, or bit rot).
    """

    def __init__(self, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="artifact_integrity_failed",
            title="Artifact content failed verification",
            detail=detail,
            status_code=500,
            extra=extra,
        )

    @classmethod
    def for_artifact(cls, artifact: ArtifactView, detail: str) -> ArtifactIntegrityError:
        return cls(
            detail,
            {
                "artifact_id": artifact.id,
                "expected_sha256": artifact.sha256,
                "expected_size_bytes": artifact.size_bytes,
            },
        )


class ArtifactStore:
    def __init__(self, root: Path, store: SqlStore) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = store

    def blob_path(self, digest: str) -> Path:
        return self.root / digest[:2] / digest[2:4] / digest

    @staticmethod
    def _write_blob_atomic(path: Path, content: bytes) -> None:
        """Install content-addressed bytes so a reader never sees a partial blob."""

        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".writing", dir=path.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            # Same-directory replace is atomic: the blob is either absent or complete.
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def put_bytes(
        self,
        *,
        workspace_id: str,
        run_id: str | None,
        name: str,
        media_type: str,
        content: bytes,
        metadata: dict[str, Any] | None = None,
    ) -> ArtifactView:
        digest = hashlib.sha256(content).hexdigest()
        path = self.blob_path(digest)
        if path.exists():
            # Deduplication is only sound when the pre-existing blob still *is* the
            # content it is named after. Verify before trusting it, and fail closed
            # rather than silently repairing: a mismatch is evidence of tampering or
            # corruption that an operator must see, not overwrite.
            self._verify_existing_blob(path, digest, name)
        else:
            self._write_blob_atomic(path, content)
        return self.store.create_artifact_record(
            workspace_id=workspace_id,
            run_id=run_id,
            name=name,
            media_type=media_type,
            sha256=digest,
            size_bytes=len(content),
            storage_path=str(path),
            metadata=metadata or {},
        )

    def _verify_existing_blob(self, path: Path, digest: str, name: str) -> None:
        stored = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(CHUNK_BYTES):
                stored.update(chunk)
        if stored.hexdigest() != digest:
            raise ArtifactIntegrityError(
                f"Stored artifact blob {digest} does not match its own digest; "
                f"refusing to deduplicate {name!r} onto corrupt content.",
                {"expected_sha256": digest, "stored_sha256": stored.hexdigest()},
            )

    def verify(self, artifact: ArtifactView) -> None:
        """Raise when the stored blob is not the recorded content."""

        self.read_bytes(artifact)

    def read_bytes(self, artifact: ArtifactView) -> bytes:
        path = Path(artifact.storage_path)
        try:
            content = path.read_bytes()
        except FileNotFoundError as exc:
            raise ArtifactIntegrityError.for_artifact(
                artifact, f"Artifact {artifact.id} content is missing from storage."
            ) from exc
        self._check(artifact, len(content), hashlib.sha256(content).hexdigest())
        return content

    def stream(self, artifact: ArtifactView, chunk_bytes: int = CHUNK_BYTES) -> Iterator[bytes]:
        """Yield verified artifact bytes.

        Blobs within ``EAGER_VERIFY_MAX_BYTES`` are verified in full before the first
        chunk leaves, so a tampered artifact produces a typed error response. Larger
        blobs are verified as they stream and the transfer is aborted on mismatch,
        which is the only fail-closed option once the response has begun.
        """

        path = Path(artifact.storage_path)
        try:
            size = path.stat().st_size
        except FileNotFoundError as exc:
            raise ArtifactIntegrityError.for_artifact(
                artifact, f"Artifact {artifact.id} content is missing from storage."
            ) from exc
        if size != artifact.size_bytes:
            # Cheapest possible tamper signal, and it never opens the file.
            raise ArtifactIntegrityError.for_artifact(
                artifact,
                f"Artifact {artifact.id} content is {size} bytes; {artifact.size_bytes} "
                "bytes were recorded at creation.",
            )
        if size <= EAGER_VERIFY_MAX_BYTES:
            content = self.read_bytes(artifact)
            return iter([content])
        return self._verified_chunks(artifact, path, chunk_bytes)

    def _verified_chunks(
        self, artifact: ArtifactView, path: Path, chunk_bytes: int
    ) -> Iterator[bytes]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            while chunk := handle.read(chunk_bytes):
                digest.update(chunk)
                size += len(chunk)
                yield chunk
        self._check(artifact, size, digest.hexdigest())

    @staticmethod
    def _check(artifact: ArtifactView, size: int, digest: str) -> None:
        if size != artifact.size_bytes:
            raise ArtifactIntegrityError.for_artifact(
                artifact,
                f"Artifact {artifact.id} content is {size} bytes; {artifact.size_bytes} "
                "bytes were recorded at creation.",
            )
        if digest != artifact.sha256:
            raise ArtifactIntegrityError.for_artifact(
                artifact,
                f"Artifact {artifact.id} content hashes to {digest}, not the recorded "
                f"{artifact.sha256}; the stored blob is not authentic.",
            )
