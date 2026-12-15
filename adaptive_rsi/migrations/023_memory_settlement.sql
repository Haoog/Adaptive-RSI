-- Keep the original pipeline value. Legacy assignments have no attested solver policy.
ALTER TABLE memory_exposures ADD COLUMN policy_id TEXT;
ALTER TABLE memory_exposures ADD COLUMN pipeline_passed INTEGER CHECK(pipeline_passed IN (0,1));
ALTER TABLE memory_exposures ADD COLUMN adopted_at REAL;
ALTER TABLE memory_exposures ADD COLUMN rejected_at REAL;
ALTER TABLE memory_exposures ADD COLUMN rework_at REAL;
ALTER TABLE memory_exposures ADD COLUMN regressed_at REAL;
ALTER TABLE memory_exposures ADD COLUMN reverted_at REAL;
UPDATE memory_exposures SET pipeline_passed=utility_outcome WHERE utility_outcome IN (0,1);
CREATE INDEX memory_randomized ON memory_exposures(project,item_id,task,created)
    WHERE policy_id IS NOT NULL AND mandatory=0 AND assignment_prob>0 AND assignment_prob<1;
