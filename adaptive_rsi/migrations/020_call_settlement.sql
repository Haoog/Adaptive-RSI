-- Probes have a call and a run label but no scheduler task. Never infer an
-- outcome from a pre-migration reservation, remote_attempt or missing usage.
CREATE TABLE IF NOT EXISTS call_settlements (
    call_id TEXT PRIMARY KEY NOT NULL REFERENCES calls(id),
    project TEXT NOT NULL, task TEXT, run TEXT NOT NULL, role TEXT NOT NULL,
    request_outcome TEXT NOT NULL CHECK(request_outcome IN ('not_sent','rejected','confirmed','unknown')),
    retry_may_duplicate INTEGER NOT NULL CHECK(retry_may_duplicate IN (0,1)),
    provider_request_id TEXT,
    resolution TEXT NOT NULL DEFAULT 'pending'
        CHECK(resolution IN ('pending','confirmed_not_executed','confirmed_executed','retry_authorized')),
    resolved_by TEXT, resolution_reason TEXT, created REAL NOT NULL, resolved_at REAL
);
CREATE INDEX IF NOT EXISTS settlement_task ON call_settlements(task,resolution,created)
    WHERE request_outcome='unknown' AND retry_may_duplicate=1;
CREATE TABLE IF NOT EXISTS settlement_receipts (
    request_id TEXT PRIMARY KEY NOT NULL, signature TEXT NOT NULL, receipt TEXT NOT NULL
);
