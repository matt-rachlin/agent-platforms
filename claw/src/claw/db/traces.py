import uuid

import asyncpg

from claw.observe import SpanNode


def _collect_agents(node: SpanNode) -> list[str]:
    seen: set[str] = set()
    stack = [node]
    while stack:
        n = stack.pop()
        seen.add(n.agent_id)
        stack.extend(n.children)
    return sorted(seen)


def _sum_costs(node: SpanNode) -> tuple[int, float]:
    total_tokens = 0
    total_cost = 0.0
    stack = [node]
    while stack:
        n = stack.pop()
        if n.tokens:
            total_tokens += sum(v for v in n.tokens.values() if isinstance(v, int))
        if n.cost_usd:
            total_cost += n.cost_usd
        stack.extend(n.children)
    return total_tokens, total_cost


async def insert_trace(
    pool: asyncpg.Pool,
    run_id: str,
    conversation_id: str,
    tree: SpanNode,
) -> None:
    try:
        conv_uuid = uuid.UUID(conversation_id) if conversation_id else None
    except (ValueError, AttributeError):
        conv_uuid = None

    agents = _collect_agents(tree)
    total_tokens, total_cost = _sum_costs(tree)
    tree_dict = tree.to_dict()

    await pool.execute(
        """
        INSERT INTO traces
            (run_id, conversation_id, root_span, agents_involved,
             total_tokens, total_cost_usd, duration_ms)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (run_id) DO NOTHING
        """,
        run_id,
        conv_uuid,
        tree_dict,
        agents,
        total_tokens,
        total_cost,
        tree.duration_ms,
    )


async def get_traces(
    pool: asyncpg.Pool,
    *,
    conversation_id: str | None = None,
    limit: int = 50,
) -> list[dict]:
    if conversation_id:
        try:
            conv_uuid = uuid.UUID(conversation_id)
        except ValueError:
            return []
        rows = await pool.fetch(
            """
            SELECT id, run_id, conversation_id, agents_involved,
                   total_tokens, total_cost_usd, duration_ms, created_at
            FROM traces
            WHERE conversation_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            conv_uuid,
            limit,
        )
    else:
        rows = await pool.fetch(
            """
            SELECT id, run_id, conversation_id, agents_involved,
                   total_tokens, total_cost_usd, duration_ms, created_at
            FROM traces
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]


async def get_trace_by_run(pool: asyncpg.Pool, run_id: str) -> dict | None:
    row = await pool.fetchrow(
        "SELECT * FROM traces WHERE run_id = $1",
        run_id,
    )
    return dict(row) if row else None
