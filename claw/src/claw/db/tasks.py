import uuid

import asyncpg


async def create_task(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
    agent_id: str,
    description: str,
    *,
    metadata: dict | None = None,
) -> uuid.UUID:
    return await pool.fetchval(
        """
        INSERT INTO tasks (conversation_id, agent_id, description, metadata)
        VALUES ($1, $2, $3, $4)
        RETURNING id
        """,
        conversation_id,
        agent_id,
        description,
        metadata or {},
    )


async def update_task(
    pool: asyncpg.Pool,
    task_id: uuid.UUID,
    *,
    status: str | None = None,
    result: str | None = None,
) -> bool:
    sets: list[str] = []
    args: list = []
    idx = 1

    if status is not None:
        sets.append(f"status = ${idx}")
        args.append(status)
        idx += 1
    if result is not None:
        sets.append(f"result = ${idx}")
        args.append(result)
        idx += 1

    if not sets:
        return False

    args.append(task_id)
    query = f"UPDATE tasks SET {', '.join(sets)} WHERE id = ${idx}"
    res = await pool.execute(query, *args)
    return res == "UPDATE 1"


async def get_tasks(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT * FROM tasks
        WHERE conversation_id = $1
        ORDER BY created_at
        """,
        conversation_id,
    )
    return [dict(r) for r in rows]


async def get_task(pool: asyncpg.Pool, task_id: uuid.UUID) -> dict | None:
    row = await pool.fetchrow("SELECT * FROM tasks WHERE id = $1", task_id)
    return dict(row) if row else None
