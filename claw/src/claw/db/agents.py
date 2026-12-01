import asyncpg


async def list_agents(pool: asyncpg.Pool, *, enabled_only: bool = True) -> list[dict]:
    query = "SELECT * FROM agents"
    if enabled_only:
        query += " WHERE enabled = true"
    query += " ORDER BY id"
    rows = await pool.fetch(query)
    return [dict(r) for r in rows]


async def get_agent(pool: asyncpg.Pool, agent_id: str) -> dict | None:
    row = await pool.fetchrow("SELECT * FROM agents WHERE id = $1", agent_id)
    return dict(row) if row else None
