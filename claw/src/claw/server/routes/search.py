"""Global search endpoint."""
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Query

from claw.config import settings
from claw.server.deps import get_pool

logger = logging.getLogger("claw.routes.search")
router = APIRouter(prefix="/search", tags=["search"])

_TEXT_SUFFIXES = {".md", ".txt", ".py", ".json", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".sh", ".html", ".css", ".js", ".ts", ".log", ".csv"}
_MAX_FILE_SIZE = 100_000  # 100 KB


def _search_files(base_dir: Path, query: str, limit: int = 20) -> list[dict]:
    """Scan workspace files for query text. Only text files under 100KB."""
    hits: list[dict] = []
    if not base_dir.is_dir():
        return hits
    query_lower = query.lower()
    for p in base_dir.rglob("*"):
        if len(hits) >= limit:
            break
        if not p.is_file():
            continue
        if p.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        if p.stat().st_size > _MAX_FILE_SIZE:
            continue
        try:
            text = p.read_text(errors="ignore")
            if query_lower in text.lower():
                hits.append({
                    "type": "file",
                    "path": str(p.relative_to(base_dir)),
                    "size": p.stat().st_size,
                })
        except OSError:
            continue
    return hits


@router.get("")
async def global_search(
    q: str = Query(..., min_length=1),
    scope: str = Query("all"),
    pool=Depends(get_pool),
):
    results = []

    # Messages
    if scope in ("messages", "all"):
        rows = await pool.fetch(
            "SELECT id, conversation_id, role, substring(content, 1, 200) as content, created_at "
            "FROM messages WHERE content ILIKE '%' || $1 || '%' ORDER BY created_at DESC LIMIT 20",
            q,
        )
        results.extend({"type": "message", **dict(r)} for r in rows)

    # Traces
    if scope in ("traces", "all"):
        rows = await pool.fetch(
            "SELECT conversation_id, run_id, created_at "
            "FROM traces WHERE root_span::text ILIKE '%' || $1 || '%' ORDER BY created_at DESC LIMIT 20",
            q,
        )
        results.extend({"type": "trace", **dict(r)} for r in rows)

    # Files
    if scope in ("files", "all"):
        file_hits = _search_files(settings.workspaces_dir, q)
        results.extend(file_hits)

    return {"results": results, "query": q, "count": len(results)}
