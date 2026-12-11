-- learning_events migration（#1115；僅材料，由 CDO 受控執行）
-- 前置：gcp-1475（trustforge schema + 三層角色）。以 DBA（postgres）經 cloud-sql-proxy 執行；單一交易。
-- 對應程式：src/trustforge/delayed_outcome_runner.py::PostgresDelayedOutcomeStore（DML-only，無 DDL）。
BEGIN;
GRANT trustforge_owner_role TO postgres;  -- 臨時會籍（建表＋ALTER OWNER），data-check 收回

CREATE TABLE trustforge.learning_events (
  identity TEXT PRIMARY KEY
    CHECK (length(identity) BETWEEN 1 AND 1024),
  tenant_id TEXT NOT NULL
    CHECK (length(tenant_id) BETWEEN 1 AND 256),
  kind TEXT NOT NULL
    CHECK (kind IN ('evidentiary','historical_non_evidentiary','delayed_outcome','human_gold_label','candidate_diagnostic')),
  entity_id TEXT NOT NULL
    CHECK (length(entity_id) BETWEEN 1 AND 1024),
  revision BIGINT NOT NULL
    CHECK (revision BETWEEN 1 AND 9223372036854775807),
  logical_key TEXT NOT NULL
    CHECK (logical_key ~ '^sha256:[0-9a-f]{64}$'),
  available_time TIMESTAMPTZ NOT NULL,
  event_json JSONB NOT NULL
    CHECK (jsonb_typeof(event_json) = 'object'),
  CONSTRAINT uq_learning_events_logical_revision UNIQUE (logical_key, revision),
  CONSTRAINT ck_learning_events_envelope_binding CHECK (
    event_json->>'identity' = identity
    AND event_json->>'tenant_id' = tenant_id
    AND event_json->>'kind' = kind
    AND event_json->>'entity_id' = entity_id
    AND (event_json->>'revision')::bigint = revision
    AND (event_json->>'available_time')::timestamptz = available_time
  )
);

-- 支撐 list_predictions（過濾 analysis-quality.v1、EDF 到期排序）與 current_outcome。
CREATE INDEX idx_learning_events_predictions
  ON trustforge.learning_events (tenant_id, available_time ASC, entity_id)
  WHERE kind = 'historical_non_evidentiary';
CREATE INDEX idx_learning_events_outcome_lookup
  ON trustforge.learning_events (logical_key, revision DESC)
  WHERE kind = 'delayed_outcome';
-- 支撐 list_predictions 的索引化 anti-join（避免 event_json->>'analysis_id' 全表掃描）。
CREATE INDEX idx_learning_events_outcome_source
  ON trustforge.learning_events (
    tenant_id,
    (event_json->'payload'->>'source_event_identity'),
    (event_json->'payload'->>'market_data_variant'),
    (event_json->'payload'->>'contract_version'),
    (event_json->'payload'->>'horizon'),
    revision DESC
  ) WHERE kind = 'delayed_outcome';

-- append-only：禁止任何 UPDATE / DELETE / TRUNCATE（含 owner；修正只能新增 successor revision）。
CREATE OR REPLACE FUNCTION trustforge.reject_learning_event_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'trustforge.learning_events is append-only (%)', TG_OP;
END;
$$ LANGUAGE plpgsql;
ALTER FUNCTION trustforge.reject_learning_event_mutation() OWNER TO trustforge_owner_role;

CREATE TRIGGER learning_events_no_update
  BEFORE UPDATE ON trustforge.learning_events
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_learning_event_mutation();
CREATE TRIGGER learning_events_no_delete
  BEFORE DELETE ON trustforge.learning_events
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_learning_event_mutation();
CREATE TRIGGER learning_events_no_truncate
  BEFORE TRUNCATE ON trustforge.learning_events
  FOR EACH STATEMENT EXECUTE FUNCTION trustforge.reject_learning_event_mutation();

ALTER TABLE trustforge.learning_events OWNER TO trustforge_owner_role;
REVOKE ALL ON trustforge.learning_events FROM PUBLIC;
-- app：唯讀＋追加（ON CONFLICT DO NOTHING 不需 UPDATE；明確不授 UPDATE/DELETE/TRUNCATE）。
GRANT SELECT, INSERT ON trustforge.learning_events TO trustforge_app_role;
GRANT SELECT ON trustforge.learning_events TO trustforge_readonly_role;

COMMIT;
