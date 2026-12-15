CREATE TABLE IF NOT EXISTS project_knowledge (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    branch TEXT NOT NULL CHECK(length(branch)>0),
    kind TEXT NOT NULL CHECK(kind IN ('repository_fact','failure_pattern','maintenance_rule','verification_asset')),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    validity_json TEXT NOT NULL,
    risk_level TEXT NOT NULL CHECK(risk_level IN ('low','medium','high','critical')),
    status TEXT NOT NULL CHECK(status IN ('confirmed','needs_reverify','superseded','revoked','compressed')),
    supersedes TEXT,
    legacy_rule_id TEXT,
    hit_count INTEGER NOT NULL DEFAULT 0,
    proven_count INTEGER NOT NULL DEFAULT 0,
    last_verified_at REAL,
    consolidated REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    UNIQUE(project, id),
    UNIQUE(project, legacy_rule_id),
    FOREIGN KEY(project, supersedes) REFERENCES project_knowledge(project, id)
);
CREATE INDEX IF NOT EXISTS knowledge_lookup ON project_knowledge(project, branch, status, kind);
CREATE INDEX IF NOT EXISTS knowledge_sweep ON project_knowledge(project, status, consolidated, id);
CREATE INDEX IF NOT EXISTS knowledge_scope ON project_knowledge(project, branch, kind, scope_json, title);

CREATE TABLE IF NOT EXISTS knowledge_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    knowledge_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('recorded','confirmed','injected','hit','reverified','invalidated',
        'superseded','revoked','compiled_guardrail','prevented_regression','compressed','guardrail_hit','guardrail_reviewed','tier_changed')),
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    commit_sha TEXT,
    evidence_json TEXT NOT NULL,
    created REAL NOT NULL,
    FOREIGN KEY(project, knowledge_id) REFERENCES project_knowledge(project, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS knowledge_history ON knowledge_events(project, knowledge_id, seq);
CREATE INDEX IF NOT EXISTS knowledge_by_run ON knowledge_events(run_id, seq);

CREATE TABLE IF NOT EXISTS learning_candidates (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    branch TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('correctness_fix','scope_shrink','verification_addition')),
    commit_sha TEXT NOT NULL,
    paths_json TEXT NOT NULL,
    rule TEXT NOT NULL,
    reason TEXT NOT NULL,
    validation_gap TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','confirmed','ignored')),
    knowledge_id TEXT,
    decided_by TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    FOREIGN KEY(project, knowledge_id) REFERENCES project_knowledge(project, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS learning_pending ON learning_candidates(project, status, created);

CREATE TABLE IF NOT EXISTS guardrail_assets (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    knowledge_id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    tier TEXT NOT NULL CHECK(tier IN ('observe','advise','enforce')),
    spec_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    false_positives INTEGER NOT NULL DEFAULT 0,
    true_catches INTEGER NOT NULL DEFAULT 0,
    confirmed_by TEXT,
    status TEXT NOT NULL CHECK(status IN ('active','retired')),
    created REAL NOT NULL,
    updated REAL NOT NULL,
    CHECK(tier<>'enforce' OR length(coalesce(confirmed_by,''))>0),
    FOREIGN KEY(project, knowledge_id) REFERENCES project_knowledge(project, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS active_guardrails ON guardrail_assets(project, status, knowledge_id);
