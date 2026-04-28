-- autoresearch_orchestrator schema v1 stage 3 — batches + branching
-- Run this ON TOP of the existing Stage-1 + Stage-2 schema.

-- ---------------------------------------------------------------------------
-- 1.  batches — batch-level coordination
-- ---------------------------------------------------------------------------
CREATE TABLE batches (
    id SERIAL PRIMARY KEY,
    thesis_id INT NOT NULL REFERENCES theses(id) ON DELETE RESTRICT,
    round INT NOT NULL,
    batch_size INT NOT NULL DEFAULT 4,
    target_k INT NOT NULL DEFAULT 2,
    parent_proposal_id INT REFERENCES proposals(id) ON DELETE SET NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'collecting',
    results JSONB,
    created_at TIMESTAMPTZ DEFAULT now(),
    completed_at TIMESTAMPTZ,
    CONSTRAINT status_check CHECK (status IN (
        'collecting','auditing','selecting','running','complete','halt'
    ))
);

CREATE INDEX idx_batches_thesis ON batches(thesis_id);
CREATE INDEX idx_batches_status  ON batches(status);

-- ---------------------------------------------------------------------------
-- 2.  proposals  — add batch_id
-- ---------------------------------------------------------------------------
ALTER TABLE proposals ADD COLUMN IF NOT EXISTS batch_id INT REFERENCES batches(id) ON DELETE CASCADE;
CREATE INDEX idx_proposals_batch ON proposals(batch_id);

-- ---------------------------------------------------------------------------
-- 3.  agent_turns  — add batch_id for richer NOTIFY payloads
-- ---------------------------------------------------------------------------
ALTER TABLE agent_turns ADD COLUMN IF NOT EXISTS batch_id INT REFERENCES batches(id) ON DELETE CASCADE;

-- ---------------------------------------------------------------------------
-- 4.  update agent_turn_notify to include batch_id
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION agent_turn_notify()
RETURNS TRIGGER AS $$
DECLARE
    payload TEXT;
BEGIN
    payload := json_build_object(
        'turn_id', NEW.id,
        'proposal_id', NEW.proposal_id,
        'parent_turn_id', NEW.parent_turn_id,
        'batch_id', NEW.batch_id,
        'agent_name', NEW.agent_name,
        'action', NEW.action,
        'round', NEW.round
    )::text;
    PERFORM pg_notify('new_turn', payload);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
