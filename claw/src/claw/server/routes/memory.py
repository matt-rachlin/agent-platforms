import uuid

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from claw.memory.embeddings import EmbeddingClient
from claw.memory.manager import MemoryManager
from claw.server.deps import get_pool

router = APIRouter()

_embedding_client: EmbeddingClient | None = None


def _get_embedding_client() -> EmbeddingClient:
    global _embedding_client
    if _embedding_client is None:
        _embedding_client = EmbeddingClient()
    return _embedding_client


def _get_manager(pool: asyncpg.Pool = Depends(get_pool)) -> MemoryManager:
    return MemoryManager(pool, _get_embedding_client())


class MemoryCreate(BaseModel):
    content: str
    type: str = "semantic"
    summary: str | None = None
    source: str | None = None
    importance: float = 0.5
    tags: list[str] = []
    metadata: dict | None = None


@router.get("/agents/{agent_id}/memories")
async def search_memories(
    agent_id: str,
    q: str = "",
    type: str | None = None,
    limit: int = 10,
    manager: MemoryManager = Depends(_get_manager),
):
    if not q:
        raise HTTPException(status_code=400, detail="Query parameter 'q' is required")
    results = await manager.search(agent_id, q, type=type, limit=limit)
    return {
        "memories": [
            {
                "id": str(r["id"]),
                "type": r["type"],
                "content": r["content"],
                "summary": r.get("summary"),
                "source": r.get("source"),
                "importance": r["importance"],
                "tags": r["tags"],
                "metadata": r["metadata"],
                "semantic_score": float(r["semantic_score"]),
                "keyword_score": float(r["keyword_score"]),
                "created_at": r["created_at"].isoformat(),
                "accessed_at": r["accessed_at"].isoformat(),
            }
            for r in results
        ],
    }


@router.post("/agents/{agent_id}/memories")
async def store_memory(
    agent_id: str,
    body: MemoryCreate,
    manager: MemoryManager = Depends(_get_manager),
):
    memory_id = await manager.store(
        agent_id,
        body.content,
        body.type,
        summary=body.summary,
        source=body.source,
        importance=body.importance,
        tags=body.tags,
        metadata=body.metadata,
    )
    return {"id": str(memory_id)}


@router.delete("/agents/{agent_id}/memories/{memory_id}")
async def forget_memory(
    agent_id: str,
    memory_id: uuid.UUID,
    manager: MemoryManager = Depends(_get_manager),
):
    forgotten = await manager.forget(agent_id, memory_id)
    if not forgotten:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"ok": True}


@router.get("/agents/{agent_id}/memories/stats")
async def memory_stats(
    agent_id: str,
    manager: MemoryManager = Depends(_get_manager),
):
    stats = await manager.stats(agent_id)
    return {
        "episodic_count": stats.get("episodic_count", 0),
        "semantic_count": stats.get("semantic_count", 0),
        "expired_count": stats.get("expired_count", 0),
        "avg_importance": float(stats["avg_importance"])
        if stats.get("avg_importance") is not None
        else None,
    }
