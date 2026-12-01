import uuid
from datetime import datetime

import asyncpg
from croniter import croniter


def compute_next_run(schedule: str, base: datetime | None = None) -> datetime:
    cron = croniter(schedule, base or datetime.now())
    return cron.get_next(datetime)


async def create_cron_job(
    pool: asyncpg.Pool,
    name: str,
    agent_id: str,
    prompt: str,
    schedule: str,
) -> uuid.UUID:
    next_run = compute_next_run(schedule)
    return await pool.fetchval(
        """
        INSERT INTO cron_jobs (name, agent_id, prompt, schedule, next_run_at)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
        """,
        name,
        agent_id,
        prompt,
        schedule,
        next_run,
    )


async def list_cron_jobs(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM cron_jobs ORDER BY created_at")
    return [dict(r) for r in rows]


async def get_cron_job(pool: asyncpg.Pool, job_id: uuid.UUID) -> dict | None:
    row = await pool.fetchrow("SELECT * FROM cron_jobs WHERE id = $1", job_id)
    return dict(row) if row else None


async def update_cron_job(
    pool: asyncpg.Pool,
    job_id: uuid.UUID,
    *,
    name: str | None = None,
    agent_id: str | None = None,
    prompt: str | None = None,
    schedule: str | None = None,
    enabled: bool | None = None,
) -> bool:
    sets: list[str] = []
    args: list = []
    idx = 1

    for field, value in [
        ("name", name),
        ("agent_id", agent_id),
        ("prompt", prompt),
        ("schedule", schedule),
        ("enabled", enabled),
    ]:
        if value is not None:
            sets.append(f"{field} = ${idx}")
            args.append(value)
            idx += 1

    if not sets:
        return False

    # Recompute next_run if schedule changed
    if schedule is not None:
        sets.append(f"next_run_at = ${idx}")
        args.append(compute_next_run(schedule))
        idx += 1

    args.append(job_id)
    query = f"UPDATE cron_jobs SET {', '.join(sets)} WHERE id = ${idx}"
    result = await pool.execute(query, *args)
    return result == "UPDATE 1"


async def delete_cron_job(pool: asyncpg.Pool, job_id: uuid.UUID) -> bool:
    result = await pool.execute("DELETE FROM cron_jobs WHERE id = $1", job_id)
    return result == "DELETE 1"


async def get_due_jobs(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM cron_jobs WHERE enabled = true AND next_run_at <= now()")
    return [dict(r) for r in rows]


async def mark_job_run(pool: asyncpg.Pool, job_id: uuid.UUID, schedule: str) -> None:
    next_run = compute_next_run(schedule)
    await pool.execute(
        "UPDATE cron_jobs SET last_run_at = now(), next_run_at = $1 WHERE id = $2",
        next_run,
        job_id,
    )
