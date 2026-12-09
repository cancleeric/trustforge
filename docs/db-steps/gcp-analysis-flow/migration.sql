-- analysis_flow 快照子系統 → PostgreSQL schema（port from analysis_flow.py _init_schema）
-- 前置：gcp-1475（trustforge schema + 三層角色）。以 DBA 執行，單一交易。
-- 翻譯：TEXT→TEXT、REAL→DOUBLE PRECISION、INTEGER→BIGINT、BLOB→BYTEA、
--       GLOB hex 檢查→正則 ~、AUTOINCREMENT 無（此 schema 無）、append-only trigger→plpgsql。
BEGIN;
GRANT trustforge_owner_role TO postgres;  -- 臨時會籍（建表＋ALTER OWNER），data-check 收回

-- 1. analysis_snapshots
CREATE TABLE trustforge.analysis_snapshots (
  snapshot_id TEXT PRIMARY KEY, coin TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
  source_revision TEXT NOT NULL, docs_json TEXT NOT NULL, document_count BIGINT NOT NULL
);
-- 2. analysis_jobs
CREATE TABLE trustforge.analysis_jobs (
  job_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, coin TEXT NOT NULL,
  mode TEXT NOT NULL, question TEXT NOT NULL, question_type TEXT NOT NULL,
  state TEXT NOT NULL, current_stage TEXT NOT NULL, retry_count BIGINT NOT NULL DEFAULT 0,
  error TEXT, created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
  UNIQUE(snapshot_id, coin, mode, question)
);
-- 3. analysis_stage_runs
CREATE TABLE trustforge.analysis_stage_runs (
  job_id TEXT NOT NULL, stage TEXT NOT NULL, state TEXT NOT NULL,
  queue_entered_at DOUBLE PRECISION NOT NULL, started_at DOUBLE PRECISION, finished_at DOUBLE PRECISION,
  duration_sec DOUBLE PRECISION, event_count BIGINT NOT NULL DEFAULT 0,
  retry_count BIGINT NOT NULL DEFAULT 0, error TEXT,
  PRIMARY KEY(job_id, stage)
);
-- 4. analysis_results
CREATE TABLE trustforge.analysis_results (
  result_id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, snapshot_id TEXT NOT NULL,
  coin TEXT NOT NULL, mode TEXT NOT NULL, question TEXT NOT NULL,
  payload_json TEXT NOT NULL, published_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX idx_analysis_results_lookup ON trustforge.analysis_results(coin, mode, question, published_at DESC);
-- 5. formal_analysis_accounting_receipts
CREATE TABLE trustforge.formal_analysis_accounting_receipts (
  job_id TEXT PRIMARY KEY, provider_operation_id TEXT NOT NULL,
  reservation_id TEXT NOT NULL, max_reserved_cost TEXT NOT NULL,
  actual_cost_micros BIGINT NOT NULL, call_count BIGINT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('collecting','final')),
  updated_at DOUBLE PRECISION NOT NULL
);
-- 6. formal_analysis_accounting_calls
CREATE TABLE trustforge.formal_analysis_accounting_calls (
  accounting_token TEXT PRIMARY KEY, job_id TEXT NOT NULL,
  actual_cost_micros BIGINT NOT NULL, created_at DOUBLE PRECISION NOT NULL
);
-- 7. analysis_synthesis_claims
CREATE TABLE trustforge.analysis_synthesis_claims (
  snapshot_id TEXT NOT NULL, coin TEXT NOT NULL, claimed_at DOUBLE PRECISION NOT NULL,
  PRIMARY KEY(snapshot_id, coin)
);
-- 8. analysis_multi_angle_runs
CREATE TABLE trustforge.analysis_multi_angle_runs (
  snapshot_id TEXT NOT NULL, coin TEXT NOT NULL, submitted_at DOUBLE PRECISION NOT NULL,
  PRIMARY KEY(snapshot_id, coin)
);
-- 9. analysis_multi_angle_requests
CREATE TABLE trustforge.analysis_multi_angle_requests (
  caller_hash TEXT NOT NULL, idempotency_key_hash TEXT NOT NULL,
  payload_fingerprint TEXT NOT NULL, request_id TEXT NOT NULL,
  state TEXT NOT NULL, result_json TEXT, error_code TEXT,
  created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL, expires_at DOUBLE PRECISION NOT NULL,
  PRIMARY KEY(caller_hash, idempotency_key_hash)
);
-- 10. analysis_atomic_projection_queue
CREATE TABLE trustforge.analysis_atomic_projection_queue (
  batch_id TEXT PRIMARY KEY, request_json TEXT NOT NULL, snapshot_json TEXT NOT NULL,
  locale TEXT NOT NULL, state TEXT NOT NULL, result_json TEXT, updated_at DOUBLE PRECISION NOT NULL
);
-- 11. formal_analysis_projection_queue（GLOB hex 檢查 → 正則）
CREATE TABLE trustforge.formal_analysis_projection_queue (
  operation_id TEXT NOT NULL CHECK(length(operation_id) BETWEEN 1 AND 128),
  job_id TEXT NOT NULL CHECK(length(job_id) BETWEEN 1 AND 128),
  result_id TEXT NOT NULL CHECK(length(result_id) BETWEEN 1 AND 128),
  question_id TEXT NOT NULL CHECK(length(question_id) BETWEEN 1 AND 128),
  namespace TEXT NOT NULL CHECK(length(namespace) BETWEEN 1 AND 128),
  scope_locator TEXT NOT NULL CHECK(length(scope_locator)=64 AND scope_locator ~ '^[0-9a-f]*$'),
  caller_key_id TEXT NOT NULL CHECK(length(caller_key_id) BETWEEN 1 AND 128),
  caller_scope_hmac TEXT NOT NULL CHECK(length(caller_scope_hmac)=64 AND caller_scope_hmac ~ '^[0-9a-f]*$'),
  key_key_id TEXT NOT NULL CHECK(length(key_key_id) BETWEEN 1 AND 128),
  key_hmac TEXT NOT NULL CHECK(length(key_hmac)=64 AND key_hmac ~ '^[0-9a-f]*$'),
  coin TEXT NOT NULL, mode TEXT NOT NULL,
  question TEXT NOT NULL CHECK(length(question) BETWEEN 1 AND 1000),
  locale TEXT NOT NULL CHECK(locale IN ('zh-Hant','en')),
  fencing_token BIGINT NOT NULL CHECK(fencing_token BETWEEN 1 AND 9223372036854775807),
  claim_token TEXT, claim_expires_at DOUBLE PRECISION,
  state TEXT NOT NULL CHECK(state IN ('pending_authority','pending','claiming','collecting','completed','execution_uncertain')),
  created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
  PRIMARY KEY(namespace,scope_locator,operation_id),
  UNIQUE(namespace,scope_locator,job_id)
);
CREATE INDEX idx_formal_projection_state ON trustforge.formal_analysis_projection_queue(state,created_at,operation_id);
-- 12. formal_analysis_reconciliation_alerts
CREATE TABLE trustforge.formal_analysis_reconciliation_alerts (
  namespace TEXT NOT NULL, scope_locator TEXT NOT NULL, operation_id TEXT NOT NULL,
  job_id TEXT NOT NULL, reservation_id TEXT NOT NULL, reason TEXT NOT NULL,
  first_observed_at DOUBLE PRECISION NOT NULL, last_observed_at DOUBLE PRECISION NOT NULL,
  observation_count BIGINT NOT NULL,
  PRIMARY KEY(namespace,scope_locator,operation_id)
);
-- 13. analysis_atomic_owners
CREATE TABLE trustforge.analysis_atomic_owners (
  job_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, mode TEXT NOT NULL,
  owner_token TEXT NOT NULL, claimed_at DOUBLE PRECISION NOT NULL,
  UNIQUE(batch_id,mode)
);
-- 14. analysis_atomic_terminal_failures
CREATE TABLE trustforge.analysis_atomic_terminal_failures (
  job_id TEXT PRIMARY KEY, terminal_state TEXT NOT NULL, finalized_at DOUBLE PRECISION NOT NULL
);
-- 15. analysis_questions
CREATE TABLE trustforge.analysis_questions (
  question_id TEXT PRIMARY KEY, coin TEXT NOT NULL, mode TEXT NOT NULL,
  question TEXT NOT NULL, active BIGINT NOT NULL DEFAULT 1,
  created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
  UNIQUE(coin, mode, question)
);
-- 16. analysis_stage_attempts
CREATE TABLE trustforge.analysis_stage_attempts (
  attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, stage TEXT NOT NULL,
  attempt BIGINT NOT NULL, state TEXT NOT NULL, started_at DOUBLE PRECISION NOT NULL,
  finished_at DOUBLE PRECISION NOT NULL, duration_sec DOUBLE PRECISION NOT NULL,
  retryable BIGINT NOT NULL, error TEXT
);
-- 17. analysis_dead_letters
CREATE TABLE trustforge.analysis_dead_letters (
  job_id TEXT PRIMARY KEY, stage TEXT NOT NULL, coin TEXT NOT NULL,
  mode TEXT NOT NULL, question TEXT NOT NULL, snapshot_id TEXT NOT NULL,
  attempts BIGINT NOT NULL, error TEXT NOT NULL, failed_at DOUBLE PRECISION NOT NULL
);
-- 18. analysis_retry_queue
CREATE TABLE trustforge.analysis_retry_queue (
  job_id TEXT NOT NULL, stage TEXT NOT NULL, next_retry_at DOUBLE PRECISION NOT NULL,
  attempt BIGINT NOT NULL, error TEXT NOT NULL,
  PRIMARY KEY(job_id, stage)
);
-- 19. analysis_conversation
CREATE TABLE trustforge.analysis_conversation (
  message_id TEXT PRIMARY KEY, coin TEXT NOT NULL, mode TEXT NOT NULL,
  role TEXT NOT NULL, content TEXT NOT NULL, question_id TEXT,
  job_id TEXT, snapshot_id TEXT, created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX idx_analysis_conversation_lookup ON trustforge.analysis_conversation(coin, mode, created_at DESC);
-- 20. analysis_lineage_events（append-only，trigger 強制）
CREATE TABLE trustforge.analysis_lineage_events (
  event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL,
  snapshot_id TEXT, job_id TEXT, stage TEXT,
  entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
  parent_type TEXT, parent_id TEXT, metadata_json TEXT NOT NULL,
  created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX idx_analysis_lineage_job ON trustforge.analysis_lineage_events(job_id, created_at);
CREATE INDEX idx_analysis_lineage_snapshot ON trustforge.analysis_lineage_events(snapshot_id, created_at);

-- append-only triggers（sqlite RAISE(ABORT) → plpgsql RAISE EXCEPTION）
CREATE OR REPLACE FUNCTION trustforge.reject_lineage_mutation() RETURNS trigger AS $$
BEGIN RAISE EXCEPTION 'analysis_lineage_events is append-only'; END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER analysis_lineage_no_update BEFORE UPDATE ON trustforge.analysis_lineage_events
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_lineage_mutation();
CREATE TRIGGER analysis_lineage_no_delete BEFORE DELETE ON trustforge.analysis_lineage_events
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_lineage_mutation();

-- 三層授權：只對本次 20 個 analysis 表（不動 gcp-1475 既有表的較窄授權）。
-- owner_role 持有；app 全 CRUD（trigger 仍擋 lineage UPDATE/DELETE）；readonly 唯讀。
DO $t$
DECLARE t TEXT;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'analysis_snapshots','analysis_jobs','analysis_stage_runs','analysis_results',
    'formal_analysis_accounting_receipts','formal_analysis_accounting_calls',
    'analysis_synthesis_claims','analysis_multi_angle_runs','analysis_multi_angle_requests',
    'analysis_atomic_projection_queue','formal_analysis_projection_queue',
    'formal_analysis_reconciliation_alerts','analysis_atomic_owners',
    'analysis_atomic_terminal_failures','analysis_questions','analysis_stage_attempts',
    'analysis_dead_letters','analysis_retry_queue','analysis_conversation','analysis_lineage_events'
  ] LOOP
    EXECUTE format('ALTER TABLE trustforge.%I OWNER TO trustforge_owner_role', t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON trustforge.%I TO trustforge_app_role', t);
    EXECUTE format('GRANT SELECT ON trustforge.%I TO trustforge_readonly_role', t);
  END LOOP;
END $t$;

COMMIT;
