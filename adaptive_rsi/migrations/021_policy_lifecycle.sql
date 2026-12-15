-- Preserve the existing lifecycle API while keeping the independent evaluation visible.
ALTER TABLE pareto_policies ADD COLUMN evaluation_status TEXT NOT NULL DEFAULT 'pending_evidence'
    CHECK(evaluation_status IN ('pending_evidence','frontier','dominated','rejected'));
ALTER TABLE pareto_policies ADD COLUMN rollback_restored INTEGER CHECK(rollback_restored IN (0,1));
CREATE INDEX pareto_kind ON pareto_policies(project,kind,compat_digest,task_families_json,frontier_status);
