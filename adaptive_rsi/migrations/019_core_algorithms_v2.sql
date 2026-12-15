CREATE TABLE IF NOT EXISTS memory_exposures (
    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run TEXT NOT NULL, task TEXT NOT NULL, item_id TEXT NOT NULL, item_kind TEXT NOT NULL,
    exposed INTEGER NOT NULL CHECK(exposed IN (0,1)), selected INTEGER NOT NULL CHECK(selected IN (0,1)),
    assignment_prob REAL NOT NULL CHECK(assignment_prob BETWEEN 0 AND 1),
    utility_outcome REAL, token_cost INTEGER NOT NULL CHECK(token_cost>=0),
    mandatory INTEGER NOT NULL CHECK(mandatory IN (0,1)), created REAL NOT NULL,
    CHECK(mandatory=0 OR (selected=1 AND exposed=1 AND assignment_prob=1)),
    UNIQUE(run, item_id)
);
CREATE INDEX IF NOT EXISTS memory_exposures_item ON memory_exposures(project,item_id,created);
CREATE TABLE IF NOT EXISTS routing_difficulty_observations (
    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run TEXT NOT NULL, task TEXT NOT NULL, model_key TEXT NOT NULL, features_json TEXT NOT NULL,
    assignment_prob REAL NOT NULL CHECK(assignment_prob>0 AND assignment_prob<=1),
    passed INTEGER NOT NULL CHECK(passed IN (0,1)),
    marginal_cost REAL NOT NULL CHECK(marginal_cost>=0),
    latency_seconds REAL NOT NULL CHECK(latency_seconds>=0),
    is_eval_pool INTEGER NOT NULL CHECK(is_eval_pool IN (0,1)), created REAL NOT NULL,
    CHECK(is_eval_pool=0 OR assignment_prob<1)
);
CREATE INDEX IF NOT EXISTS difficulty_model ON routing_difficulty_observations(project,is_eval_pool,model_key,created);
CREATE TABLE IF NOT EXISTS hypothesis_runs (
    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run TEXT NOT NULL, task TEXT NOT NULL, hypothesis_id TEXT NOT NULL,
    branch_label TEXT NOT NULL CHECK(branch_label IN ('A','B')),
    root_symbols_json TEXT NOT NULL, causal_claim TEXT NOT NULL, status TEXT NOT NULL,
    cost REAL NOT NULL CHECK(cost>=0), passed INTEGER NOT NULL CHECK(passed IN (0,1)),
    selected INTEGER NOT NULL CHECK(selected IN (0,1)), any_correct INTEGER NOT NULL CHECK(any_correct IN (0,1)),
    created REAL NOT NULL, UNIQUE(project,run,task,branch_label)
);
CREATE UNIQUE INDEX IF NOT EXISTS hypothesis_selected ON hypothesis_runs(project,run,task) WHERE selected=1;
