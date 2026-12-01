import json
import uuid

import asyncpg
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from claw.db.approvals import get_pending_approval, list_approvals, respond_to_approval
from claw.server.deps import get_pool, get_redis

router = APIRouter()


class ApprovalResponse(BaseModel):
    status: str  # approved | rejected | modified
    modified_params: dict | None = None


def _serialize(row: dict) -> dict:
    return {
        "id": str(row["id"]),
        "conversation_id": str(row["conversation_id"]) if row["conversation_id"] else None,
        "run_id": row["run_id"],
        "agent_id": row["agent_id"],
        "tool_name": row["tool_name"],
        "params": row["params"],
        "status": row["status"],
        "modified_params": row["modified_params"],
        "responded_at": row["responded_at"].isoformat() if row["responded_at"] else None,
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }


@router.get("/approvals/pending")
async def get_pending(pool: asyncpg.Pool = Depends(get_pool)):
    rows = await list_approvals(pool, status="pending")
    return [_serialize(r) for r in rows]


@router.get("/approvals/{approval_id}")
async def get_approval(approval_id: uuid.UUID, pool: asyncpg.Pool = Depends(get_pool)):
    row = await get_pending_approval(pool, approval_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    return _serialize(row)


@router.post("/approvals/{approval_id}/respond")
async def respond(
    approval_id: uuid.UUID,
    body: ApprovalResponse,
    pool: asyncpg.Pool = Depends(get_pool),
    redis: aioredis.Redis = Depends(get_redis),
):
    if body.status not in ("approved", "rejected", "modified"):
        raise HTTPException(status_code=400, detail="status must be approved, rejected, or modified")
    if body.status == "modified" and not body.modified_params:
        raise HTTPException(status_code=400, detail="modified_params required when status=modified")

    row = await get_pending_approval(pool, approval_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    if row["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Approval already {row['status']}")

    updated = await respond_to_approval(pool, approval_id, body.status, body.modified_params)
    if not updated:
        raise HTTPException(status_code=409, detail="Approval already responded")

    run_id = row["run_id"]
    payload = json.dumps({
        "approval_id": str(approval_id),
        "status": body.status,
        "modified_params": body.modified_params,
    })
    await redis.publish(f"claw:approval:{run_id}:response", payload)

    return {"ok": True}
