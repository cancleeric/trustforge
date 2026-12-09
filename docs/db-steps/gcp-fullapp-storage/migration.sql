-- TrustForge 完整產品儲存 migration：connector_cache + cost_ledger
-- 前置：gcp-1475 已建 trustforge schema + 三層角色（owner/app/readonly）。
-- 單一交易，失敗全回滾，可同材料安全重跑（pre-check 會擋半成品）。
-- 以 DBA（postgres）經 cloud-sql-proxy 執行；additive-only。

BEGIN;

-- ══ 0/4：執行身分（postgres，Cloud SQL 非真正 superuser）需為 schema owner 角色
--         成員，才能在 trustforge schema 建表 + ALTER OWNER；臨時會籍，data-check 收回。
GRANT trustforge_owner_role TO postgres;

-- ══ 1/4：connector_cache（cache backend；web 讀、排程/worker 寫，跨實例共享）══
CREATE TABLE trustforge.connector_cache (
    source_id  TEXT             NOT NULL,
    coin       TEXT             NOT NULL,
    docs_json  JSONB            NOT NULL,
    fetched_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION,
    CONSTRAINT pk_connector_cache PRIMARY KEY (source_id, coin)
);
CREATE INDEX idx_connector_cache_fetched_at ON trustforge.connector_cache (fetched_at);

-- ══ 2/4：cost_ledger（成本帳本；append-only，sequence 排序、run_id 冪等）══
CREATE TABLE trustforge.cost_ledger (
    sequence     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       TEXT   NOT NULL UNIQUE,
    ts           TEXT   NOT NULL,
    payload_json JSONB  NOT NULL
);

-- ══ 3/4：擁有權收攏到 owner_role ══
ALTER TABLE trustforge.connector_cache OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.cost_ledger     OWNER TO trustforge_owner_role;

-- ══ 4/4：三層授權 ══
-- app：cache 需 SELECT/INSERT/UPDATE（upsert）；ledger 需 SELECT/INSERT（append）
GRANT SELECT, INSERT, UPDATE ON trustforge.connector_cache TO trustforge_app_role;
GRANT SELECT, INSERT          ON trustforge.cost_ledger     TO trustforge_app_role;
-- IDENTITY 底層 sequence 需 USAGE（含未來新增序列）
GRANT USAGE ON ALL SEQUENCES IN SCHEMA trustforge TO trustforge_app_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA trustforge
    GRANT USAGE ON SEQUENCES TO trustforge_app_role;
-- readonly：唯讀
GRANT SELECT ON trustforge.connector_cache TO trustforge_readonly_role;
GRANT SELECT ON trustforge.cost_ledger     TO trustforge_readonly_role;

COMMIT;
