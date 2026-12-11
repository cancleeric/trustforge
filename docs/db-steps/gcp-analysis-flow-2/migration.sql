-- analysis_flow 補充 migration：runtime 加的欄位＋TrustFeatureStore 表（#1517）
-- 對齊 _init_schema 的 additive migration（base schema 之後 runtime ALTER 的部分）。
BEGIN;
GRANT trustforge_owner_role TO postgres;

-- analysis_jobs 缺欄（_init_schema runtime ADD COLUMN）
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'scheduled';
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS priority BIGINT NOT NULL DEFAULT 100;
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS atomic_batch_id TEXT;
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS atomic_mode TEXT;
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS formal_operation_id TEXT;
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS formal_provider_operation_id TEXT;
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS formal_reservation_id TEXT;
ALTER TABLE trustforge.analysis_jobs ADD COLUMN IF NOT EXISTS formal_max_reserved_cost TEXT;
CREATE INDEX IF NOT EXISTS idx_analysis_jobs_priority ON trustforge.analysis_jobs(state, priority, created_at);

-- trust_feature_values（TrustFeatureStore.ensure_schema；append-only）
CREATE TABLE IF NOT EXISTS trustforge.trust_feature_values (
  feature_id TEXT PRIMARY KEY, schema_version TEXT NOT NULL,
  feature_set TEXT NOT NULL, entity_key TEXT NOT NULL, feature_name TEXT NOT NULL,
  event_time DOUBLE PRECISION NOT NULL, available_at DOUBLE PRECISION NOT NULL,
  value_json TEXT NOT NULL, snapshot_id TEXT, run_id TEXT, source_reference TEXT,
  created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trust_features_asof
  ON trustforge.trust_feature_values(entity_key, feature_set, feature_name, event_time, available_at);
CREATE OR REPLACE FUNCTION trustforge.reject_feature_mutation() RETURNS trigger AS $$
BEGIN RAISE EXCEPTION 'trust_feature_values is append-only'; END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trust_features_no_update ON trustforge.trust_feature_values;
CREATE TRIGGER trust_features_no_update BEFORE UPDATE ON trustforge.trust_feature_values
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_feature_mutation();
DROP TRIGGER IF EXISTS trust_features_no_delete ON trustforge.trust_feature_values;
CREATE TRIGGER trust_features_no_delete BEFORE DELETE ON trustforge.trust_feature_values
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_feature_mutation();

ALTER TABLE trustforge.trust_feature_values OWNER TO trustforge_owner_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON trustforge.trust_feature_values TO trustforge_app_role;
GRANT SELECT ON trustforge.trust_feature_values TO trustforge_readonly_role;

COMMIT;
