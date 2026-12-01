from __future__ import annotations

import json
import mimetypes
import os
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from punty.api.dependencies import state
from punty.app_state import AppState
from punty.domain import WorkspaceState, WorkspaceTrustState, WorkspaceView
from punty.errors import Conflict, PolicyDenied
from punty.workspace.events import emit_file_changed
from punty.workspace.manager import (
    EXCLUDED_DIRECTORY_NAMES,
    WorkspaceContentTooLarge,
    WorkspaceFileTooLarge,
    is_excluded_entry_name,
)

router = APIRouter(prefix="/api/v1")

MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_FILES = 10_000
MAX_ARCHIVE_BYTES = 500_000_000
CHUNK_BYTES = 64 * 1024


def _workspace(app: AppState, workspace_id: str) -> tuple[WorkspaceView, Path]:
    workspace = app.store.get_workspace(workspace_id)
    if workspace.trust_state is not WorkspaceTrustState.TRUSTED:
        raise PolicyDenied("Workspace content is unavailable until workspace trust is granted")
    return workspace, app.workspace.authorize_workspace_root(Path(workspace.root_path))


def _writable_workspace(app: AppState, workspace_id: str) -> tuple[WorkspaceView, Path]:
    workspace, root = _workspace(app, workspace_id)
    if workspace.state is not WorkspaceState.ACTIVE:
        raise Conflict("Archived workspaces are read-only")
    return workspace, root


def _target_path(filename: str, target_dir: str) -> str:
    # One rule for every write surface: an upload may not introduce a backslash name,
    # exactly as WorkspaceManager._safe_target refuses one for writes and promotions.
    if "\\" in filename or "\\" in target_dir:
        raise PolicyDenied(
            "workspace file names may not contain a backslash; it is a path separator "
            "for archive consumers and is refused at write time"
        )
    if filename in {".", ".."} or Path(filename).name != filename or "/" in filename:
        raise ValueError("filename must be one plain file name")
    directory = target_dir.strip() or "."
    return (Path(directory) / filename).as_posix()


def _validate_declared_length(request: Request) -> None:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError:
            raise ValueError("Content-Length must be an integer") from None
        if length < 0:
            raise ValueError("Content-Length may not be negative")
        if length > MAX_UPLOAD_BYTES:
            raise WorkspaceContentTooLarge(f"Upload exceeds the {MAX_UPLOAD_BYTES} byte limit")


@router.post("/workspaces/{workspace_id}/files/upload", status_code=201)
async def upload_workspace_file(
    workspace_id: str,
    request: Request,
    filename: str = Query(min_length=1, max_length=255),
    target_dir: str = Query(default=".", min_length=1, max_length=4096),
    overwrite: bool = False,
    app: AppState = Depends(state),
) -> dict[str, Any]:
    workspace, root = _writable_workspace(app, workspace_id)
    target = _target_path(filename, target_dir)
    _validate_declared_length(request)
    try:
        installed = await app.workspace.write_stream_atomic(
            root,
            target,
            request.stream(),
            overwrite=overwrite,
            max_bytes=MAX_UPLOAD_BYTES,
        )
    except FileExistsError as exc:
        raise Conflict(str(exc)) from exc
    except WorkspaceFileTooLarge as exc:
        raise WorkspaceContentTooLarge(str(exc)) from exc
    await emit_file_changed(
        app.journal,
        workspace_id=workspace.id,
        path=str(installed["path"]),
        operation="updated" if installed["overwritten"] else "created",
        source="operator_file_upload",
        size_bytes=int(installed["size_bytes"]),
        sha256=str(installed["sha256"]),
    )
    return installed


def _file_chunks(handle: BinaryIO) -> Iterator[bytes]:
    try:
        while chunk := handle.read(CHUNK_BYTES):
            yield chunk
    finally:
        handle.close()


@router.get("/workspaces/{workspace_id}/files/download")
def download_workspace_file(
    workspace_id: str,
    path: str = Query(min_length=1, max_length=4096),
    app: AppState = Depends(state),
) -> StreamingResponse:
    _, root = _workspace(app, workspace_id)
    try:
        handle, size = app.workspace.open_regular_file(root, path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Workspace file not found") from exc
    filename = Path(path).name
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    disposition = f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
    return StreamingResponse(
        _file_chunks(handle),
        media_type=media_type,
        headers={
            "Content-Disposition": disposition,
            "Content-Length": str(size),
            "X-Content-Type-Options": "nosniff",
        },
    )


class UnsafeArchiveName(ValueError):
    """One entry cannot be named safely inside a ZIP; the export skips it."""


def _safe_archive_name(relative: Path) -> str:
    """Return the ZIP entry name, or refuse this one entry.

    A backslash is a directory separator for ZIP consumers, so a Linux name containing
    one is a traversal primitive on extraction. Write-time guards refuse to create such
    a name (``WorkspaceManager._safe_target``), but a checkout or an out-of-band tool
    can still leave one behind, and one unsafe name must not brick the whole export.
    """

    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in {".", ".."} or "\\" in part for part in relative.parts)
    ):
        raise UnsafeArchiveName(
            f"Workspace path {str(relative)!r} cannot be represented safely in a ZIP entry"
        )
    return relative.as_posix()


def _remove_temporary(path: Path) -> None:
    with suppress(FileNotFoundError):
        path.unlink()


def _regular_workspace_entries(root: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Yield regular entries lazily, in one stable order, without following links."""

    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            continue
        directories: list[Path] = []
        for entry in entries:
            # Casefolded so a ``.GIT`` directory is excluded here exactly as
            # ``WorkspaceManager._reject_reserved_metadata`` refuses to open it.
            if is_excluded_entry_name(entry.name):
                continue
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(metadata.st_mode):
                continue
            path = Path(entry.path)
            if stat.S_ISDIR(metadata.st_mode):
                directories.append(path)
            elif stat.S_ISREG(metadata.st_mode):
                yield path, metadata
        # Reversed so the stack pops sibling directories in ascending name order.
        pending.extend(reversed(directories))


@dataclass(slots=True)
class ArchiveManifest:
    """What the ZIP contains and, explicitly, what it left out."""

    workspace_id: str
    file_count: int = 0
    total_bytes: int = 0
    excluded_directory_names: list[str] = field(
        default_factory=lambda: sorted(EXCLUDED_DIRECTORY_NAMES)
    )
    skipped: list[dict[str, str]] = field(default_factory=list)

    def as_json(self) -> str:
        return json.dumps(
            {
                "workspace_id": self.workspace_id,
                "file_count": self.file_count,
                "total_bytes": self.total_bytes,
                "excluded_directory_names": self.excluded_directory_names,
                "skipped": self.skipped,
            },
            sort_keys=True,
        )

    def headers(self) -> dict[str, str]:
        return {
            "X-Content-Type-Options": "nosniff",
            "X-Punty-Archive-File-Count": str(self.file_count),
            "X-Punty-Archive-Total-Bytes": str(self.total_bytes),
            "X-Punty-Archive-Excluded-Directories": ",".join(self.excluded_directory_names),
            "X-Punty-Archive-Skipped-Count": str(len(self.skipped)),
        }


def _build_archive(app: AppState, root: Path, workspace_id: str) -> tuple[Path, ArchiveManifest]:
    root = root.resolve()
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="Workspace root not found")
    export_dir = app.settings.data_dir / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"workspace-{workspace_id}-", suffix=".zip", dir=export_dir
    )
    os.close(descriptor)
    archive_path = Path(temporary_name)
    manifest = ArchiveManifest(workspace_id=workspace_id)
    try:
        with zipfile.ZipFile(
            archive_path, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
        ) as archive:
            for candidate, metadata in _regular_workspace_entries(root):
                relative = candidate.relative_to(root)
                try:
                    archive_name = _safe_archive_name(relative)
                except UnsafeArchiveName as exc:
                    # One hostile or unreadable name never bricks the whole export.
                    manifest.skipped.append({"path": str(relative), "reason": str(exc)})
                    continue
                if (
                    manifest.file_count + 1 > MAX_ARCHIVE_FILES
                    or manifest.total_bytes + metadata.st_size > MAX_ARCHIVE_BYTES
                ):
                    raise ValueError(
                        "Workspace archive exceeds the 10,000 file or 500 MB export limit"
                    )
                try:
                    handle, stable_size = app.workspace.open_regular_file(root, str(relative))
                except (PolicyDenied, FileNotFoundError, ValueError, OSError) as exc:
                    manifest.skipped.append({"path": str(relative), "reason": str(exc)})
                    continue
                if stable_size != metadata.st_size:
                    handle.close()
                    raise Conflict("Workspace file changed while the archive was prepared")
                manifest.file_count += 1
                manifest.total_bytes += metadata.st_size
                with handle, archive.open(archive_name, mode="w", force_zip64=True) as target:
                    shutil.copyfileobj(handle, target, length=CHUNK_BYTES)
            # The manifest rides in the archive comment so the entry list stays exactly
            # the workspace's own files while the exclusions remain self-describing.
            archive.comment = manifest.as_json().encode("utf-8")
        return archive_path, manifest
    except Exception:
        _remove_temporary(archive_path)
        raise


@router.get("/workspaces/{workspace_id}/archive")
def archive_workspace(
    workspace_id: str,
    app: AppState = Depends(state),
) -> FileResponse:
    workspace, root = _workspace(app, workspace_id)
    archive_path, manifest = _build_archive(app, root, workspace.id)
    return FileResponse(
        archive_path,
        media_type="application/zip",
        filename=f"{workspace.id}.zip",
        background=BackgroundTask(_remove_temporary, archive_path),
        headers=manifest.headers(),
    )


__all__ = ["router"]
