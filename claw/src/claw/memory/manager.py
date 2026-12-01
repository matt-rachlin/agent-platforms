import logging
import uuid

import asyncpg

from claw.memory.embeddings import EmbeddingClient

logger = logging.getLogger(__name__)


class MemoryManager:
    def __init__(self, pool: asyncpg.Pool, embeddings: EmbeddingClient):
        self.pool = pool
        self.embeddings = embeddings

    async def store(
        self,
        agent_id: str,
        content: str,
        type: str = "semantic",
        *,
        summary: str | None = None,
        source: str | None = None,
        importance: float = 0.5,
        tags: list[str] | None = None,
        metadata: dict | None = None,
    ) -> uuid.UUID:
        """Store a memory with embedding."""
        embedding = await self.embeddings.embed(content)
        return await self.pool.fetchval(
            """
            INSERT INTO memories (agent_id, type, content, summary, source,
                                  importance, tags, embedding, metadata)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::vector, $9)
            RETURNING id
            """,
            agent_id,
            type,
            content,
            summary,
            source,
            importance,
            tags or [],
            str(embedding),
            metadata or {},
        )

    async def search(
        self,
        agent_id: str,
        query: str,
        *,
        type: str | None = None,
        limit: int = 10,
    ) -> list[dict]:
        """Hybrid search: keyword (tsvector) + semantic (cosine) + recency + importance."""
        embedding = await self.embeddings.embed(query)
        embedding_str = str(embedding)

        # Build query with correct parameter numbering.
        # Base params: $1=agent_id, $2=embedding, $3=query, $4=limit
        # If type filter: $5=type
        params: list = [agent_id, embedding_str, query, limit]
        type_filter = ""
        if type is not None:
            type_filter = "AND type = $5"
            params.append(type)

        rows = await self.pool.fetch(
            f"""
            SELECT id, agent_id, type, content, summary, source, importance, tags,
                   metadata, created_at, accessed_at,
                   1 - (embedding <=> $2::vector) AS semantic_score,
                   ts_rank(to_tsvector('english', content),
                           plainto_tsquery('english', $3)) AS keyword_score
            FROM memories
            WHERE agent_id = $1
              AND (expires_at IS NULL OR expires_at > now())
              {type_filter}
            ORDER BY
                (1 - (embedding <=> $2::vector)) * 0.5 +
                ts_rank(to_tsvector('english', content),
                        plainto_tsquery('english', $3)) * 0.2 +
                importance * 0.2 +
                (1.0 / (EXTRACT(EPOCH FROM (now() - accessed_at)) / 86400 + 1)) * 0.1
                DESC
            LIMIT $4
            """,
            *params,
        )

        # Update accessed_at for retrieved memories
        if rows:
            ids = [r["id"] for r in rows]
            await self.pool.execute(
                "UPDATE memories SET accessed_at = now() WHERE id = ANY($1::uuid[])",
                ids,
            )

        return [dict(r) for r in rows]

    async def recall(self, agent_id: str, query: str, *, limit: int = 5) -> str:
        """Search memories and format for injection into agent context."""
        results = await self.search(agent_id, query, limit=limit)
        if not results:
            return ""

        lines = []
        for r in results:
            summary = r.get("summary") or r["content"][:200]
            mem_type = r["type"]
            lines.append(f"- [{mem_type}] {summary}")
        return "\n".join(lines)

    async def forget(self, agent_id: str, memory_id: uuid.UUID) -> bool:
        """Mark a memory as expired (soft delete)."""
        result = await self.pool.execute(
            "UPDATE memories SET expires_at = now() WHERE id = $1 AND agent_id = $2",
            memory_id,
            agent_id,
        )
        return result == "UPDATE 1"

    async def decay(self, agent_id: str, decay_factor: float = 0.9) -> int:
        """Reduce importance of old episodic memories."""
        result = await self.pool.execute(
            """
            UPDATE memories
            SET importance = importance * $1
            WHERE agent_id = $2 AND type = 'episodic'
              AND accessed_at < now() - interval '7 days'
              AND importance > 0.01
            """,
            decay_factor,
            agent_id,
        )
        # Extract count from "UPDATE N"
        return int(result.split()[-1]) if result else 0

    async def stats(self, agent_id: str) -> dict:
        """Get memory statistics for an agent."""
        row = await self.pool.fetchrow(
            """
            SELECT
                count(*) FILTER (WHERE type = 'episodic') AS episodic_count,
                count(*) FILTER (WHERE type = 'semantic') AS semantic_count,
                count(*) FILTER (WHERE expires_at IS NOT NULL
                                   AND expires_at <= now()) AS expired_count,
                avg(importance) FILTER (WHERE expires_at IS NULL
                                          OR expires_at > now()) AS avg_importance
            FROM memories WHERE agent_id = $1
            """,
            agent_id,
        )
        return dict(row) if row else {}
