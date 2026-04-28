-- autoresearch_orchestrator schema v1
-- Stage 1: thesis + lineage + backtest_runs
-- Safe migration: new tables created alongside old ones; old tables kept
-- as *_old for rollback.  Run this inside a single transaction if possible.
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- 0.  Guard clause — skip if already migrated
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.tables
               WHERE table_schema = 'public' AND table_name = 'theses')
    THEN
        RAISE NOTICE 'Schema v1 already present.  Nothing to do.';
        RETURN;
    END IF;
END
$$;

-- ---------------------------------------------------------------------------
-- 1.  Remove old FK on agent_turns.experiment_id so we can rename parent
-- ---------------------------------------------------------------------------
ALTER TABLE agent_turns DROP CONSTRAINT IF EXISTS agent_turns_experiment_id_fkey;

-- ---------------------------------------------------------------------------
-- 2.  Rename old tables out of the way (keep data for rollback)
-- ---------------------------------------------------------------------------
ALTER TABLE IF EXISTS experiments RENAME TO experiments_old;

-- ---------------------------------------------------------------------------
-- 3.  theses  — immutable seed definition
-- ---------------------------------------------------------------------------
CREATE TABLE theses (
    id SERIAL PRIMARY KEY,
    name VARCHAR(128) NOT NULL,
    thesis_yaml JSONB NOT NULL DEFAULT '{}',
    parameter_space JSONB NOT NULL DEFAULT '{}',
    must_use TEXT[] NOT NULL DEFAULT '{}',
    must_not_change TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ DEFAULT now()
);

-- Default thesis for vturnover baseline (migrated rows anchor here)
INSERT INTO theses (name, thesis_yaml, parameter_space, must_use, must_not_change)
VALUES (
    'vturnover_baseline',
    '{
        "domain": "crypto_binance_perps",
        "bars": "5m",
        "universe": "low_oi_basket",
        "ranking": "peak_oi_distance",
        "entry_trigger": "turnover_multiple_threshold_cross",
        "exit": [6, 24, 48],
        "direction": "short"
    }'::jsonb,
    '{
        "turnover_threshold": {"type": "float", "min": 0.5, "max": 5.0},
        "cooldown_hours": {"type": "float", "min": 6, "max": 168},
        "oi_basket_n": {"type": "int", "min": 10, "max": 300}
    }'::jsonb,
    ARRAY['turnover_threshold', 'oi_basket_n', 'cooldown_hours'],
    ARRAY[]::TEXT[]
);

-- ---------------------------------------------------------------------------
-- 4.  proposals  — supersedes experiments, adds lineage
-- ---------------------------------------------------------------------------
CREATE TABLE proposals (
    id SERIAL PRIMARY KEY,
    thesis_id INT NOT NULL REFERENCES theses(id) ON DELETE RESTRICT,
    parent_id INT REFERENCES proposals(id) ON DELETE SET NULL,
    round INT NOT NULL,
    proposing_agent VARCHAR(32) NOT NULL,
    proposed_params JSONB NOT NULL,
    proposed_code TEXT,
    status VARCHAR(32) NOT NULL DEFAULT 'proposed',
    audit_notes TEXT,
    results JSONB,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now(),
    CONSTRAINT status_check CHECK (status IN (
        'proposed','audited','approved','rejected',
        'running','complete','error','halt'
    ))
);

CREATE INDEX idx_proposals_thesis ON proposals(thesis_id);
CREATE INDEX idx_proposals_parent  ON proposals(parent_id);
CREATE INDEX idx_proposals_status  ON proposals(status);

-- auto-update updated_at
CREATE TRIGGER proposals_updated_at
    BEFORE UPDATE ON proposals
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ---------------------------------------------------------------------------
-- 4a.  Migrate data from experiments_old → proposals
-- ---------------------------------------------------------------------------
INSERT INTO proposals (id, thesis_id, parent_id, round, proposing_agent,
                       proposed_params, proposed_code, status, audit_notes,
                       results, created_at, updated_at)
SELECT id,
       1 AS thesis_id,          -- anchor to default thesis
       NULL::INT AS parent_id,
       round,
       proposing_agent,
       proposed_params,
       proposed_code,
       status,
       audit_notes,
       results,
       created_at,
       updated_at
FROM experiments_old
ORDER BY id;

-- Reset sequence so next INSERT gets correct id
SELECT setval('proposals_id_seq', COALESCE((SELECT MAX(id) FROM proposals), 1));

-- ---------------------------------------------------------------------------
-- 5.  backtest_runs  — structured metrics table (extracted from JSONB blob)
-- ---------------------------------------------------------------------------
CREATE TABLE backtest_runs (
    id SERIAL PRIMARY KEY,
    proposal_id INT NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    horizon_h INT,
    sharpe FLOAT,
    avg_return FLOAT,
    n_episodes INT,
    max_dd FLOAT,
    metrics_json JSONB DEFAULT '{}',
    artifacts_dir TEXT,
    created_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_backtest_proposal ON backtest_runs(proposal_id);

-- ---------------------------------------------------------------------------
-- 6.  agent_turns  — enrich, wire FK to proposals
-- ---------------------------------------------------------------------------
ALTER TABLE agent_turns
    ADD COLUMN IF NOT EXISTS proposal_id INT REFERENCES proposals(id) ON DELETE CASCADE,
    ADD COLUMN IF NOT EXISTS parent_turn_id INT REFERENCES agent_turns(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS audit_notes TEXT;

-- Populate proposal_id from experiment_id mapping
UPDATE agent_turns t
SET proposal_id = t.experiment_id
WHERE t.proposal_id IS NULL;

-- Drop old experiment_id column (keep if you want backward compat; we keep silently)
-- ALTER TABLE agent_turns DROP COLUMN IF EXISTS experiment_id;

CREATE INDEX idx_turns_proposal ON agent_turns(proposal_id);
CREATE INDEX idx_turns_parent   ON agent_turns(parent_turn_id);

-- ---------------------------------------------------------------------------
-- 7.  Ensure the update_updated_at() function exists (idempotent)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- 8.  Re-create LISTEN/NOTIFY trigger on agent_turns (idempotent)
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
        'agent_name', NEW.agent_name,
        'action', NEW.action,
        'round', NEW.round
    )::text;
    PERFORM pg_notify('new_turn', payload);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Drop old trigger if exists (it won't reference new columns)
DROP TRIGGER IF EXISTS agent_turn_notify_trigger ON agent_turns;

CREATE TRIGGER agent_turn_notify_trigger
    AFTER INSERT ON agent_turns
    FOR EACH ROW EXECUTE FUNCTION agent_turn_notify();
