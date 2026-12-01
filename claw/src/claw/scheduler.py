import asyncio
import logging

import asyncpg

from claw.agent.router import RouterAgent
from claw.db.cron import get_due_jobs, mark_job_run

logger = logging.getLogger("claw.scheduler")

CHECK_INTERVAL = 30


async def run_scheduler(pool: asyncpg.Pool, router_agent: RouterAgent) -> None:
    logger.info("Scheduler started (check every %ds)", CHECK_INTERVAL)
    while True:
        try:
            await _check_and_run(pool, router_agent)
        except asyncio.CancelledError:
            logger.info("Scheduler stopped")
            return
        except Exception:
            logger.exception("Scheduler error")
        await asyncio.sleep(CHECK_INTERVAL)


async def _check_and_run(pool: asyncpg.Pool, router_agent: RouterAgent) -> None:
    jobs = await get_due_jobs(pool)
    if not jobs:
        return

    logger.info("Running %d due cron job(s)", len(jobs))
    for job in jobs:
        asyncio.create_task(_execute_job(pool, router_agent, job))


async def _execute_job(pool: asyncpg.Pool, router_agent: RouterAgent, job: dict) -> None:
    job_name = job["name"]
    agent_id = job["agent_id"]
    prompt = job["prompt"]

    logger.info("Executing cron job '%s' → agent '%s'", job_name, agent_id)
    try:
        _agent_id, _conv_id, stream = await router_agent.route(
            prompt,
            agent_id=agent_id,
            source="cron",
            external_id=str(job["id"]),
        )

        # Consume the stream
        async for chunk in stream:
            if chunk.done:
                break

        await mark_job_run(pool, job["id"], job["schedule"])
        logger.info("Cron job '%s' completed", job_name)

    except Exception:
        logger.exception("Cron job '%s' failed", job_name)
