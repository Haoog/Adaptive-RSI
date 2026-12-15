CREATE TABLE IF NOT EXISTS trace_diagnoses (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT, task_family TEXT NOT NULL, earliest_divergence_stage TEXT NOT NULL,
    failure_fingerprint TEXT NOT NULL, hypothesis TEXT NOT NULL,
    minimal_change_json TEXT NOT NULL, simple_baseline_json TEXT NOT NULL,
    counterexample_ref TEXT, verification_plan TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending_investigation','proposed')),
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS trace_recent ON trace_diagnoses(project,created DESC);
CREATE INDEX IF NOT EXISTS trace_cluster ON trace_diagnoses(project,task_family,earliest_divergence_stage,failure_fingerprint);

CREATE TABLE IF NOT EXISTS pareto_policies (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    parent_id TEXT, kind TEXT NOT NULL, diff_json TEXT NOT NULL,
    task_families_json TEXT NOT NULL, compat_digest TEXT NOT NULL, metrics_json TEXT NOT NULL,
    frontier_status TEXT NOT NULL CHECK(frontier_status IN
        ('pending_evidence','frontier','dominated','rejected','stable','retired')),
    promotion_auth_json TEXT, rollback_parent TEXT, created REAL NOT NULL, updated REAL NOT NULL,
    UNIQUE(project,id),
    FOREIGN KEY(project,parent_id) REFERENCES pareto_policies(project,id),
    FOREIGN KEY(project,rollback_parent) REFERENCES pareto_policies(project,id)
);
CREATE INDEX IF NOT EXISTS pareto_cohort ON pareto_policies(project,compat_digest,task_families_json,frontier_status);
CREATE UNIQUE INDEX IF NOT EXISTS pareto_stable ON pareto_policies(project,compat_digest,task_families_json,kind)
    WHERE frontier_status='stable';

CREATE TABLE IF NOT EXISTS routing_decisions (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL, role TEXT NOT NULL, risk TEXT NOT NULL, task_family TEXT NOT NULL,
    selected_provider TEXT, selected_model TEXT,
    assignment_probability REAL NOT NULL CHECK(assignment_probability BETWEEN 0 AND 1),
    quality_lower_bound REAL CHECK(quality_lower_bound BETWEEN 0 AND 1),
    expected_cost_usd REAL CHECK(expected_cost_usd>=0),
    excluded_json TEXT NOT NULL, reason TEXT NOT NULL, locked_by TEXT,
    mode TEXT NOT NULL CHECK(mode IN ('suggestion_only','authorized')), created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS routing_recent ON routing_decisions(project,created DESC);
CREATE INDEX IF NOT EXISTS routing_bucket ON routing_decisions(project,role,risk,created DESC);
CREATE INDEX IF NOT EXISTS routing_costs ON calls(project,run);
CREATE INDEX IF NOT EXISTS routing_run ON routing_decisions(project,run_id,role);
CREATE TRIGGER IF NOT EXISTS routing_immutable BEFORE UPDATE ON routing_decisions
BEGIN
    SELECT RAISE(ABORT, 'Immutable routing decision');
END;

CREATE TABLE IF NOT EXISTS sleep_consolidation_cursor (
    project TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    last_event_seq INTEGER NOT NULL CHECK(last_event_seq>=0), last_run_at REAL NOT NULL,
    status TEXT NOT NULL, summary_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sleep_recent ON sleep_consolidation_cursor(last_run_at);
