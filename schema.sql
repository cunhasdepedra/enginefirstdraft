-- autoresearch_orchestrator schema
-- creates the experiments + agent_turns tables with triggers/notify

DROP TABLE IF EXISTS agent_turns CASCADE;
DROP TABLE IF EXISTS experiments CASCADE;

CREATE TABLE experiments (
    id SERIAL PRIMARY KEY,
    round INT NOT NULL,
    proposing_agent VARCHAR(32) NOT NULL,
    proposed_params JSONB NOT NULL,
    proposed_code TEXT,
    status VARCHAR(32) NOT NULL DEFAULT 'proposed',
    audit_notes TEXT,
    results JSONB,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now(),
    CONSTRAINT status_check CHECK (status IN ('proposed','audited','approved','rejected'))
);

-- trigger to auto-update updated_at
CREATE OR REPLACE FUNCTION update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER experiments_updated_at
    BEFORE UPDATE ON experiments
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- agent_turns holds the per-agent directive queue
CREATE TABLE agent_turns (
    id SERIAL PRIMARY KEY,
    experiment_id INT REFERENCES experiments(id) ON DELETE CASCADE,
    round INT NOT NULL,
    agent_name VARCHAR(32) NOT NULL,
    action VARCHAR(32) NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}',
    result_json JSONB,
    acknowledged BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ DEFAULT now(),
    processed_at TIMESTAMPTZ,
    CONSTRAINT action_check CHECK (action IN ('propose','audit','run','report','complete'))
);

-- when a new turn is inserted, NOTIFY other listeners
CREATE OR REPLACE FUNCTION agent_turn_notify()
RETURNS TRIGGER AS $$
DECLARE
    payload TEXT;
BEGIN
    payload := json_build_object(
        'turn_id', NEW.id,
        'experiment_id', NEW.experiment_id,
        'agent_name', NEW.agent_name,
        'action', NEW.action,
        'round', NEW.round
    )::text;
    PERFORM pg_notify('new_turn', payload);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER agent_turn_notify_trigger
    AFTER INSERT ON agent_turns
    FOR EACH ROW EXECUTE FUNCTION agent_turn_notify();
