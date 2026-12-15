-- A pre-call prediction has no outcome yet. A settled call can lack pricing.
-- Preserve all legacy samples, including the independently randomized pool.
CREATE TABLE difficulty_v22 (
    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run TEXT NOT NULL, task TEXT NOT NULL, model_key TEXT NOT NULL, features_json TEXT NOT NULL,
    assignment_prob REAL NOT NULL CHECK(assignment_prob>0 AND assignment_prob<=1),
    passed INTEGER CHECK(passed IN (0,1)),
    marginal_cost REAL CHECK(marginal_cost>=0),
    latency_seconds REAL CHECK(latency_seconds>=0),
    is_eval_pool INTEGER NOT NULL CHECK(is_eval_pool IN (0,1)), created REAL NOT NULL,
    decision_id TEXT UNIQUE REFERENCES routing_decisions(id) ON DELETE CASCADE,
    predicted_probability REAL CHECK(predicted_probability BETWEEN 0 AND 1),
    quality_lower_bound REAL CHECK(quality_lower_bound BETWEEN 0 AND 1),
    cold_start INTEGER CHECK(cold_start IN (0,1)),
    verification_passed INTEGER CHECK(verification_passed IN (0,1)),
    terminal_outcome TEXT, outcome_source TEXT, settled REAL,
    CHECK(is_eval_pool=0 OR assignment_prob<1),
    CHECK((decision_id IS NULL AND passed IS NOT NULL AND marginal_cost IS NOT NULL AND latency_seconds IS NOT NULL)
       OR (decision_id IS NOT NULL AND is_eval_pool=0 AND predicted_probability IS NOT NULL
           AND quality_lower_bound IS NOT NULL AND cold_start IS NOT NULL))
);
INSERT INTO difficulty_v22(id,project,run,task,model_key,features_json,assignment_prob,passed,
                           marginal_cost,latency_seconds,is_eval_pool,created)
    SELECT id,project,run,task,model_key,features_json,assignment_prob,passed,
           marginal_cost,latency_seconds,is_eval_pool,created FROM routing_difficulty_observations;
DROP TABLE routing_difficulty_observations;
ALTER TABLE difficulty_v22 RENAME TO routing_difficulty_observations;
CREATE INDEX difficulty_model ON routing_difficulty_observations(project,is_eval_pool,model_key,created);
CREATE INDEX difficulty_run ON routing_difficulty_observations(project,run);
CREATE INDEX difficulty_recent ON routing_difficulty_observations(project,created DESC) WHERE decision_id IS NOT NULL;
