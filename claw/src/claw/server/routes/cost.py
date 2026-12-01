import uuid

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query

from claw.db.cost import get_cost_by_conversation, get_cost_summary, get_session_cost_summary
from claw.server.deps import get_pool

router = APIRouter(prefix="/cost", tags=["cost"])

# In-memory budget (simple for now)
_session_budget: float | None = None


@router.post("/budget")
async def set_budget(body: dict):
    global _session_budget
    _session_budget = body.get("amount")
    return {"budget": _session_budget}


@router.get("/budget")
async def get_budget():
    return {"budget": _session_budget}


@router.get("/session/summary")
async def cost_session(
    session_id: uuid.UUID | None = Query(None),
    hours: float | None = Query(None, description="Last N hours"),
    pool: asyncpg.Pool = Depends(get_pool),
):
    """Aggregated cost for a session or recent time window."""
    if session_id is None and hours is None:
        raise HTTPException(status_code=400, detail="Provide session_id or hours")
    return await get_session_cost_summary(pool, session_id=session_id, since_hours=hours)


@router.get("/{conv_id}")
async def cost_by_conversation(
    conv_id: uuid.UUID,
    pool: asyncpg.Pool = Depends(get_pool),
):
    """Per-call cost breakdown for a conversation."""
    summary = await get_cost_summary(pool, conv_id)
    entries = await get_cost_by_conversation(pool, conv_id)
    # Serialize UUIDs and datetimes
    for e in entries:
        e["id"] = str(e["id"])
        e["created_at"] = e["created_at"].isoformat()
    return {**summary, "entries": entries}
