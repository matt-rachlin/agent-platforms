import asyncpg
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends

from claw.llm.client import OllamaClient
from claw.server.deps import get_llm, get_pool, get_redis

router = APIRouter()


@router.get("/health")
async def health(
    pool: asyncpg.Pool = Depends(get_pool),
    redis: aioredis.Redis = Depends(get_redis),
    llm: OllamaClient = Depends(get_llm),
):
    checks = {"db": False, "redis": False, "ollama": False}

    try:
        await pool.fetchval("SELECT 1")
        checks["db"] = True
    except Exception:
        pass

    try:
        await redis.ping()
        checks["redis"] = True
    except Exception:
        pass

    try:
        resp = await llm._client.get("/api/tags")
        checks["ollama"] = resp.status_code == 200
    except Exception:
        pass

    ok = all(checks.values())
    return {"status": "ok" if ok else "degraded", **checks}
