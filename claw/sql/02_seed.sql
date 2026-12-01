SET search_path TO claw;

-- Seed agents (idempotent)
INSERT INTO claw.agents (id, name, model, metadata) VALUES
    ('ada', 'Ada', 'glm-5:cloud',
     '{"allowed_tools": ["shell", "read_file", "write_file", "list_dir", "delegate", "browser"]}'),
    ('zur', 'Zur', 'glm-5:cloud',
     '{"allowed_tools": ["shell", "read_file", "write_file", "list_dir", "delegate", "browser"]}')
ON CONFLICT (id) DO UPDATE SET
    model = EXCLUDED.model,
    metadata = EXCLUDED.metadata;

-- Clean up removed agents
DELETE FROM claw.agents WHERE id IN ('router', 'general');
