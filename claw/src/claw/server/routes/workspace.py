import mimetypes
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from claw.config import settings

router = APIRouter()


def _sandbox(agent_id: str) -> Path | None:
    """Resolve the workspace root for agent_id, or None if agent_id escapes workspaces_dir."""
    workspaces = settings.workspaces_dir.resolve()
    workspace = (workspaces / agent_id).resolve()
    if not str(workspace).startswith(str(workspaces) + "/") and workspace != workspaces:
        return None
    return workspace


def _resolve(workspace: Path, rel_path: str) -> Path | None:
    """Resolve a user-supplied relative path within workspace, or None on traversal."""
    resolved = (workspace / rel_path).resolve()
    if not str(resolved).startswith(str(workspace) + "/") and resolved != workspace:
        return None
    return resolved


@router.get("/workspace/{agent_id}/files")
async def list_files(agent_id: str):
    workspace = _sandbox(agent_id)
    if workspace is None:
        raise HTTPException(status_code=400, detail="Invalid agent_id")
    if not workspace.is_dir():
        raise HTTPException(status_code=404, detail=f"Workspace not found: {agent_id}")

    entries = []
    for p in sorted(workspace.rglob("*")):
        if not p.is_file():
            continue
        stat = p.stat()
        rel = p.relative_to(workspace)
        mime, _ = mimetypes.guess_type(str(p))
        entries.append(
            {
                "path": str(rel),
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "mime_type": mime or "application/octet-stream",
            }
        )
    return entries


@router.get("/workspace/{agent_id}/file")
async def get_file(agent_id: str, path: str):
    workspace = _sandbox(agent_id)
    if workspace is None:
        raise HTTPException(status_code=400, detail="Invalid agent_id")
    if not workspace.is_dir():
        raise HTTPException(status_code=404, detail=f"Workspace not found: {agent_id}")

    resolved = _resolve(workspace, path)
    if resolved is None:
        raise HTTPException(status_code=400, detail="Path traversal detected")
    if not resolved.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {path}")
    if not resolved.is_file():
        raise HTTPException(status_code=400, detail=f"Not a file: {path}")

    content = resolved.read_bytes()
    mime, _ = mimetypes.guess_type(str(resolved))
    return Response(content=content, media_type=mime or "application/octet-stream")
