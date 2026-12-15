CREATE TABLE IF NOT EXISTS shadow_observations (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    role TEXT NOT NULL CHECK(role IN ('planning','review','discovery')),
    cohort TEXT NOT NULL,
    context_json TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    created REAL NOT NULL,
    finished REAL,
    results_json TEXT,
    verdict_json TEXT
);
CREATE INDEX IF NOT EXISTS shadow_recent ON shadow_observations(project, created DESC);
CREATE INDEX IF NOT EXISTS shadow_cohort ON shadow_observations(project, cohort, created);
