"""Session management — group related conversations."""
import logging
import uuid
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from claw.server.deps import get_pool

logger = logging.getLogger("claw.routes.sessions")
router = APIRouter(prefix="/sessions", tags=["sessions"])

class SessionCreate(BaseModel):
    name: str
    agent_id: str
    conversation_ids: list[str] = []

@router.get("")
async def list_sessions(agent_id: str | None = None, pool=Depends(get_pool)):
    if agent_id:
        rows = await pool.fetch("SELECT * FROM sessions WHERE agent_id = $1 ORDER BY updated_at DESC", agent_id)
    else:
        rows = await pool.fetch("SELECT * FROM sessions ORDER BY updated_at DESC")
    return {"sessions": [dict(r) for r in rows]}

@router.post("")
async def create_session(body: SessionCreate, pool=Depends(get_pool)):
    conv_uuids = [uuid.UUID(c) for c in body.conversation_ids]
    row = await pool.fetchrow(
        "INSERT INTO sessions (name, agent_id, conversation_ids) VALUES ($1, $2, $3) RETURNING id",
        body.name, body.agent_id, conv_uuids,
    )
    return {"id": str(row["id"])}
