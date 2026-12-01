import uuid

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from claw.db.cron import create_cron_job, delete_cron_job, list_cron_jobs, update_cron_job
from claw.server.deps import get_pool

router = APIRouter()


class CronJobInput(BaseModel):
    name: str
    agent_id: str
    prompt: str
    schedule: str


class CronJobUpdate(BaseModel):
    name: str | None = None
    agent_id: str | None = None
    prompt: str | None = None
    schedule: str | None = None
    enabled: bool | None = None


@router.get("/cron")
async def list_jobs(pool: asyncpg.Pool = Depends(get_pool)):
    jobs = await list_cron_jobs(pool)
    return [
        {
            "id": str(j["id"]),
            "name": j["name"],
            "agent_id": j["agent_id"],
            "prompt": j["prompt"],
            "schedule": j["schedule"],
            "enabled": j["enabled"],
            "last_run_at": j["last_run_at"].isoformat() if j["last_run_at"] else None,
            "next_run_at": j["next_run_at"].isoformat() if j["next_run_at"] else None,
        }
        for j in jobs
    ]


@router.post("/cron")
async def create_job(body: CronJobInput, pool: asyncpg.Pool = Depends(get_pool)):
    try:
        job_id = await create_cron_job(pool, body.name, body.agent_id, body.prompt, body.schedule)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return {"id": str(job_id)}


@router.patch("/cron/{job_id}")
async def update_job(
    job_id: uuid.UUID,
    body: CronJobUpdate,
    pool: asyncpg.Pool = Depends(get_pool),
):
    updated = await update_cron_job(
        pool,
        job_id,
        name=body.name,
        agent_id=body.agent_id,
        prompt=body.prompt,
        schedule=body.schedule,
        enabled=body.enabled,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True}


@router.delete("/cron/{job_id}")
async def delete_job(job_id: uuid.UUID, pool: asyncpg.Pool = Depends(get_pool)):
    deleted = await delete_cron_job(pool, job_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True}
