-- Memory system for Claw agents (three-tier: working/episodic/semantic)
-- Requires pgvector: CREATE EXTENSION IF NOT EXISTS vector;

SET search_path TO claw, public;

CREATE TABLE IF NOT EXISTS claw.memories (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id        text NOT NULL REFERENCES claw.agents(id),
    type            text NOT NULL CHECK (type IN ('episodic', 'semantic')),
    content         text NOT NULL,
    summary         text,
    source          text,
    importance      real NOT NULL DEFAULT 0.5,
    tags            text[] NOT NULL DEFAULT '{}',
    embedding       vector(384),
    metadata        jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now(),
    accessed_at     timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz
);

CREATE INDEX IF NOT EXISTS idx_memories_agent ON claw.memories(agent_id, type);
CREATE INDEX IF NOT EXISTS idx_memories_importance ON claw.memories(agent_id, importance DESC);
CREATE INDEX IF NOT EXISTS idx_memories_tags ON claw.memories USING gin(tags);
CREATE INDEX IF NOT EXISTS idx_memories_fts ON claw.memories
    USING gin(to_tsvector('english', content));

-- NOTE: Add an IVFFlat index for vector similarity search once the table has enough rows:
--   CREATE INDEX idx_memories_embedding ON claw.memories
--       USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);
-- IVFFlat requires rows to exist before index creation (needs training data).
-- For small tables (<10k rows), the sequential scan is fast enough.
