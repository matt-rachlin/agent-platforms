"""DB functions for cost_ledger table."""

import uuid

import asyncpg


async def insert_cost_entry(
    pool: asyncpg.Pool,
    *,
    conv_id: uuid.UUID,
    agent_id: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    span_id: str | None = None,
    run_id: str | None = None,
) -> uuid.UUID:
    return await pool.fetchval(
        """
        INSERT INTO cost_ledger
            (conversation_id, agent_id, model, input_tokens, output_tokens, cost_usd, span_id, run_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        RETURNING id
        """,
        conv_id,
        agent_id,
        model,
        input_tokens,
        output_tokens,
        cost_usd,
        span_id,
        run_id,
    )


async def get_cost_by_conversation(pool: asyncpg.Pool, conv_id: uuid.UUID) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT id, agent_id, model, input_tokens, output_tokens, cost_usd, span_id, run_id, created_at
        FROM cost_ledger
        WHERE conversation_id = $1
        ORDER BY created_at ASC
        """,
        conv_id,
    )
    return [dict(r) for r in rows]


async def get_cost_summary(pool: asyncpg.Pool, conv_id: uuid.UUID) -> dict:
    """Return totals + per-agent breakdown for a conversation."""
    rows = await pool.fetch(
        """
        SELECT agent_id, model,
               SUM(input_tokens)  AS input_tokens,
               SUM(output_tokens) AS output_tokens,
               SUM(cost_usd)      AS cost_usd,
               COUNT(*)           AS calls
        FROM cost_ledger
        WHERE conversation_id = $1
        GROUP BY agent_id, model
        ORDER BY cost_usd DESC
        """,
        conv_id,
    )

    breakdown = [dict(r) for r in rows]
    total_input = sum(r["input_tokens"] for r in breakdown)
    total_output = sum(r["output_tokens"] for r in breakdown)
    total_cost = sum(r["cost_usd"] for r in breakdown)
    total_calls = sum(r["calls"] for r in breakdown)

    return {
        "conversation_id": str(conv_id),
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_cost_usd": total_cost,
        "total_calls": total_calls,
        "breakdown": breakdown,
    }


async def get_session_cost_summary(
    pool: asyncpg.Pool,
    *,
    session_id: uuid.UUID | None = None,
    since_hours: float | None = None,
) -> dict:
    """Return cost totals for a session or recent time window."""
    if session_id is not None:
        rows = await pool.fetch(
            """
            SELECT cl.agent_id, cl.model,
                   SUM(cl.input_tokens)  AS input_tokens,
                   SUM(cl.output_tokens) AS output_tokens,
                   SUM(cl.cost_usd)      AS cost_usd,
                   COUNT(*)              AS calls
            FROM cost_ledger cl
            JOIN sessions s ON cl.conversation_id = ANY(s.conversation_ids)
            WHERE s.id = $1
            GROUP BY cl.agent_id, cl.model
            ORDER BY cost_usd DESC
            """,
            session_id,
        )
        label = str(session_id)
    elif since_hours is not None:
        rows = await pool.fetch(
            """
            SELECT agent_id, model,
                   SUM(input_tokens)  AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(cost_usd)      AS cost_usd,
                   COUNT(*)           AS calls
            FROM cost_ledger
            WHERE created_at >= now() - ($1 || ' hours')::interval
            GROUP BY agent_id, model
            ORDER BY cost_usd DESC
            """,
            str(since_hours),
        )
        label = f"last_{since_hours}h"
    else:
        rows = await pool.fetch(
            """
            SELECT agent_id, model,
                   SUM(input_tokens)  AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(cost_usd)      AS cost_usd,
                   COUNT(*)           AS calls
            FROM cost_ledger
            GROUP BY agent_id, model
            ORDER BY cost_usd DESC
            """,
        )
        label = "all_time"

    breakdown = [dict(r) for r in rows]
    return {
        "scope": label,
        "total_input_tokens": sum(r["input_tokens"] for r in breakdown),
        "total_output_tokens": sum(r["output_tokens"] for r in breakdown),
        "total_cost_usd": sum(r["cost_usd"] for r in breakdown),
        "total_calls": sum(r["calls"] for r in breakdown),
        "breakdown": breakdown,
    }
