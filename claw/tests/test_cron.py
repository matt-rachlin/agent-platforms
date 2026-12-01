from datetime import datetime

import pytest

from claw.db.cron import (
    compute_next_run,
    create_cron_job,
    delete_cron_job,
    get_cron_job,
    list_cron_jobs,
    update_cron_job,
)
from claw.db.pool import create_pool


@pytest.fixture
async def pool():
    p = await create_pool("postgresql:///m?host=/var/run/postgresql")
    yield p
    await p.close()


def test_compute_next_run():
    base = datetime(2026, 1, 1, 0, 0, 0)
    next_run = compute_next_run("*/5 * * * *", base)
    assert next_run.minute == 5
    assert next_run.hour == 0


def test_compute_next_run_hourly():
    base = datetime(2026, 1, 1, 0, 30, 0)
    next_run = compute_next_run("0 * * * *", base)
    assert next_run.minute == 0
    assert next_run.hour == 1


@pytest.mark.asyncio
async def test_cron_crud(pool):
    # Create
    job_id = await create_cron_job(pool, "test-job", "ada", "say hello", "*/5 * * * *")
    assert job_id is not None

    # Get
    job = await get_cron_job(pool, job_id)
    assert job["name"] == "test-job"
    assert job["agent_id"] == "ada"
    assert job["prompt"] == "say hello"
    assert job["schedule"] == "*/5 * * * *"
    assert job["enabled"] is True
    assert job["next_run_at"] is not None

    # List
    jobs = await list_cron_jobs(pool)
    assert any(j["id"] == job_id for j in jobs)

    # Update
    updated = await update_cron_job(pool, job_id, name="renamed", enabled=False)
    assert updated
    job = await get_cron_job(pool, job_id)
    assert job["name"] == "renamed"
    assert job["enabled"] is False

    # Delete
    deleted = await delete_cron_job(pool, job_id)
    assert deleted
    assert await get_cron_job(pool, job_id) is None


@pytest.mark.asyncio
async def test_delete_nonexistent(pool):
    import uuid

    result = await delete_cron_job(pool, uuid.uuid4())
    assert not result
