-- Claw v2 schema migration
-- Tables: traces, cost_ledger, approvals, sessions

SET search_path TO claw, public;

-- traces: full agentic run traces with span trees
CREATE TABLE IF NOT EXISTS claw.traces (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id uuid REFERENCES claw.conversations(id) ON DELETE CASCADE,
    run_id          text NOT NULL UNIQUE,
    root_span       jsonb NOT NULL,
    agents_involved text[] DEFAULT '{}',
    total_tokens    integer DEFAULT 0,
    total_cost_usd  real DEFAULT 0.0,
    duration_ms     integer,
    created_at      timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS traces_conversation_id_idx ON claw.traces (conversation_id);
CREATE INDEX IF NOT EXISTS traces_run_id_idx ON claw.traces (run_id);

-- cost_ledger: per-call cost accounting
CREATE TABLE IF NOT EXISTS claw.cost_ledger (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id uuid REFERENCES claw.conversations(id) ON DELETE CASCADE,
    agent_id        text REFERENCES claw.agents(id),
    model           text NOT NULL,
    input_tokens    integer DEFAULT 0,
    output_tokens   integer DEFAULT 0,
    cost_usd        real DEFAULT 0.0,
    span_id         text,
    run_id          text,
    created_at      timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS cost_ledger_conversation_id_idx ON claw.cost_ledger (conversation_id);
CREATE INDEX IF NOT EXISTS cost_ledger_agent_id_idx ON claw.cost_ledger (agent_id);
CREATE INDEX IF NOT EXISTS cost_ledger_run_id_idx ON claw.cost_ledger (run_id);

-- approvals: human-in-the-loop tool approval requests
CREATE TABLE IF NOT EXISTS claw.approvals (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id uuid REFERENCES claw.conversations(id) ON DELETE CASCADE,
    run_id          text NOT NULL,
    agent_id        text REFERENCES claw.agents(id),
    tool_name       text NOT NULL,
    params          jsonb DEFAULT '{}',
    status          text DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'modified', 'timed_out')),
    modified_params jsonb,
    responded_at    timestamptz,
    created_at      timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS approvals_run_id_idx ON claw.approvals (run_id);
CREATE INDEX IF NOT EXISTS approvals_pending_idx ON claw.approvals (status) WHERE status = 'pending';

-- sessions: named multi-conversation sessions
CREATE TABLE IF NOT EXISTS claw.sessions (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name             text NOT NULL,
    agent_id         text REFERENCES claw.agents(id),
    conversation_ids uuid[] DEFAULT '{}',
    metadata         jsonb DEFAULT '{}',
    created_at       timestamptz DEFAULT now(),
    updated_at       timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS sessions_agent_id_idx ON claw.sessions (agent_id);

CREATE OR REPLACE FUNCTION claw.sessions_set_updated_at()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS sessions_updated_at ON claw.sessions;
CREATE TRIGGER sessions_updated_at
    BEFORE UPDATE ON claw.sessions
    FOR EACH ROW EXECUTE FUNCTION claw.sessions_set_updated_at();
