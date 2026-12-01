-- Claw schema in the m database (idempotent)
CREATE SCHEMA IF NOT EXISTS claw;

SET search_path TO claw, public;

-- Trigger function for updated_at
CREATE OR REPLACE FUNCTION claw.update_timestamp()
RETURNS trigger AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Agent registry
CREATE TABLE IF NOT EXISTS claw.agents (
    id          text PRIMARY KEY,
    name        text NOT NULL,
    model       text NOT NULL,
    parent_id   text REFERENCES claw.agents(id),
    enabled     boolean NOT NULL DEFAULT true,
    metadata    jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

DROP TRIGGER IF EXISTS trg_agents_updated ON claw.agents;
CREATE TRIGGER trg_agents_updated
    BEFORE UPDATE ON claw.agents
    FOR EACH ROW EXECUTE FUNCTION claw.update_timestamp();

-- Conversation folders
CREATE TABLE IF NOT EXISTS claw.conversation_folders (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id    text NOT NULL REFERENCES claw.agents(id),
    name        text NOT NULL,
    parent_id   uuid REFERENCES claw.conversation_folders(id),
    position    integer NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_conv_folders_agent ON claw.conversation_folders(agent_id);

-- Conversations
CREATE TABLE IF NOT EXISTS claw.conversations (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id    text NOT NULL REFERENCES claw.agents(id),
    title       text,
    icon        text NOT NULL DEFAULT '💬',
    source      text NOT NULL DEFAULT 'cli',
    external_id text,
    folder_id   uuid REFERENCES claw.conversation_folders(id) ON DELETE SET NULL,
    position    integer NOT NULL DEFAULT 0,
    metadata    jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_conversations_agent ON claw.conversations(agent_id);
CREATE INDEX IF NOT EXISTS idx_conversations_folder ON claw.conversations(folder_id);
CREATE INDEX IF NOT EXISTS idx_conversations_updated ON claw.conversations(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_conversations_external ON claw.conversations(source, external_id);

DROP TRIGGER IF EXISTS trg_conversations_updated ON claw.conversations;
CREATE TRIGGER trg_conversations_updated
    BEFORE UPDATE ON claw.conversations
    FOR EACH ROW EXECUTE FUNCTION claw.update_timestamp();

-- Messages (append-only)
CREATE TABLE IF NOT EXISTS claw.messages (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id uuid NOT NULL REFERENCES claw.conversations(id) ON DELETE CASCADE,
    role            text NOT NULL CHECK (role IN ('system', 'user', 'assistant')),
    content         text NOT NULL,
    model           text,
    token_count     integer,
    duration_ms     integer,
    metadata        jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation ON claw.messages(conversation_id, created_at);

-- Tasks
CREATE TABLE IF NOT EXISTS claw.tasks (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id uuid REFERENCES claw.conversations(id),
    agent_id        text REFERENCES claw.agents(id),
    status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'running', 'completed', 'failed', 'cancelled')),
    description     text NOT NULL,
    result          text,
    metadata        jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON claw.tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_agent ON claw.tasks(agent_id);

DROP TRIGGER IF EXISTS trg_tasks_updated ON claw.tasks;
CREATE TRIGGER trg_tasks_updated
    BEFORE UPDATE ON claw.tasks
    FOR EACH ROW EXECUTE FUNCTION claw.update_timestamp();

-- Cron jobs
CREATE TABLE IF NOT EXISTS claw.cron_jobs (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL,
    agent_id    text NOT NULL REFERENCES claw.agents(id),
    prompt      text NOT NULL,
    schedule    text NOT NULL,
    enabled     boolean NOT NULL DEFAULT true,
    last_run_at timestamptz,
    next_run_at timestamptz,
    metadata    jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_cron_jobs_enabled ON claw.cron_jobs(enabled, next_run_at);

DROP TRIGGER IF EXISTS trg_cron_jobs_updated ON claw.cron_jobs;
CREATE TRIGGER trg_cron_jobs_updated
    BEFORE UPDATE ON claw.cron_jobs
    FOR EACH ROW EXECUTE FUNCTION claw.update_timestamp();
