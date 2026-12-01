import uuid

import asyncpg


async def create_approval(
    pool: asyncpg.Pool,
    conv_id: uuid.UUID,
    run_id: str,
    agent_id: str,
    tool_name: str,
    params: dict,
) -> uuid.UUID:
    return await pool.fetchval(
        """
        INSERT INTO approvals (conversation_id, run_id, agent_id, tool_name, params)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
        """,
        conv_id,
        run_id,
        agent_id,
        tool_name,
        params,
    )


async def get_pending_approval(pool: asyncpg.Pool, approval_id: uuid.UUID) -> dict | None:
    row = await pool.fetchrow("SELECT * FROM approvals WHERE id = $1", approval_id)
    return dict(row) if row else None


async def respond_to_approval(
    pool: asyncpg.Pool,
    approval_id: uuid.UUID,
    status: str,
    modified_params: dict | None = None,
) -> bool:
    result = await pool.execute(
        """
        UPDATE approvals
        SET status = $1, modified_params = $2, responded_at = now()
        WHERE id = $3 AND status = 'pending'
        """,
        status,
        modified_params,
        approval_id,
    )
    return result == "UPDATE 1"


async def list_approvals(
    pool: asyncpg.Pool,
    conv_id: uuid.UUID | None = None,
    status: str | None = None,
) -> list[dict]:
    conditions = []
    args: list = []
    idx = 1

    if conv_id is not None:
        conditions.append(f"conversation_id = ${idx}")
        args.append(conv_id)
        idx += 1
    if status is not None:
        conditions.append(f"status = ${idx}")
        args.append(status)
        idx += 1

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = await pool.fetch(
        f"SELECT * FROM approvals {where} ORDER BY created_at DESC",
        *args,
    )
    return [dict(r) for r in rows]
