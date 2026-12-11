-- admin_config / admin_audit migration（#1577；僅材料，由 CDO 受控執行）
-- 前置：gcp-1475（trustforge schema + 三層角色）。以 DBA（postgres）經 cloud-sql-proxy 執行；單一交易。
-- 對應程式：src/trustforge/admin_config.py::PgAdminConfigStore（runtime 不建表、不 DDL）。
--
-- 語意對齊 DynamoDB 版（AdminConfigStore）：
--   admin_config：單列（id PK 固定 '__admin_config__'），version int 欄做
--     CAS（expected_version=0 → INSERT ON CONFLICT DO NOTHING；>0 →
--     UPDATE ... WHERE id AND version），payload jsonb 存整包設定 item。
--   admin_audit：sk PK = '{ISO ts}#{uuid8}'（字典序＝時間序，同 DynamoDB
--     SK 語意），append-only（禁 UPDATE/DELETE/TRUNCATE，含 owner）。
BEGIN;
GRANT trustforge_owner_role TO postgres;  -- 臨時會籍（建表＋ALTER OWNER），data-check 收回

CREATE TABLE trustforge.admin_config (
  id TEXT PRIMARY KEY
    CHECK (id = '__admin_config__'),  -- 單列約束：設定檔全域唯一一筆
  version INTEGER NOT NULL
    CHECK (version >= 1),
  payload JSONB NOT NULL
    CHECK (jsonb_typeof(payload) = 'object'),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE trustforge.admin_audit (
  sk TEXT PRIMARY KEY
    CHECK (sk ~ '^[^#]+#[0-9a-f]{8}$'),  -- {ISO ts}#{uuid8}，字典序＝時間序
  ts TIMESTAMPTZ NOT NULL,
  actor TEXT NOT NULL
    CHECK (length(actor) BETWEEN 1 AND 256),
  changes_json JSONB NOT NULL
    CHECK (jsonb_typeof(changes_json) = 'array'),
  version_from INTEGER,                  -- 首次寫入為 0/NULL；DynamoDB 語意保留
  version_to INTEGER NOT NULL
    CHECK (version_to >= 1),
  user_agent TEXT
    CHECK (user_agent IS NULL OR length(user_agent) <= 512)
);

-- 支撐 list_audit 的 sk 降序（PK 已含）以外的 ops 時間窗查詢。
CREATE INDEX idx_admin_audit_ts ON trustforge.admin_audit (ts DESC);

-- append-only：審計禁止任何 UPDATE / DELETE / TRUNCATE（含 owner；修正只能向前新增紀錄）。
CREATE OR REPLACE FUNCTION trustforge.reject_admin_audit_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'trustforge.admin_audit is append-only (%)', TG_OP;
END;
$$ LANGUAGE plpgsql;
ALTER FUNCTION trustforge.reject_admin_audit_mutation() OWNER TO trustforge_owner_role;

CREATE TRIGGER admin_audit_no_update
  BEFORE UPDATE ON trustforge.admin_audit
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_admin_audit_mutation();
CREATE TRIGGER admin_audit_no_delete
  BEFORE DELETE ON trustforge.admin_audit
  FOR EACH ROW EXECUTE FUNCTION trustforge.reject_admin_audit_mutation();
CREATE TRIGGER admin_audit_no_truncate
  BEFORE TRUNCATE ON trustforge.admin_audit
  FOR EACH STATEMENT EXECUTE FUNCTION trustforge.reject_admin_audit_mutation();

ALTER TABLE trustforge.admin_config OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.admin_audit OWNER TO trustforge_owner_role;
REVOKE ALL ON trustforge.admin_config FROM PUBLIC;
REVOKE ALL ON trustforge.admin_audit FROM PUBLIC;

-- app：config 需 SELECT/INSERT/UPDATE（CAS＝INSERT ON CONFLICT DO NOTHING +
-- UPDATE ... WHERE version；明確不授 DELETE——清除欄位走 payload 更新，不刪列）。
GRANT SELECT, INSERT, UPDATE ON trustforge.admin_config TO trustforge_app_role;
-- audit 只增不改：ON CONFLICT 不需要 UPDATE。
GRANT SELECT, INSERT ON trustforge.admin_audit TO trustforge_app_role;
GRANT SELECT ON trustforge.admin_config TO trustforge_readonly_role;
GRANT SELECT ON trustforge.admin_audit TO trustforge_readonly_role;

COMMIT;
