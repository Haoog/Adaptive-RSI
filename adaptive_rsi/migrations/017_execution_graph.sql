CREATE TABLE IF NOT EXISTS graph_checkpoints (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run TEXT NOT NULL, branch TEXT NOT NULL, node TEXT NOT NULL, attempt INTEGER NOT NULL,
    parent_ids_json TEXT NOT NULL, input_digest TEXT NOT NULL, output_ref TEXT NOT NULL,
    status TEXT NOT NULL, version INTEGER NOT NULL, created REAL NOT NULL,
    UNIQUE(run, branch, node, attempt, status)
);
CREATE INDEX IF NOT EXISTS graph_history ON graph_checkpoints(run, seq DESC);
CREATE TABLE IF NOT EXISTS graph_interrupts (
    id TEXT PRIMARY KEY, run TEXT NOT NULL, project TEXT NOT NULL, branch TEXT NOT NULL,
    node TEXT NOT NULL, reason TEXT NOT NULL, options_json TEXT NOT NULL,
    digest TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
    resolution_json TEXT, resolved_by TEXT, created REAL NOT NULL, resolved_at REAL,
    expires REAL NOT NULL, head INTEGER NOT NULL, binding TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS graph_pending ON graph_interrupts(run, branch) WHERE status='pending';
CREATE INDEX IF NOT EXISTS graph_receipts ON graph_interrupts(run, branch, revision DESC);
CREATE TABLE IF NOT EXISTS session_entries (
    id TEXT PRIMARY KEY, run TEXT NOT NULL, role TEXT NOT NULL,
    parent_id TEXT REFERENCES session_entries(id), branch_id TEXT NOT NULL, kind TEXT NOT NULL,
    payload_ref TEXT NOT NULL, token_estimate INTEGER NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS session_branch ON session_entries(run, branch_id, created DESC);
CREATE TABLE IF NOT EXISTS worktree_leases (
    id TEXT PRIMARY KEY, baseline TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
    created REAL NOT NULL, expires REAL NOT NULL, cleanup_json TEXT
);
CREATE INDEX IF NOT EXISTS lease_expiry ON worktree_leases(expires) WHERE cleanup_json IS NULL;
